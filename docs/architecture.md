# Architecture

This document describes how the remote MCP server, the OAuth server, the legacy REST API and PostgreSQL fit together, and which guarantees each layer provides. It follows the code under `src/backend/`.

Note on deployment files: the compose services `mcp-server`, `auth`, `migrate`, `backup` and the nginx routes described in [Topology](#topology) are delivered by Phase 7 (task 12). Until that phase is merged, `docker-compose.yml` still contains only the legacy `backend`, `frontend` and `nginx` services. See `docs/deployment.md` for the deployment steps.

## Topology

```mermaid
flowchart LR
  GPT[ChatGPT web / Android] -->|HTTPS| NGX
  Browser[Browser: login and consent] -->|HTTPS| NGX
  subgraph Docker network
    NGX[nginx: public TLS]
    MCP[mcp-server :8001]
    AUTH[auth :8002]
    API[api: legacy REST :8000]
    FE[frontend: optional profile]
    PG[(postgres: private)]
    BK[backup]
    MIG[migrate: one-shot]
  end
  NGX -->|/mcp, /.well-known/oauth-protected-resource| MCP
  NGX -->|/oauth, /login, /account, /.well-known/oauth-authorization-server| AUTH
  NGX -->|/api| API
  NGX -.->|/| FE
  MCP --> PG
  AUTH --> PG
  API --> PG
  BK --> PG
  MIG --> PG
```

## Services

| Service | Exposure | Purpose | Database role |
|---------|----------|---------|---------------|
| `nginx` | Public 80 (redirect only) and 443 | TLS, HSTS, routing, per-IP rate limiting, body size limit, hides `/metrics` | none |
| `mcp-server` | Internal 8001 | `/mcp`, protected-resource metadata, `/health`, `/ready`, `/metrics`, `/exports/{token}` | `haccp_app` |
| `auth` | Internal 8002 | OAuth endpoints, JWKS, login and consent pages, grant management | `haccp_auth` |
| `api` | Internal 8000 | Existing REST API (`main.py`) | `haccp_app` |
| `postgres` | Private network | Data, WAL archiving | owner `haccp_owner` |
| `backup` | None | Daily full backup, retention, restore drill | read-only data volume |
| `migrate` | None, runs once | Role provisioning and `alembic upgrade head` | `haccp_owner` |
| `frontend` | Through nginx | Legacy React app, compose profile `frontend` | none |

`mcp-server` and `auth` share one code base and image and run as separate containers. `mcp-server` keeps no session state: it uses the MCP SDK's `StreamableHTTPSessionManager` with `stateless=True` and `json_response=True`, so any replica can answer any request. Each container runs one worker and scales by replicas. The server calls no other LLM API.

## Code layout

```
src/backend/
  services/        Business services. No FastAPI or MCP imports.
    context.py       TenantContext, Role, Membership, permission matrix
    errors.py        ErrorCode (closed set of ten) and ServiceError
    uow.py           unit_of_work, commit classification, FaultInjector, startup role guard
    policy.py        evaluate_range, active confirmed policy resolution
    schedule.py      pure functions: expected control instances and statuses
    temperatures.py, cleanings.py, incidents.py, corrections.py
    configuration.py, status.py, exports.py
    audit.py         write_event, hash chain, verify_chain, external anchor
    idempotency.py   fingerprint, run_idempotent
    maintenance.py   retention and anchoring jobs (owner role)
  remote_mcp/      MCP transport
    app.py           Starlette app, routes, middleware chain
    auth.py          bearer authentication, grant check, rate limit
    registry.py      TOOL_REGISTRY: the 22 tools, scopes, roles, schemas, annotations
    dispatch.py      per-call pipeline
    handlers_config.py, handlers_records.py, handlers_incidents.py
    metrics.py       the ten haccp_* metrics
  oauth/           Authorization server
    app.py, routes.py, service.py, store.py, clients.py, settings.py
    keys.py, tokens.py, pkce.py, hashing.py
    login.py, identity.py   login page and the hook into the existing password and SSO checks
    throttle.py, account.py, audit.py
  migrations/      Alembic environment and revisions 0001 to 0006
  main.py          Legacy REST API
  mcp_server.py    Legacy stdio MCP server
```

The services package is the only place where compliance logic lives. MCP handlers and REST endpoints call the same functions (for example `services.policy.evaluate_range`). The new packages do not import the `shared` submodule, and `scripts/check_no_shared_imports.sh` enforces this.

## Tenant context and row-level security

### Database roles

| Role | Used by | Properties |
|------|---------|------------|
| `haccp_owner` | `migrate`, maintenance jobs | Owns tables, runs Alembic. Not a superuser. |
| `haccp_app` | `api`, `mcp-server` | No superuser, no `BYPASSRLS`, `NOINHERIT`, owns nothing. |
| `haccp_auth` | `auth` | Same restrictions as `haccp_app`, with narrower grants. |

`scripts/db/provision_roles.sql` creates the roles idempotently, with passwords read from environment variables at run time. At startup `api` and `mcp-server` check the role (`check_role_safety` in `services/uow.py`) and refuse to start if it is a superuser, has `BYPASSRLS`, or owns a business table.

### Unit of work

Every database access goes through `unit_of_work(ctx)`. It opens a transaction and runs `set_config('app.tenant_id', ..., true)` and `set_config('app.establishment_ids', ..., true)` before any query. The `true` flag makes the setting local to the transaction, so it disappears at commit or rollback and cannot leak to the next request on a pooled connection. The REST API gets the same behavior through its `get_db` dependency, built from the user in the legacy JWT.

### Policies

RLS is enabled and forced on every table that has an `organization_id` column. Policies compare `organization_id` with `NULLIF(current_setting('app.tenant_id', true), '')::int`. When the setting is missing the comparison yields null and no row is visible or writable, so a forgotten context returns nothing instead of everything. Establishment-scoped tables also check `establishment_id` against `app.establishment_ids`. A tenant-wide membership puts all establishment ids of the tenant in that setting. A restricted user gets only theirs.

On legacy tables extended by the migrations, the policy adds `OR establishment_id IS NULL` so the REST API keeps seeing legacy rows. The MCP services never select those rows. Legacy rows with `organization_id IS NULL` are invisible to `haccp_app`. The migration reports their count and does not guess an owner.

`organizations` and `users` use a policy limited to the caller's tenant. `configuration` has no tenant column and stays outside RLS, and the MCP path never reads it. Composite foreign keys that include `organization_id` stop a row from referencing a parent of another tenant.

### Security-definer functions

Lookups that happen before a tenant is known go through functions owned by `haccp_owner`, with a fixed `search_path`, each granted to one role:

- `auth_find_user(username)`: the columns needed to verify a login.
- `auth_grant_status(grant_id)`: whether the grant is active, plus user and tenant.
- `metrics_open_incidents()`: a bare count for a gauge, so the application role gets no cross-tenant read.

### Append-only records

New record tables (`corrective_actions`, `record_corrections`, `audit_events`, `idempotency_keys`, policy tables) are granted `SELECT, INSERT` only. Extended legacy tables must still accept legacy `PUT` and `DELETE`, so a `BEFORE UPDATE OR DELETE` trigger `forbid_governed_mutation()` (`ENABLE ALWAYS`) raises when `OLD.is_governed IS TRUE`. On `incidents` it allows an update that changes only the status and closure fields. A correction inserts a new row that points to the old one through `supersedes_id`. The views `temperature_records_effective` and `cleaning_records_effective` return the rows that no later row supersedes. The legacy REST endpoints turn the trigger error into HTTP 409 for governed rows.

## Request path of an MCP call

1. nginx forwards `POST /mcp` to `mcp-server`.
2. `AuthMiddleware` reads the bearer token and validates signature, `iss`, `aud` and `exp`. It then calls `auth_grant_status` so a revoked grant or an inactive user fails on the next request. Any failure returns HTTP 401 with `WWW-Authenticate: Bearer resource_metadata="<MCP_RESOURCE_METADATA_URL>"` (default `<PUBLIC_BASE_URL>/.well-known/oauth-protected-resource`) before any tool code runs. No static token is accepted.
3. The middleware loads memberships, builds the `TenantContext`, and applies the per-user rate limit through the `rate_limits` table (HTTP 429 with `Retry-After`).
4. `dispatch` checks the scope, validates the arguments against the tool's JSON Schema (`additionalProperties: false`, no tenant or operator field), resolves the establishment, checks the Role, and runs the handler inside `unit_of_work`. Write tools run through `run_idempotent`.
5. The result is returned as `structuredContent` plus a one-line French summary. Usage goes to `usage_logs` and to the metrics.

Authorization needs both layers: the token scope and the user's Role for the target establishment. `tools/list` is filtered by scope only, because the Role depends on the establishment named in the call. Errors use a closed set of ten codes and never carry stack traces, SQL or internal ids. An id that does not exist and an id in another tenant produce the same message.

## OAuth 2.0 flow

The `auth` service implements Authorization Code with PKCE S256.

1. The client calls `/oauth/authorize` with `client_id`, `redirect_uri`, `scope`, `state`, `code_challenge`, `code_challenge_method=S256` and `resource`. A missing challenge or another method returns `invalid_request`. An unknown client or a redirect URI that does not match exactly shows an error page and does not redirect.
2. The user signs in on `/login`, which reuses the existing password check (through `auth_find_user`) or the SSO callback. Only the authenticated user id leaves that step. No legacy JWT is issued. The pending request is kept server-side and referenced by a signed, `HttpOnly`, `SameSite=Lax` cookie. Failed logins are throttled per account and per source address.
3. The consent page (French) shows the client name and the ten scopes. Forms carry a CSRF token. Approval creates an `oauth_grants` row and a code of 256 random bits, stored as a SHA-256 hash, valid 60 seconds.
4. `/oauth/token` exchanges the code in one transaction: it marks the code used (`UPDATE ... WHERE used_at IS NULL`), checks expiry, client, redirect URI and `BASE64URL(SHA256(code_verifier))` with a constant-time compare. A second use of a code returns `invalid_grant` and revokes the grant with every token issued from it.
5. The response carries an ES256 access token (15 minutes by default, 60 at most) and an opaque refresh token (256 random bits, stored as a hash, 30 days). Access token claims are `iss`, `aud` (`<PUBLIC_BASE_URL>/mcp`), `sub`, `org`, `scope`, `sid`, `jti`, `iat`, `exp`, with `kid` in the header.
6. Refresh rotates the token inside its family. Presenting a used refresh token revokes the grant.

`OAUTH_SIGNING_KEYS` holds PEM keys: the first signs and all verify through `/oauth/jwks.json`. A rotation adds the new key, promotes it, and retires the old one after the maximum token lifetime. Refresh tokens are opaque, so rotating keys does not invalidate them. Clients come from `OAUTH_PREREGISTERED_CLIENTS`. Dynamic registration is available at `/oauth/register` only when `OAUTH_DCR_ENABLED` is set. Every metadata URL is built from `PUBLIC_BASE_URL`. A user lists and revokes their own grants at `/account/grants`, and a Client_Admin can revoke any grant of the tenant.

## Idempotency and PERSISTENCE_UNKNOWN reconciliation

All 10 write tools require an `idempotency_key`. `run_idempotent` works as follows:

1. It takes an advisory lock on `tenant:operation:key` inside a new transaction.
2. If a key row exists with the same fingerprint (SHA-256 of the canonical JSON of the operation, resolved establishment and arguments, key excluded), it returns the stored response with `idempotent_replay: true` and writes nothing. A different fingerprint returns `IDEMPOTENCY_CONFLICT`.
3. Otherwise it runs the work, inserts the key row with the stored result, and commits. Business rows, the audit event and the key row commit in one transaction, so a committed request always has a key row and a rolled-back one never does.

The commit has three outcomes, classified in `services/uow.py`:

| Outcome | Condition | Result |
|---------|-----------|--------|
| Not committed | An error occurs before `COMMIT` is sent | Rollback. Connection failures return `DATABASE_UNAVAILABLE`. `persisted` is never true. |
| Committed | `COMMIT` returned normally | `persisted: true`, set only after the commit returns. |
| Unknown | The connection fails or times out while `COMMIT` is in flight | `PERSISTENCE_UNKNOWN`. `persisted` is never true. |

After `PERSISTENCE_UNKNOWN` or a lost response, the client retries with the same key. If a key row exists the first attempt committed and the stored result is replayed. If none exists, the first attempt did not commit and the work runs again. Concurrent duplicates serialize on the advisory lock, and the unique index on tenant, operation and key is the backstop: a unique violation rolls back and re-reads the stored result.

Key rows are deleted by an owner-role job after `IDEMPOTENCY_RETENTION_DAYS` (default 30). A retry after that window is outside the guarantee. Audit events for refused writes are written in a second short transaction so the refusal is recorded even though the business transaction rolled back.

For tests, `FaultInjector` can fail a connection before `COMMIT` (T10) or drop the response after a real commit (T24). It is active only with `HACCP_TEST_FAULTS=1` and startup is refused when `ENVIRONMENT=production`.

## Audit, hash chaining and anchoring

`audit.write_event` runs inside each write service's transaction. The `details` column is built from a per-action whitelist, so a password, code or token cannot be copied in by accident.

When `AUDIT_HASH_CHAIN=true`, each tenant has a chain. An advisory lock serializes appends. Each event gets `seq = last_seq + 1`, `prev_hash` set to the previous hash, and `hash = SHA256(prev_hash || canonical_json(event))`. `verify_chain` recomputes the chain and reports the first break. When `AUDIT_ANCHOR_URL` is set, a scheduled job (`services/maintenance.py`) posts the latest `(tenant, seq, hash)` to that endpoint. A failure increments a metric and is retried on the next run. It never blocks writes.

**What this protects against.** The chain is tamper evidence, not absolute tamper-proofing. Editing or deleting an event in the middle of a chain breaks the hashes that follow, and `verify_chain` reports it. A user with the owner role could rewrite a whole chain consistently. Only the external anchor, held outside the database, reveals such a rewrite. Without an anchor, the chain detects partial tampering only.

## Other runtime behavior

- `/ready` checks that the database answers and that `alembic_version` is at the expected head, and returns 503 otherwise. `/health` checks the database only.
- `/metrics` requires `Authorization: Bearer ${METRICS_TOKEN}`. nginx does not expose it publicly. Label values come from closed sets, so no user, tenant or personal data appears.
- `/exports/{token}` serves a generated export once. The token is stored as a hash, bound to user and tenant, valid 10 minutes, and the user must still be active. Anyone who holds the URL inside that window can download the file once, which is a residual risk.
- CORS is limited to `CORS_ALLOWED_ORIGINS`.
- No threshold is hardcoded. The MCP path reads only confirmed rows of `temperature_policies` and never reads `user_temperature_ranges` or the global `configuration` table.

## Legacy stdio MCP server

`src/backend/mcp_server.py` (11 tools) and `src/mcp_server.py` are unchanged. They keep their tool names and arguments and still depend on the legacy `mcp==1.0.0` pin in `src/backend/requirements.txt`. The remote server does not import them. It has its own requirements file, `src/backend/remote_mcp/requirements.txt`, with a newer `mcp` release that supports Streamable HTTP. The REST API keeps every endpoint path and schema. The only visible changes are the added `*_unconfirmed` fields in range responses, the new `POST /temperature-ranges/confirm` endpoint, and HTTP 409 on `PUT` or `DELETE` of governed rows.
