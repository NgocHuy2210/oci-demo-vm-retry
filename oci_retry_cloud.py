"""Retry launching an Oracle Cloud Always Free VM (demo-vm) until capacity is available.

Runs on GitHub Actions (no local machine needed). Designed to be invoked repeatedly by a
short cron schedule: each run tries every INTERVAL_SECONDS for up to LOOP_SECONDS, then
exits. If an instance named demo-vm already exists, it just reports it and exits.

All credentials come from environment variables (GitHub Actions secrets). Nothing secret
is stored in this repository.
"""
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

import oci

NAME = "demo-vm"
REGION = os.environ.get("OCI_REGION", "ap-singapore-1")
TENANCY = os.environ["OCI_TENANCY_OCID"]
USER_OCID = os.environ["OCI_USER_OCID"]
FINGERPRINT = os.environ["OCI_FINGERPRINT"]
PRIVATE_KEY_PEM = os.environ["OCI_PRIVATE_KEY"]
SSH_PUBLIC_KEY = os.environ["SSH_PUBLIC_KEY"].strip()

AD = os.environ.get("OCI_AD", "HxOy:AP-SINGAPORE-1-AD-1")
BOOT_GB = 50
VCN_NAME = "vcn-demo-vm"
SUBNET_NAME = "subnet-demo-vm"
IGW_NAME = "igw-demo-vm"
CIDR_VCN = "10.0.0.0/16"
CIDR_SUB = "10.0.0.0/24"
IMAGE_PREFIX = "Oracle-Linux-9."

# Always Free-eligible A1 shapes, tried in order (2 OCPU/12 GB is the full A1 free allowance).
SHAPES = [
    {"shape": "VM.Standard.A1.Flex", "ocpus": 2.0, "memory_in_gbs": 12.0},
    {"shape": "VM.Standard.A1.Flex", "ocpus": 1.0, "memory_in_gbs": 6.0},
]

_loop_seconds = os.environ.get("LOOP_SECONDS")
if _loop_seconds:
    LOOP_SECONDS = int(_loop_seconds)
else:
    LOOP_SECONDS = int(float(os.environ.get("LOOP_MINUTES", "4.75")) * 60)
INTERVAL_SECONDS = int(os.environ.get("INTERVAL_SECONDS", "30"))

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY")
GITHUB_SUMMARY = os.environ.get("GITHUB_STEP_SUMMARY")
ISSUE_LABEL = "vm-ready"


def ts():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")


def log(msg):
    print("[%s] %s" % (ts(), msg), flush=True)


