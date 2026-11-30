# MCP request tracing (diagnostic candidate)

## Configuration

- Existing `KRW_MCP_LOG_PROTOCOL_ERRORS=1` retains sanitized protocol error logs.
- Set `KRW_MCP_LOG_REQUESTS=1` on the **Gateway** to opt into metadata-only request tracing. Default: off. No Agent update is needed for this candidate.
- Do not change OAuth, CLI opt-ins, workspace boundaries, network bindings, or access policies.
- Verify deployment commit and persistent enrollment storage before any redeploy. Authenticated `health_check` reports the validated `RENDER_GIT_COMMIT` value, or `unknown`.

## Interpretation

The frontend generates a 24-hex-character request ID before routing. Client IDs are discarded. Only the fixed loopback backend and relay receive the generated ID. It is a correlation label, never an authorization credential.

Expected stages:
```
frontend_received
backend_forward_started
backend_received
tool_dispatch_started
relay_received
agent_job_acknowledged
relay_completed
tool_dispatch_completed
backend_completed
frontend_completed
```

Not every request produces every stage. Discovery and locally rejected calls need not dispatch to the Relay. The Agent acknowledgment is recorded only after a successful CLI enqueue response; it does not imply job completion. Status is the observed HTTP response status, and elapsed_ms is the time spent at the relevant layer. A missing status means no response start was observed.

No frontend_received event can be emitted for traffic rejected before the application; check deployment provenance, diagnostic configuration, and authorized infrastructure logs before concluding that an upstream layer blocked the request. Do not use alternate execution paths to bypass denials.

Only fixed stage names, generated IDs, status and elapsed time are logged. No command body, credentials, tool arguments, raw headers or exception text is added by this tracing feature. Existing logs remain unchanged.

## Verification gate

Run the existing regression suite and tests/test_request_trace.py in an authorized isolated checkout. Confirm exact SDK compatibility with the backend ASGI application, OAuth/transport denial behavior, request ID propagation across the SDK task boundary, and relay/Agent acknowledgment. Do not deploy the candidate until those checks pass. Turn off KRW_MCP_LOG_REQUESTS after the investigation to reduce log volume.
