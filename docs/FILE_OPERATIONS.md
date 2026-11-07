# Workspace file operations

🌐 Language / Ngôn ngữ: **English** | [Tiếng Việt](https://github.com/dangkhoa2016/Remote-MCP/blob/main/docs/FILE_OPERATIONS.vi.md)

The authorized Agent exposes scoped file and directory tools in Remote-MCP 1.0.0.

| Tool | Purpose |
| --- | --- |
| `read_file` | Read UTF-8 text with bounded output |
| `read_image` | Return original PNG/JPEG/WebP as native MCP image content (4 MiB, 40 MP) |
| `read_binary_file` | Read PNG/JPEG/WebP/ZIP in chunks up to 512 KiB (64 MiB per file) |
| `download_file` | Return original bytes as an embedded MCP resource (4 MiB) |
| `file_sha256` | Hash allowed regular files |
| `write_file` | Create or explicitly overwrite text |
| `edit_file` | Replace an exact text span with conflict checks |
| `search_files` | Search filenames and text inside an authorized workspace |
| `create_directory` | Create a directory, optionally with parents |
| `move_file` | Move a regular UTF-8 text file without silently overwriting |
| `delete_file` | Delete a permitted regular file with optional hash verification |
| `check_syntax` | Parse Python, JSON or TOML without execution |

Current limits: `write_file` up to 1 MiB; `read_file` up to 256 KiB per call; syntax checks up to 1 MiB; `search_files` up to 100 matches over 2,000 files and eight directory levels. Ordinary dotfiles and extensionless source files are supported, except protected names and Git metadata.

Writes require permission on **both** Gateway (`KRW_WRITE_ENABLED=1`) and Agent (`KRW_ALLOW_FILE_WRITES=1`). A fresh Agent installer may enable its default permission settings, but the Gateway opt-in remains independent. Explicit Agent overrides are respected.

File operations use workspace-relative paths, refuse symlink traversal and avoid unintended overwrites. A concurrent filesystem change can still cause a partial move or delete; always inspect operation results.

## Binary media and archives

Use `read_image(device_id, path, workspace_id="default")` for visual review. The original file bytes are preserved; no resize or pixel transformation is performed. The tool validates the image format, rejects animated images and limits dimensions to 40 megapixels. Native image and embedded resource results are limited to 4 MiB. Client support for displaying MCP image content or saving an embedded resource varies; a successful server result does not guarantee a client UI action.

Use `read_binary_file(device_id, path, offset=0, max_bytes=524288, workspace_id="default")` for a larger file (up to 64 MiB). Decode `data_base64` and check each `chunk_sha256`. Keep `sha256`, `size_bytes` and `version` from the first result, then pass the returned `next_offset` and `expected_version=version` until `eof` is true. Verify the reconstructed file size and SHA-256. The snapshot marker is not a cryptographic hash of the file; the separate SHA-256 validates the complete content. If the file changes, restart from offset zero after the producer has finished writing it.

The owner can also sign in to `/devices`, choose Download a workspace file, enter the Device ID, workspace ID and relative path, then download an authenticated attachment up to 64 MiB. This requires the device administration UI and MCP read tools to be enabled. The Gateway assembles and verifies the whole file before delivering it, with a 40-second assembly budget and two simultaneous browser transfers. A detected client disconnect cancels assembly and releases temporary storage and the transfer slot; a read already dispatched to an Agent may still finish. No public or presigned download URL is created. Native MCP assembly has a 35-second budget and supports two simultaneous assemblies per Gateway MCP process. Network or client timeouts can still prevent large transfers; use smaller files or chunk reads in that case.

Only PNG, JPEG, WebP and ZIP are supported, with suffix and signature checks. Read access remains restricted to authorized workspaces and regular files; protected names, traversal and symlinks are denied. ZIP contents are not extracted, scanned or certified safe by the Gateway. Do not place archives containing secrets in an exposed workspace. Keep the existing `read_file` tool for UTF-8 text; binary tools do not grant write or execution permissions. Update both Gateway and Agent, then refresh MCP discovery and verify native client rendering separately.

See [workspace safety](WORKSPACE_SAFETY.md), [Git operations](WORKSPACE_GIT_OPERATIONS.md) and [README](../README.md).
