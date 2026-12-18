# Fix: remote MCP endpoint not reachable (ChatGPT integration)

## Current setup: centralized HTTPS reverse proxy, port 443

The legacy public port 6232 is gone from everything the server advertises. Public identifiers:

| Item | Value | Variable |
| --- | --- | --- |
| MCP resource identifier and token `aud` | `https://agentic-ai-plateform.com/admin/ai-haccp/mcp` | `MCP_PUBLIC_RESOURCE_URL`, `OAUTH_TOKEN_AUDIENCE` |
| OAuth issuer | `https://agentic-ai-plateform.com` | `OAUTH_ISSUER` |
| Resource metadata URL (in `WWW-Authenticate`) | `https://agentic-ai-plateform.com/.well-known/oauth-protected-resource/admin/ai-haccp/mcp` | `MCP_RESOURCE_METADATA_URL` |
| Authorization server metadata | `https://agentic-ai-plateform.com/.well-known/oauth-authorization-server` | derived from the issuer |
| OAuth endpoints, exports | `https://agentic-ai-plateform.com/admin/ai-haccp/oauth/...` | `PUBLIC_BASE_URL` |

Challenge returned for an unauthenticated MCP request (HTTP 401):

```
WWW-Authenticate: Bearer resource_metadata="https://agentic-ai-plateform.com/.well-known/oauth-protected-resource/admin/ai-haccp/mcp"
```

### Where port 6232 appeared

- `PUBLIC_BASE_URL=https://agentic-ai-plateform.com:6232` in `.env` (the root of every advertised
  URL: issuer, `aud`, `resource_metadata`, OAuth endpoints, export links). Already replaced by the
  prefix form, but the running containers still carried the old value.
- Docs, `tests/e2e` default URL and the compose project name `ai-haccp-1-6232` (an internal Docker
  name, not advertised).
- No source file hardcodes it. The server now refuses any advertised URL with a port other than 443
  (loopback excepted), so it cannot come back through configuration.

### Internal versus advertised addresses

Internal: `mcp-server:8001`, `auth:8002`, `api:9001`, `frontend:9002`, nginx `80/443` inside the
Docker network. Unchanged. Advertised URLs come only from the variables above and never from
request headers (`Host`, `X-Forwarded-*`), which a client could forge. Defaults when only
`PUBLIC_BASE_URL` is set: issuer = base, resource = audience = `<base>/mcp`, metadata =
`<base>/.well-known/oauth-protected-resource`. `OAUTH_TOKEN_AUDIENCE` must equal
`MCP_PUBLIC_RESOURCE_URL`; startup fails otherwise, so resource identifier, OAuth `resource`
parameter, token `aud` and MCP validation cannot diverge.

### Action required on the centralized reverse proxy (outside this repository)

Two discovery URLs live at the domain root, outside the `/admin/ai-haccp` prefix. Today the
platform proxy sends them to the platform application, which answers 404 HTML. Add routes, without
authentication, without the SPA fallback, without stripping the path, to this application's nginx
(`ai-haccp-frontend-component`):

- `PathPrefix(/.well-known/oauth-protected-resource/admin/ai-haccp)` and
  `Path(/.well-known/oauth-authorization-server)`, with higher priority than the platform catch-all.
- Forward `Authorization` and return `WWW-Authenticate` unchanged.
- Trust and set `X-Forwarded-*` only at the proxy. This repository's nginx accepts `X-Forwarded-For`
  only from private ranges (`set_real_ip_from`, `conf/nginx.conf.template`) and uvicorn trusts
  `--proxy-headers` only from `FORWARDED_ALLOW_IPS` (default `127.0.0.1`).

### Impact of the issuer and audience migration

- Access tokens (15 min) issued with the old issuer/audience fail validation (401 with the new
  challenge). Clients refresh or re-authorize.
