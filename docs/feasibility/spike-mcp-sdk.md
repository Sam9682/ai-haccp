# Spike: MCP SDK for Streamable HTTP (task 1.1)

## Result

**Decision: use the official `mcp` Python SDK for the `/mcp` transport. No hand-written JSON-RPC fallback is needed.**
Two behaviours of the SDK need handling in the dispatch layer (see "What does not work as the design assumes").

## Setup

- SDK version tested: `mcp==1.30.0` (installed in a throwaway venv, Python 3.14.4, with `starlette 1.10.0`, `uvicorn 0.58.0`, `pydantic 2.14.4`, `httpx 0.29.0`).
- App: `FastMCP("spike", stateless_http=True, json_response=True)` with one tool, `streamable_http_app()` wrapped in a plain ASGI middleware, served by uvicorn and exercised over real HTTP with `httpx`.
- The spike script was throwaway and is not committed. The legacy pin `mcp==1.0.0` in `src/backend/requirements.txt` was not touched. `src/backend/remote_mcp/requirements.txt` pins the newer release for the remote server.

## What works

| Check | Result |
|-------|--------|
| `initialize` | HTTP 200, `application/json` body (no SSE), no `mcp-session-id` header, so no session state in stateless mode (Req 7.7). |
| `tools/list` | Returns `inputSchema`, `outputSchema` (derived from a Pydantic return type) and `annotations`. |
| Annotations | `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint` all pass through unchanged (Req 8.8, 8.9). |
| `tools/call` | Returns `content` (text) plus `structuredContent` and `isError: false` (Req 7.5). |
| `ping` | HTTP 200, empty result. |
| Unknown tool (`delete_record`) | `isError: true`, "Unknown tool", nothing executed (Req 8.11). |
| Auth middleware | A plain ASGI middleware around the SDK app returns HTTP 401 with `WWW-Authenticate: Bearer resource_metadata="..."` and a JSON body before the SDK sees the request (Req 4.14, 5.3). |
| Stateless calls | Each call worked with no prior `initialize` on the same connection. |

## What does not work as the design assumes

1. **Argument validation errors.** With FastMCP, an invalid or missing argument comes back as HTTP 200 with `isError: true` and a text message containing the Pydantic error and a `errors.pydantic.dev` URL. The design (dispatch step 2) wants a JSON-RPC `-32602` error with `data.fields = [{path, problem}]`, and it wants no library internals in messages (Req 7.4, 8.10). The same applies to unknown tool names.
   Mitigation: do the scope check, JSON Schema validation and error mapping in our own `dispatch` (task 7.4). Register tools through the SDK's low-level `Server` `call_tool` handler (or a FastMCP subclass), driven by `TOOL_REGISTRY`, so the SDK's built-in argument validation and error text are not on the path. Task 7.4 must verify this against the installed version.
2. **`GET /mcp`.** In stateless mode the SDK still opens an SSE stream for `GET /mcp` and holds it open (the spike's GET timed out). nginx and the middleware should answer `GET /mcp` with 405 so idle streams do not hold connections.
3. **`serverInfo.version`** reports the SDK version. Set the server version explicitly in task 7.8.

## Not tested in this spike

- A bearer token validated against a real JWKS (the spike used a fixed string).
- Behaviour behind nginx with `proxy_buffering off`.
- Behaviour of the low-level `Server` handler for custom errors (mitigation 1). This is the first thing to confirm in task 7.4.
- ChatGPT as a client (covered by the feasibility gate, task 14).

## Fallback

If mitigation 1 does not hold in the installed version, replace the SDK transport with a hand-written JSON-RPC handler for `initialize`, `tools/list`, `tools/call` and `ping` behind the same middleware. The spike shows the wire format that handler must match.
