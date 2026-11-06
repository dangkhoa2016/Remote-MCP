# Remote-MCP — Cài đặt Agent trên Linux / Google Colab

🌐 Ngôn ngữ / Language: [English](https://github.com/dangkhoa2016/Remote-MCP/blob/main/docs/AGENT_BOOTSTRAP.md) | **Tiếng Việt**

Gateway phục vụ `/setup.sh` và `/agent-bundle.tar.gz`. Mỗi deployment có **hostname HTTPS riêng**. Repository không công khai Gateway đang hoạt động của người duy trì.

## Cài đặt

Thay `https://gateway.example.com` bằng HTTPS origin của **Gateway do bạn triển khai**. Đây chỉ là ví dụ, không phải máy chủ đang hoạt động.

```bash
export REMOTE_MCP_GATEWAY_URL="https://gateway.example.com"
curl -fsSLo setup.sh "$REMOTE_MCP_GATEWAY_URL/setup.sh"
bash -n setup.sh
less setup.sh
bash setup.sh
```

Đọc script sau khi tải và trước khi chạy. Không thực thi trực tiếp nội dung chưa kiểm tra bằng pipe vào shell.

## Cô lập thư viện Python

Installer ưu tiên virtualenv thông thường. Trên môi trường thiếu `ensurepip`, installer có thể tạo virtualenv không có pip và dùng pip hệ thống (từ 22.3) với `--python` để cài thư viện Agent vào đó. Nếu không thể tạo virtualenv, installer sử dụng thư mục `--target` riêng mới và khởi động Agent không nạp site-packages hệ thống. Resolver của phương án dự phòng vẫn có thể cảnh báo xung đột với package hệ thống; không hạ phiên bản package hệ thống chỉ để loại bỏ cảnh báo.

Thư viện Agent không được xuất sang tiến trình con. Tác vụ pytest kiểm soát cần pytest (và pytest-asyncio cho test bất đồng bộ) trong trình thông dịch Python dùng để chạy tác vụ; cài riêng dependencies phát triển trong môi trường kiểm thử tin cậy. Các thư mục thư viện dự phòng cũ được giữ lại khi nâng cấp vì tiến trình cũ có thể vẫn đang sử dụng chúng.

## Ghép nối và kết nối lại

Khi bật ghép nối, Agent tạo Device ID và credentials riêng; duyệt mã một lần tại trang `/devices` trên **Gateway của bạn**. Agent cần workspace riêng đã được cấp quyền. Credentials cũ được dùng lại nếu còn tồn tại.

Credentials được lưu tại `~/.config/krw-agent/agent.env` (quyền `0600`), **ngoài workspace**. Source và Python ở `~/.local/share/krw-agent`. Khởi động lại bằng `~/.local/share/krw-agent/start.sh`.

Installer xác minh SHA-256 gói Agent trong danh sách cho phép. Colab shutdown/reset có thể ngắt kết nối và làm mất danh tính đã lưu cục bộ. Không công khai token, mã ghép nối hoặc credentials trong URL, Git, notebook hay file workspace.

Xem [ghép nối thiết bị](DEVICE_ENROLLMENT.vi.md), [triển khai](../DEPLOY.vi.md) và [README](../README.vi.md).