- Refresh tokens and grants are stored by hash and bound to the client, not to the audience, so a
  refresh returns a token with the new issuer and audience. No data migration.
- Registered clients (DCR and preregistered) stay valid: client ids and redirect URIs are unchanged.
- Clients that cached the old metadata (ChatGPT connector) must refresh discovery. If the connector
  keeps the old resource, remove and add it again.
- Signing keys and `kid` are unchanged, so the JWKS does not change.
- Rollback: restore the previous variables and recreate `mcp-server`, `auth`.

### Verify after deployment

```bash
curl -si -X POST https://agentic-ai-plateform.com/admin/ai-haccp/mcp -H 'Accept: application/json, text/event-stream' -d '{}'   # 401 + new challenge
curl -si https://agentic-ai-plateform.com/.well-known/oauth-protected-resource/admin/ai-haccp/mcp   # 200 JSON
curl -si https://agentic-ai-plateform.com/.well-known/oauth-authorization-server                       # 200 JSON
MCP_E2E_TOKEN=<token> pytest tests/e2e/test_public_mcp_endpoint.py --noconftest
pytest tests/test_public_discovery.py                                                                  # offline regression
```

The sections below describe the earlier fix for the nginx routing and are kept for history.
Their `:6232` URLs are obsolete.

---

# Earlier fix: nginx routing (historical)

Previous public endpoint: `https://agentic-ai-plateform.com:6232/mcp` (obsolete)

## Root cause

1. `conf/nginx.conf.template` had no location for `/mcp`, `/.well-known/*`, `/oauth/*`,
   `/account/*` or the OAuth part of `/login`. Every such request fell into `location /`
   and was proxied to the React container. Result: `GET /mcp` returned the SPA
   `index.html` (200, `text/html`), `POST /mcp` returned 405 from the static server.
2. The MCP server (`mcp-server:8001`) and the auth server (`auth:8002`) were running and
   healthy. They only listened on the internal Docker network, and nginx never forwarded to them.
   The backend already implements Streamable HTTP (official `mcp` SDK, stateless, JSON responses).
3. `PUBLIC_BASE_URL` in `.env` was `https://agentic-ai-plateform.com:8081`. The public port is
   6232, so the token issuer, the token audience (`<base>/mcp`), the `WWW-Authenticate`
   `resource_metadata` URL and the OAuth metadata all pointed at the wrong origin.
4. The server-level CORS block sent `Access-Control-Allow-Origin: *` together with
   `Access-Control-Allow-Credentials: true` (invalid combination, repeated in each location).

## Modified files

| File | Change |
| --- | --- |
| `conf/nginx.conf.template` (source) and `conf/nginx.conf` (generated by `deployApp.sh`) | Upstreams `mcp_backend` (8001) and `auth_backend` (8002). Locations: `~ ^/mcp/?$`, `^~ /.well-known/oauth-protected-resource`, `^~ /exports/` to MCP; `^~ /.well-known/`, `^~ /oauth/`, `^~ /account/`, `^~ /login/sso`, `= /login` to auth. `/login` goes to auth only for POST or when the `haccp_oauth_pending` cookie is set, otherwise to the SPA. MCP locations: HTTP/1.1, `proxy_buffering off`, `proxy_request_buffering off`, `gzip off`, no nginx CORS headers (the apps own CORS), `Authorization` and `Mcp-*` headers forwarded unchanged. Removed the server-level CORS block and every `Allow-Credentials` header. |
| `src/backend/remote_mcp/app.py` | Added `/.well-known/oauth-protected-resource/mcp` (RFC 9728 path form). |
| `docker-compose.yml` | `frontend-component` healthcheck: fails unless nginx returns MCP protected-resource JSON (detects an SPA fallback). |
| `.env` (not tracked) | `PUBLIC_BASE_URL=https://agentic-ai-plateform.com:6232`. |
| `tests/e2e/test_public_mcp_endpoint.py` | New end-to-end test against the public URL. |

