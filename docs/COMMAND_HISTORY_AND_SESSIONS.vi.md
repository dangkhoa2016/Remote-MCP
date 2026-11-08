# Quản lý thiết bị, lịch sử lệnh và nhiều phiên đồng thời

🌐 Ngôn ngữ / Language: [English](COMMAND_HISTORY_AND_SESSIONS.md) | **Tiếng Việt**

## Định danh và quản lý thiết bị

Khi cài Agent mới, hệ thống mặc định dùng hostname đã chuẩn hóa làm Device ID. Agent đã cài trước đây giữ nguyên ID và credentials. Nếu hai máy có cùng hostname, cần đặt `KRW_DEVICE_ID` khác nhau trước khi ghép nối; không dùng chung một ID cho nhiều Agent.

Tại trang `/devices` đã xác thực, chủ sở hữu có thể đổi tên, thu hồi quyền hoặc xóa thiết bị đã đăng ký. Đổi tên chỉ thay nhãn hiển thị. Thu hồi quyền chặn credential nhưng giữ bản ghi; Xóa ẩn thiết bị khỏi danh sách và ngăn token cũ kết nối/đăng ký lại. Có thể ghép nối lại cùng hostname bằng secret mới và phải phê duyệt thủ công. Với thiết bị dùng token cấu hình kiểu cũ, cần xóa ID khỏi cấu hình triển khai và xoay vòng secret.

## Lưu lệnh và output

Cấu hình installer mới bật `KRW_COMMAND_HISTORY_ENABLED=1`. Agent cũ cần chạy lại installer hoặc bật biến trong cấu hình riêng của máy. Khi bật, SQLite được lưu tại `~/.local/state/remote-mcp/commands.sqlite`, có thể đổi bằng `KRW_COMMAND_HISTORY_DB`. File nằm ngoài mọi workspace cho phép truy cập từ xa, với quyền 0600.

Dùng `list_command_history(device_id, limit=20, workspace_id="default")` và `read_command_history_log(device_id, job_id, offset=0, max_bytes=4096, workspace_id="default")`. Gateway cũng phải bật quyền CLI để sử dụng các công cụ MCP này. Hệ thống chỉ ghi job CLI/test do Remote-MCP thực thi, không theo dõi mọi lệnh gõ trực tiếp trên terminal.

Terminal Agent ghi sự kiện vòng đời job CLI/test (`queued`, `running`, và trạng thái kết thúc) gồm job ID, workspace, loại trình thông dịch, exit code và số byte output. Agent cố ý không in đối số, script nhúng hay stdout/stderr ra terminal: dùng `read_cli_log` để đọc output của job hiện tại hoặc `read_command_history_log` cho lịch sử. Job CLI được ghi vào SQLite ngay khi xếp hàng, kể cả chưa bắt đầu chạy. Sau khi cập nhật mã nguồn, cần cài bundle Agent mới và khởi động lại Agent để log terminal có hiệu lực. Nếu ChatGPT chưa hiển thị hai công cụ đọc lịch sử dù Gateway đã công bố, cần refresh danh sách công cụ MCP.

Lịch sử giữ tối đa 200 job trong 30 ngày, tối đa 256 KiB stdout/stderr gộp cho mỗi job. Nội dung script truyền trực tiếp qua CLI bị lược khỏi metadata. Một số mẫu token/mật khẩu được che tự động, nhưng **output tùy ý vẫn có thể chứa bí mật hoặc dữ liệu riêng tư**. Không in credentials ra terminal hoặc đặt SQLite trên ổ chia sẻ. Lịch sử vẫn có sau khi tiến trình Agent khởi động lại nếu ổ lưu trữ còn nguyên; runtime Colab/Kaggle bị reset sẽ mất dữ liệu cục bộ.

## Nhiều phiên ChatGPT

Với `KRW_AGENT_CONCURRENCY=4`, một Agent xử lý tối đa bốn yêu cầu đang thực thi; cấu hình Agent cũ mặc định là 1. Mỗi yêu cầu được phân biệt bằng job ID, không giả định biết ChatGPT conversation ID. Các yêu cầu đọc có thể chạy đồng thời. Ghi dữ liệu được khóa độc quyền theo workspace; CLI/test đang chạy hoặc chờ sẽ chặn các thao tác ghi khác trong workspace tới khi kết thúc. Hàng đợi và giới hạn của CLI/test vẫn được giữ nguyên.

Khi một chat mất kết nối, các phiên khác không tự được cấp thêm quyền. Yêu cầu MCP vẫn chịu timeout của Gateway; đây **không phải** hàng đợi job bền vững phân tán. Cần triển khai Gateway mới, cập nhật bundle và khởi động lại Agent. Sau đó nên nghiệm thu bằng hai cuộc trò chuyện ChatGPT thực tế.

### Chẩn đoán trên terminal Agent

Đặt `KRW_LOG_COMMAND_OUTPUT=1` khi cài đặt hoặc khởi động Agent để bật ghi log
xem trước lệnh và output có giới hạn dung lượng. Script nội tuyến được ẩn,
các mẫu thông tin xác thực đã biết được che. Output tùy ý vẫn có thể chứa
dữ liệu nhạy cảm; chỉ bật trên terminal đáng tin cậy. Output của CLI/test job nền được ghi theo từng dòng khi đang chạy (stdout/stderr gộp, tối đa 16 KiB nội dung xem trước; bỏ qua dòng quá 4 KiB). Chương trình có thể tự đệm output. Đọc log theo trang để xem thêm. Script nội tuyến vẫn được ẩn. Mặc định tắt.

### Chính sách timeout CLI

Chủ Agent đặt `KRW_CLI_TIMEOUT_SECONDS` (mặc định 3600; phạm vi 1–86400 giây). `run_cli` và `run_shell` nhận tham số tùy chọn `timeout_seconds` không vượt giới hạn của Agent. `get_device_info` báo giới hạn thực tế, còn thông tin job báo timeout được chọn. Các giới hạn hàng đợi, hủy job và output vẫn áp dụng.

Agent đã cài đặt giữ nguyên cấu hình lưu trước đó. Sau khi nâng cấp, chủ máy có thể chạy `KRW_LOG_COMMAND_OUTPUT=1 KRW_CLI_TIMEOUT_SECONDS=3600 ~/.local/share/krw-agent/start.sh` trên terminal tin cậy. Hai giá trị khởi động này ưu tiên hơn cấu hình lưu cho tiến trình đó. Bản xem trước lệnh và output có giới hạn, che bí mật theo khả năng; nội dung script inline không được ghi lại. Không bật ghi output trên terminal không tin cậy.