def setup_oci_config():
    oci_dir = os.path.join(os.path.expanduser("~"), ".oci")
    os.makedirs(oci_dir, exist_ok=True)
    key_path = os.path.join(oci_dir, "oci_api_key.pem")
    pem = PRIVATE_KEY_PEM.replace("\r\n", "\n").strip() + "\n"
    with open(key_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(pem)
    try:
        os.chmod(key_path, 0o600)
    except Exception:
        pass
    cfg_path = os.path.join(oci_dir, "config")
    with open(cfg_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(
            "[DEFAULT]\n"
            "user=%s\n"
            "fingerprint=%s\n"
            "tenancy=%s\n"
            "region=%s\n"
            "key_file=%s\n" % (USER_OCID, FINGERPRINT, TENANCY, REGION, key_path)
        )
    return oci.config.from_file(cfg_path)


def wait_available(getter, oid, max_seconds=90):
    deadline = time.time() + max_seconds
    last = None
    while time.time() < deadline:
        try:
            last = getter(oid).data
            if last.lifecycle_state == "AVAILABLE":
                return last
        except Exception:
            pass
        time.sleep(2)
    return last


def ensure_network(network):
    """Find by name or create: VCN, internet gateway, default route, security list, public subnet."""
    vcns = network.list_vcns(TENANCY).data
    vcn = next(
        (v for v in vcns if v.display_name == VCN_NAME and v.lifecycle_state != "TERMINATED"),
        None,
    )
    if vcn is None:
        vcn = network.create_vcn(
            oci.core.models.CreateVcnDetails(
                compartment_id=TENANCY,
                display_name=VCN_NAME,
                cidr_blocks=[CIDR_VCN],
                dns_label="demovcn",
            )
        ).data
        vcn = wait_available(network.get_vcn, vcn.id)
        log("network: created VCN " + VCN_NAME)
    vcn_id = vcn.id

    igws = network.list_internet_gateways(TENANCY, vcn_id=vcn_id).data
    igw = next(
        (g for g in igws if g.lifecycle_state != "TERMINATED"),
        None,
    )
    if igw is None:
        igw = network.create_internet_gateway(
            oci.core.models.CreateInternetGatewayDetails(
                compartment_id=TENANCY,
                vcn_id=vcn_id,
                display_name=IGW_NAME,
                is_enabled=True,
            )
        ).data
        igw = wait_available(network.get_internet_gateway, igw.id)
        log("network: created internet gateway")
    igw_id = igw.id

    rts = network.list_route_tables(TENANCY, vcn_id=vcn_id).data
    rt = rts[0]
    if not any(
        r.destination == "0.0.0.0/0" and r.network_entity_id == igw_id
        for r in (rt.route_rules or [])
    ):
        network.update_route_table(
            rt.id,
            oci.core.models.UpdateRouteTableDetails(
                route_rules=[
                    oci.core.models.RouteRule(
                        destination="0.0.0.0/0",
                        destination_type="CIDR_BLOCK",
                        network_entity_id=igw_id,
                    )
                ]
            ),
        )
        log("network: default route -> internet gateway")

    sls = network.list_security_lists(TENANCY, vcn_id=vcn_id).data
    sl = sls[0]
    has_ssh = any(
        r.protocol == "6"
        and getattr(r, "tcp_options", None)
        and getattr(r.tcp_options, "destination_port_range", None)
        and r.tcp_options.destination_port_range.min == 22
        for r in (sl.ingress_security_rules or [])
    )
    if not has_ssh:
        network.update_security_list(
            sl.id,
            oci.core.models.UpdateSecurityListDetails(
                egress_security_rules=[
                    oci.core.models.EgressSecurityRule(
                        destination="0.0.0.0/0",
                        destination_type="CIDR_BLOCK",
                        protocol="all",
                    )
                ],
                ingress_security_rules=[
                    oci.core.models.IngressSecurityRule(
                        source="0.0.0.0/0",
                        source_type="CIDR_BLOCK",
                        protocol="6",
                        tcp_options=oci.core.models.TcpOptions(
                            destination_port_range=oci.core.models.PortRange(min=22, max=22)
                        ),
                    ),
                    oci.core.models.IngressSecurityRule(
                        source="0.0.0.0/0",
                        source_type="CIDR_BLOCK",
                        protocol="1",
                        icmp_options=oci.core.models.IcmpOptions(type=8),
                    ),
                ],
            ),
        )
        log("network: security list allows SSH 22 + ICMP")

    subs = network.list_subnets(TENANCY, vcn_id=vcn_id).data
    sub = next(
        (s for s in subs if s.display_name == SUBNET_NAME and s.lifecycle_state == "AVAILABLE"),
        None,
    )
    if sub is None:
        sub = network.create_subnet(
            oci.core.models.CreateSubnetDetails(
                compartment_id=TENANCY,
                vcn_id=vcn_id,
                display_name=SUBNET_NAME,
                cidr_block=CIDR_SUB,
                dns_label="demovm",
                route_table_id=rt.id,
                security_list_ids=[sl.id],
            )
        ).data
        sub = wait_available(network.get_subnet, sub.id)
        log("network: created public subnet " + SUBNET_NAME)
    return sub.id


def get_image_id(compute):
    imgs = compute.list_images(
        TENANCY,
        operating_system="Oracle Linux",
        shape="VM.Standard.A1.Flex",
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    pick = next((i for i in imgs if i.display_name.startswith(IMAGE_PREFIX)), None)
    if pick is None:
        raise RuntimeError("no Oracle Linux 9 image found")
    return pick.id, pick.display_name


def find_alive_instance(compute):
    try:
        items = compute.list_instances(TENANCY, display_name=NAME).data
    except Exception:
        items = compute.list_instances(TENANCY).data
    alive = [i for i in items if i.display_name == NAME and i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
    return alive[0] if alive else None


def public_ip_for(network, compute, instance_id):
    try:
        atts = compute.list_vnic_attachments(TENANCY, instance_id=instance_id).data
        for att in atts:
            if att.lifecycle_state == "DETACHED":
                continue
            vnic = network.get_vnic(att.vnic_id).data
            if vnic.public_ip:
                return vnic.public_ip, vnic.private_ip
    except Exception:
        pass
    return None, None


def build_launch_details(sh, subnet_id, image_id):
    return oci.core.models.LaunchInstanceDetails(
        compartment_id=TENANCY,
        availability_domain=AD,
        display_name=NAME,
        shape=sh["shape"],
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=sh["ocpus"], memory_in_gbs=sh["memory_in_gbs"]
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=image_id,
            boot_volume_size_in_gbs=BOOT_GB,
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id,
            assign_public_ip=True,
            display_name="vnic-demo-vm",
            hostname_label="demo-vm",
            assign_private_dns_record=True,
        ),
        metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
    )


def github_api(method, path, payload=None):
    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
        return None
    req = urllib.request.Request(
        "https://api.github.com" + path,
        method=method,
        headers={
            "Authorization": "Bearer " + GITHUB_TOKEN,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "oci-demo-vm-retry",
            "Content-Type": "application/json",
        },
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except Exception as e:
        log("github api warning: %s %s" % (method, str(e)[:120]))
        return None


def report_success(inst, ip, priv, compute_shape_text):
    public_url = "https://cloud.oracle.com/compute/instances/%s?region=%s" % (inst.id, REGION)

    summary = [
        "## ✅ demo-vm đã được tạo thành công",
        "",
        "- **Shape:** %s — %s" % (inst.shape, compute_shape_text),
        "- **Trạng thái:** %s" % inst.lifecycle_state,
        "- **Public IP:** `%s`" % (ip or "(chưa gán)"),
        "- **Private IP:** `%s`" % (priv or "-"),
        "- **Availability domain:** %s" % inst.availability_domain,
        "- **Region:** %s" % REGION,
        "- **Instance OCID:** `%s`" % inst.id,
        "- **Console:** %s" % public_url,
        "",
        "SSH (dùng private key `oci_key` của bạn):",
        "",
        "```",
        "ssh -i oci-vm/oci_key opc@%s" % (ip or "<PUBLIC_IP>"),
        "```",
        "",
        "Sau khi xác nhận xong, bạn có thể tắt workflow trong tab **Actions** của repo (hoặc `gh workflow disable oci-retry.yml`).",
    ]
    body_text = "\n".join(summary)

    if GITHUB_SUMMARY:
        try:
            with open(GITHUB_SUMMARY, "a", encoding="utf-8") as f:
                f.write(body_text + "\n")
        except Exception:
            pass

    log("SUCCESS ip=%s shape=%s state=%s" % (ip, inst.shape, inst.lifecycle_state))

    if GITHUB_TOKEN and GITHUB_REPOSITORY:
        existing = github_api("GET", "/repos/%s/issues?labels=%s&state=all&per_page=1" % (GITHUB_REPOSITORY, ISSUE_LABEL))
        if existing is None or len(existing) == 0:
            created = github_api(
                "POST",
                "/repos/%s/issues" % GITHUB_REPOSITORY,
                {
                    "title": "✅ demo-vm đã tạo thành công — SSH: ssh -i oci_key opc@%s" % (ip or "<PUBLIC_IP>"),
                    "body": body_text,
                    "labels": [ISSUE_LABEL],
                },
            )
            if created and created.get("html_url"):
                log("issue created: " + created["html_url"])
        else:
            log("issue already exists, not creating another")


def main():
    cfg = setup_oci_config()
    compute = oci.core.ComputeClient(cfg)
    network = oci.core.VirtualNetworkClient(cfg)

    # 1) Instance already exists? Report and exit (never creates a duplicate).
    inst = find_alive_instance(compute)
    if inst is not None:
        try:
            inst = compute.get_instance(inst.id).data
        except Exception:
            pass
        ip, priv = public_ip_for(network, compute, inst.id)
        shape_cfg = inst.shape_config
        shape_text = "%s OCPU / %s GB" % (
            getattr(shape_cfg, "ocpus", "?"),
            getattr(shape_cfg, "memory_in_gbs", "?"),
        )
        report_success(inst, ip, priv, shape_text)
        return 0

    # 2) Network + image (idempotent), with a few retries for transient API issues.
    subnet_id = None
    image_id = None
    image_name = None
    for k in range(3):
        try:
            subnet_id = ensure_network(network)
            image_id, image_name = get_image_id(compute)
            break
        except Exception as e:
            log("setup error (try %d/3): %s: %s" % (k + 1, type(e).__name__, str(e)[:160]))
            if k == 2:
                raise
            time.sleep(10)
    log("ready: subnet=%s image=%s" % (subnet_id[-12:], image_name))

    # 3) Retry loop.
    start = time.time()
    deadline = start + LOOP_SECONDS
    attempt = 0
    last_err = ""
    while time.time() < deadline:
        for sh in SHAPES:
            if time.time() >= deadline:
                break
            attempt += 1
            label = "%s %s OCPU/%s GB" % (sh["shape"], sh["ocpus"], sh["memory_in_gbs"])
            try:
                resp = compute.launch_instance(build_launch_details(sh, subnet_id, image_id))
                inst = resp.data
                log("attempt %d: launch accepted (%s) ocid=%s" % (attempt, label, inst.id))
                # Wait for RUNNING + public IP (up to ~120s, job timeout is larger).
                wait_deadline = time.time() + 120
                ip, priv = None, None
                while time.time() < wait_deadline:
                    try:
                        inst = compute.get_instance(inst.id).data
                    except Exception:
                        pass
                    if inst.lifecycle_state in ("RUNNING", "ACTIVE"):
                        ip, priv = public_ip_for(network, compute, inst.id)
                        if ip:
                            break
                    if inst.lifecycle_state in ("TERMINATED", "TERMINATING"):
                        break
                    time.sleep(4)
                shape_text = "%s OCPU / %s GB" % (sh["ocpus"], sh["memory_in_gbs"])
                report_success(inst, ip, priv, shape_text)
                return 0
            except oci.exceptions.ServiceError as e:
                msg = " ".join((e.message or "").split())
                low = msg.lower()
                if "out of capacity" in low or "out of host capacity" in low or "capacity" in low:
                    kind = "OUT_OF_CAPACITY"
                elif e.code == "LimitExceeded" or "limit" in low:
                    kind = "LIMIT_EXCEEDED"
                else:
                    kind = "API_ERROR"
                last_err = "%s %s: %s" % (e.status, e.code, msg)
                log("attempt %d %s -> %s %s" % (attempt, label, kind, msg[:110]))
                if kind != "OUT_OF_CAPACITY":
                    # Unexpected error (auth, limit, quota...): stop this cycle and retry next loop.
                    time.sleep(min(10, max(0, deadline - time.time())))
                    break
            except Exception as e:
                last_err = "%s: %s" % (type(e).__name__, str(e)[:150])
                log("attempt %d %s -> EXCEPTION %s" % (attempt, label, last_err))
                break
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        time.sleep(min(INTERVAL_SECONDS, remaining))

    log("loop finished: %d attempts, no capacity yet. last=%s" % (attempt, last_err[:160]))
    if GITHUB_SUMMARY:
        try:
            with open(GITHUB_SUMMARY, "a", encoding="utf-8") as f:
                f.write(
                    "### oci-demo-vm-retry\n\n"
                    "- Attempts this run: **%d**\n"
                    "- Result: still `Out of capacity` (A1.Flex in %s)\n"
                    "- Last error: `%s`\n"
                    "- Next scheduled run will try again automatically.\n"
                    % (attempt, AD, last_err[:160])
                )
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print("[%s] FATAL %s: %s" % (ts(), type(e).__name__, e), flush=True)
        sys.exit(1)