No database migration, no change to business services, PostgreSQL is still only on the
private `db-network`. Authentication stays on.

## Deployment procedure

```bash
# 1. PUBLIC_BASE_URL in .env must be the public origin including the port.
grep ^PUBLIC_BASE_URL .env     # https://agentic-ai-plateform.com:6232
# 2. Regenerate nginx.conf from the template and redeploy (normal path):
./deployApp.sh                 # runs generate_nginx_config, then compose up
# Manual equivalent for this project (USER_ID=1, ports from deployApp.sh):
export HTTPS_PORT=6232 HTTP_PORT=6233 HTTP_PORT2=6237 USER_ID=1
sed "s/\${USER_ID}/1/g" conf/nginx.conf.template > conf/nginx.conf
docker compose -p ai-haccp-1-6232 up -d --build --no-deps mcp-server auth
docker compose -p ai-haccp-1-6232 up -d --force-recreate --no-deps frontend-component
docker exec ai-haccp-frontend-component-1-6232 nginx -t
```

`PUBLIC_BASE_URL` changes the token audience: tokens issued before the change are invalid.

## Test results (public endpoint, 2026-12-18)

Run: `MCP_E2E_TOKEN=<token> pytest tests/e2e/test_public_mcp_endpoint.py --noconftest`

- 11 passed. Without a token, 7 pass and 4 skip.
- `GET` and `POST /mcp` without a token: 401, `application/json`, `WWW-Authenticate: Bearer resource_metadata="https://agentic-ai-plateform.com:6232/.well-known/oauth-protected-resource"`. No HTML.
- Protected resource metadata (both URL forms) and authorization server metadata: correct issuer, `code_challenge_methods_supported: ["S256"]`, JWKS served.
- Token `aud` = `<base>/mcp`, `iss` = `<base>`.
- `initialize`, `notifications/initialized`, `tools/list`, `tools/call get_user_context`: valid JSON-RPC.
- `list_temperature_records` on an establishment outside the caller's tenant: `ACCESS_DENIED`.
- `/`, `/login` (SPA), `/api/health`: unchanged. No `Access-Control-Allow-Origin: *`, no credentials header.
- A revoked grant's token returns 401.
- The test token was minted with the real `TokenService` for the seeded `sso_user@demo.com`
  (read scopes only) and its grant was revoked afterward. This left one inert row in
  `oauth_clients` (`e2e-test-client`, redirect `https://e2e.invalid/cb`); `haccp_auth`
  cannot delete it.

## ChatGPT client registration (resolved)

ChatGPT needs a registered OAuth client. `OAUTH_DCR_ENABLED=true` is now set in `.env` and the
`auth` service was recreated, so the authorization server advertises
`registration_endpoint` (`<base>/oauth/register`, RFC 7591) and ChatGPT registers itself.
Registration is limited to HTTPS redirect URIs, public clients (`none`), the supported scopes,
and `OAUTH_DCR_MAX_PER_HOUR` (default 10) per source.

Verified on the public URL: registration returns 201; an `http://` redirect URI returns 400;
`/oauth/authorize` with S256 redirects to the OAuth login page; `plain` and a missing
challenge are refused; the login page is served by the auth service when the pending-request
cookie is present and by the SPA otherwise. One test registration (`ChatGPT`, redirect
`https://chatgpt.com/connector_platform_oauth_redirect`) remains in `oauth_clients`; the auth role cannot delete it.

To use a fixed client instead, leave DCR off and set `OAUTH_PREREGISTERED_CLIENTS`
(`[{"client_id":"chatgpt","client_name":"ChatGPT","redirect_uris":["<redirect URI>"]}]`).

Not verified: the login itself. The only existing user is the seeded SSO user, which has no
password, so sign in must go through the SSO button (`SSO_PROVIDER_URL` etc.) or with a user
that has a password. The final check is adding the connector in ChatGPT.
