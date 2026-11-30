# Workspace and CLI reliability

## English

- All managed file paths remain relative to the selected workspace. Parent traversal, absolute paths, protected names and symlinks remain denied. A source file matching a secret-name marker requires exact local-owner approval. Error messages distinguish these cases without echoing sensitive paths.
- Configure exact reviewed source paths using `KRW_APPROVED_SOURCE_PATHS_JSON` in the protected local Agent configuration. For example, for workspace `/content/krw-workspace`: `{"/content/krw-workspace":["Remote-MCP/tests/test_secret_hardening.py"]}`. Review the content first; never approve actual credential files. Restart the Agent after changing local configuration.
- Inline Bash via `run_shell` or exactly `["bash","-c",script]` accepts up to 65,536 UTF-8 bytes by default. `KRW_MAX_SHELL_SCRIPT_BYTES` can reduce this limit (1–65536); configure Gateway and Agent consistently. Older Agents retain their old cap until upgraded. Generic argv retains the 4096-byte per argument and 16384-byte total limits. Larger reviewed scripts should be saved as workspace source and executed through authorized CLI.
- `KRW_CLI_HOME_MODE=isolated` remains the default. A local owner may opt into `host` on a trusted dedicated machine already allowing arbitrary CLI. The Agent resolves HOME from the effective OS user's account database; it does not hard-code /root or trust a caller-supplied HOME. Host mode exposes the existing OS user's CLI configuration to trusted child processes, but does not copy Agent tokens, other host environment variables or host PATH. The safe PATH may append the OS user's .local/bin. Controlled tests retain temporary HOME. Arbitrary CLI is not an OS sandbox.
- Both settings can be persisted using the updated installer or by editing the protected local Agent configuration and restarting. Update both Gateway and Agent. Device info reports the Agent's effective HOME mode and inline script limit. CLI login should be verified with safe account/status commands, without reading or printing tokens. Tools using nondefault config locations may still require explicit configuration.

The repository also includes an owner-side discovery helper. Run from the Remote-MCP checkout:

```bash
python -m scripts.review_workspace_source_paths \
  --workspace /content/krw-workspace \
  --repository /content/krw-workspace/Remote-MCP
```

It lists only existing tracked source paths eligible for review, excludes symlinks and protected files, does not read contents, and does not approve any path. Review the actual file contents locally before adding individually approved paths to the protected Agent configuration. The output is not an approval manifest.

## Tiếng Việt

- Đường dẫn file phải tương đối với workspace đã chọn; giữ nguyên cơ chế chặn symlink, traversal và credentials.
- Nếu tên file mã nguồn chứa token/password/secret, chủ thiết bị kiểm tra nội dung và phê duyệt từng đường dẫn chính xác qua `KRW_APPROVED_SOURCE_PATHS_JSON` (ví dụ trên), rồi restart Agent. Không tự động cho phép cả thư mục chứa credentials.
- Script Bash inline mặc định tối đa 65.536 byte UTF-8; có thể giảm bằng `KRW_MAX_SHELL_SCRIPT_BYTES`. Không nâng giới hạn argv thông thường.
- HOME mặc định vẫn cách ly. Chủ thiết bị có thể bật `KRW_CLI_HOME_MODE=host` cho CLI tin cậy trên máy riêng đã bật quyền CLI. HOME được xác định theo OS user; không sao chép toàn bộ environment hoặc token Agent. Controlled test runner vẫn dùng HOME tạm.
- Cập nhật Gateway và Agent cùng nhau, kiểm tra giới hạn, chế độ HOME và login status thực tế của Modal, GitHub, Hugging Face. Không đọc/in token để kiểm tra.
