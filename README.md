# oci-demo-vm-retry

Tự động thử tạo VM Always Free trên Oracle Cloud (`VM.Standard.A1.Flex`, 2 OCPU / 12 GB, fallback 1 OCPU / 6 GB) ở `ap-singapore-1` AD-1 cho đến khi có capacity — chạy hoàn toàn trên **GitHub Actions**, không cần bật máy cá nhân.

## Cách hoạt động

- Workflow `.github/workflows/oci-retry.yml` chạy theo lịch **mỗi 5 phút** (`cron: */5 * * * *`).
- Workflow `.github/workflows/oci-retry-chain.yml` (**chạy dài, ổn định hơn**) được kích hoạt thủ công (`workflow_dispatch`): gồm **5 stage nối tiếp**, mỗi stage loop thử liên tục ~5h45m (mỗi 30 giây một lượt, luân phiên 2 OCPU/12 GB → 1 OCPU/6 GB), tổng ~29 giờ phủ liên tục. Lý do: cron `schedule` của GitHub với repo mới thường bị trễ/bỏ slot rất nhiều.
- Mỗi lần chạy, `oci_retry_cloud.py` thử tạo instance `demo-vm` luân phiên 2 cấu hình A1 (2 OCPU/12 GB → 1 OCPU/6 GB), hết capacity thì chờ lượt kế tiếp.
- Nếu instance `demo-vm` đã tồn tại: không tạo trùng, chỉ báo lại thông tin.
- Khi tạo thành công: workflow tạo một **Issue** trong repo này (nhãn `vm-ready`) kèm public IP, OCID, câu lệnh SSH — GitHub sẽ gửi email/thông báo cho bạn.
- Hạ tầng mạng được tạo tự động nếu chưa có (VCN `vcn-demo-vm`, subnet public `subnet-demo-vm`, internet gateway, route 0.0.0.0/0, security list mở SSH 22 + ICMP).
- Không có bí mật nào nằm trong repo. Toàn bộ thông tin đăng nhập nằm trong **Settings → Secrets and variables → Actions**:
  - `OCI_REGION`
  - `OCI_TENANCY_OCID`
  - `OCI_USER_OCID`
  - `OCI_FINGERPRINT`
  - `OCI_PRIVATE_KEY`
  - `SSH_PUBLIC_KEY`

## Sau khi VM được tạo

```bash
ssh -i oci_key opc@<PUBLIC_IP>
```

Dừng tự động thử: tab **Actions** → chọn `oci-demo-vm-retry` → menu `...` → **Disable workflow** (hoặc `gh workflow disable oci-retry.yml`).

## Lưu ý

- Chỉ tạo đúng các shape **Always Free-eligible** (A1.Flex 2 OCPU/12 GB hoặc 1 OCPU/6 GB, boot volume 50 GB), không tạo tài nguyên tính phí.
- Repo nên để **public** để số phút GitHub Actions không bị tính quota (repo private giới hạn 2.000 phút/tháng).
- API key dùng cho automation có thể xoá bất cứ lúc nào trong Oracle Console → My profile → API keys.
