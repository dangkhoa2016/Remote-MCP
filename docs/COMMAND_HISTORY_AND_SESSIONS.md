# Device management, command history and concurrent sessions

🌐 Language / Ngôn ngữ: **English** | [Tiếng Việt](COMMAND_HISTORY_AND_SESSIONS.vi.md)

## Device identity and administration

Fresh Agent installations use the sanitized machine hostname as the default Device ID. Existing Agent IDs and credentials stay unchanged on upgrade. If two Agents share a hostname, set a distinct `KRW_DEVICE_ID` before enrolling; do not reuse the same identity concurrently.

In the authenticated `/devices` page, the owner can rename, revoke, or remove an enrolled Agent. Rename changes only the display label. Revoke blocks the credential but retains the record; Remove hides the record and denies that credential from reconnecting or re-enrolling. A fresh secret can be paired to the same hostname through explicit approval. Legacy env-configured Agent IDs must instead be removed from the deployment configuration and their secrets rotated.

## Command and output history

New installer configurations enable `KRW_COMMAND_HISTORY_ENABLED=1`. For an existing Agent, rerun the installer or enable the variable in its protected configuration. When enabled, the Agent keeps its own SQLite database at `~/.local/state/remote-mcp/commands.sqlite`; override with `KRW_COMMAND_HISTORY_DB` if necessary. The database must remain outside every remotely accessible workspace. The file is mode 0600.

Use `list_command_history(device_id, limit=20, workspace_id="default")` and `read_command_history_log(device_id, job_id, offset=0, max_bytes=4096, workspace_id="default")`. These MCP tools also require the Gateway CLI capability to be enabled. Only CLI/test jobs started through Remote-MCP are captured; this is not a general terminal recorder.

The Agent terminal reports safe CLI/test job lifecycle events (`queued`, `running`, and completion) with job ID, workspace, interpreter type, exit code and output byte count. It intentionally does not print command arguments, inline scripts, or stdout/stderr: use `read_cli_log` for a live job and `read_command_history_log` for retained output. CLI jobs are now recorded when first queued, even before execution. When upgrading, install the updated Agent bundle and restart the Agent to activate terminal logging. If the history MCP tools are missing from ChatGPT despite being listed by Gateway capabilities, refresh the MCP connection's discovered tools.

The store retains up to 200 records for 30 days, with at most 256 KiB of combined stdout/stderr per job. Inline shell/Python code is omitted from stored command metadata. Recognizable token/password patterns are redacted, but **arbitrary terminal output can still contain secrets or private data**. Do not print credentials in jobs or place the history DB on shared storage. Agent-local history survives Agent process restarts only while its storage remains intact; ephemeral Colab/Kaggle runtimes lose it on reset.

## Multiple ChatGPT sessions

An Agent configured with `KRW_AGENT_CONCURRENCY=4` serves up to four outstanding requests; the old runtime fallback is 1. Jobs are correlated by opaque request/job ID, not by a claimed ChatGPT conversation ID. Multiple reads may run simultaneously. Writes are exclusive per workspace, and a running or queued CLI/test job prevents other workspace mutation requests until the job finishes. Commands remain permission-gated, and long CLI/test jobs retain their per-Agent queue limits.

A disconnected chat does not authorize another user or session. Pending MCP requests still have Gateway deadlines, so this is **not** a durable distributed job queue. The deployment must be upgraded and the Agent restarted with the new bundle to enable the improvements. Validate with two ChatGPT chats after deployment.

### Agent terminal diagnostics

Set `KRW_LOG_COMMAND_OUTPUT=1` when installing or starting the Agent to opt in
to bounded command and output previews in its terminal logs. Inline scripts
are omitted and known credential patterns are masked. Arbitrary output may
still contain sensitive information; enable this only on a trusted terminal.
Output previews are emitted line by line while a background CLI/test job runs (combined stdout/stderr, up to 16 KiB of preview text; lines above 4 KiB are omitted). Programs may buffer their own output. Use the paginated job logs for additional output. Inline scripts remain omitted. The default is disabled.

### CLI timeout policy

The Agent owner sets `KRW_CLI_TIMEOUT_SECONDS` (default 3600; range 1–86400 seconds). `run_cli` and `run_shell` accept an optional `timeout_seconds` no greater than that Agent limit. `get_device_info` and job summaries report the effective limit and chosen timeout, respectively. Existing queue, cancellation and output limits still apply.

For an already installed Agent, its saved settings remain unchanged. After upgrading, a trusted owner can start it with `KRW_LOG_COMMAND_OUTPUT=1 KRW_CLI_TIMEOUT_SECONDS=3600 ~/.local/share/krw-agent/start.sh`. These two startup overrides take precedence over saved settings for that process. Command previews and output are bounded and best-effort redacted; inline script bodies are deliberately omitted. Never enable output logging on an untrusted terminal.
