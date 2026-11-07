# Thao tác file trong workspace

🌐 Ngôn ngữ / Language: [English](https://github.com/dangkhoa2016/Remote-MCP/blob/main/docs/FILE_OPERATIONS.md) | **Tiếng Việt**

Agent cung cấp các công cụ thao tác file và thư mục trong Remote-MCP 1.0.0.

| Công cụ | Chức năng |
| --- | --- |
| `read_file` | Đọc UTF-8 với giới hạn output |
| `read_image` | Trả PNG/JPEG/WebP nguyên bản dưới dạng MCP image content (4 MiB, 40 MP) |
| `read_binary_file` | Đọc PNG/JPEG/WebP/ZIP theo chunk tối đa 512 KiB (64 MiB mỗi file) |
| `download_file` | Trả bytes nguyên bản dưới dạng MCP embedded resource (4 MiB) |
| `file_sha256` | Tính hash file được phép |
| `write_file` | Tạo file hoặc ghi đè có xác nhận |
| `edit_file` | Thay thế đúng đoạn text và kiểm tra xung đột |
| `search_files` | Tìm tên file/nội dung trong workspace |
| `create_directory` | Tạo thư mục, có thể tạo parent |
| `move_file` | Di chuyển file UTF-8, không tự ghi đè |
| `delete_file` | Xóa file được phép với hash tùy chọn |
| `check_syntax` | Kiểm tra Python, JSON, TOML mà không thực thi |

Giới hạn hiện tại: `write_file` 1 MiB; `read_file` 256 KiB/lần; kiểm tra cú pháp 1 MiB; `search_files` tối đa 100 kết quả trong 2.000 file và tám cấp thư mục. Có hỗ trợ dotfile thông thường và file nguồn không có phần mở rộng, ngoại trừ tên bị bảo vệ và metadata Git.

Ghi file cần bật quyền **cả Gateway** (`KRW_WRITE_ENABLED=1`) **và Agent** (`KRW_ALLOW_FILE_WRITES=1`). Cài Agent mới có thể bật quyền mặc định của Agent, nhưng quyền Gateway vẫn độc lập. Các cờ tắt do người dùng đặt vẫn có hiệu lực.

Chỉ cho phép đường dẫn tương đối theo workspace; chặn symlink escape và ghi đè bất ngờ. Thay đổi đồng thời từ tiến trình khác có thể khiến move/delete hoàn tất một phần; cần kiểm tra kết quả.

## Ảnh và file nén nhị phân

Dùng `read_image(device_id, path, workspace_id="default")` để đánh giá trực quan. Bytes file gốc được giữ nguyên; không đổi kích thước hoặc biến đổi pixel. Tool kiểm tra định dạng, từ chối ảnh động và giới hạn 40 megapixel. Kết quả native image và embedded resource tối đa 4 MiB. Khả năng hiển thị ảnh MCP hoặc lưu embedded resource tùy thuộc client; server trả thành công không đảm bảo client có giao diện tương ứng.

Dùng `read_binary_file(device_id, path, offset=0, max_bytes=524288, workspace_id="default")` cho file lớn hơn (tối đa 64 MiB). Giải mã `data_base64` và kiểm tra `chunk_sha256` của mỗi phần. Giữ `sha256`, `size_bytes` và `version` từ kết quả đầu tiên, rồi truyền `next_offset` và `expected_version=version` cho tới khi `eof` là true. Xác minh kích thước và SHA-256 của file ghép lại. Version là dấu hiệu snapshot, không phải hash mật mã của file; SHA-256 riêng xác minh toàn bộ nội dung. Nếu file thay đổi, đọc lại từ offset 0 sau khi tiến trình tạo file ghi xong.

Chủ sở hữu cũng có thể đăng nhập `/devices`, chọn Download a workspace file, nhập Device ID, workspace ID và đường dẫn tương đối để tải attachment có xác thực tối đa 64 MiB. Cần bật giao diện quản trị thiết bị và công cụ đọc MCP. Gateway ghép và xác minh toàn bộ file trước khi tải, với thời gian ghép tối đa 40 giây và hai lượt tải trình duyệt đồng thời. Khi phát hiện client mất kết nối, Gateway hủy quá trình ghép và giải phóng bộ nhớ tạm cùng lượt tải; yêu cầu đọc đã gửi tới Agent vẫn có thể hoàn tất. Không tạo URL tải công khai hoặc presigned URL. Ghép native MCP có giới hạn 35 giây và tối đa hai lượt đồng thời trên mỗi tiến trình Gateway MCP. Timeout mạng hoặc client vẫn có thể ngăn truyền file lớn; khi đó dùng file nhỏ hơn hoặc đọc theo chunk.

Chỉ hỗ trợ PNG, JPEG, WebP và ZIP, kiểm tra phần mở rộng và chữ ký file. Quyền đọc vẫn giới hạn trong workspace được cấp quyền và file thường; chặn tên nhạy cảm, traversal và symlink. Gateway không giải nén, quét hoặc chứng nhận nội dung ZIP an toàn. Không đặt archive chứa secrets trong workspace được mở. Giữ `read_file` để đọc UTF-8; tool nhị phân không cấp quyền ghi hoặc thực thi. Cập nhật cả Gateway và Agent, sau đó refresh MCP discovery và nghiệm thu khả năng hiển thị của client riêng.

Xem [an toàn workspace](WORKSPACE_SAFETY.vi.md), [Git](WORKSPACE_GIT_OPERATIONS.vi.md) và [README](../README.vi.md).
