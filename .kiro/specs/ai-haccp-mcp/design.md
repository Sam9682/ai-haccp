# Design Document

## Overview

This design turns the existing AI-HACCP FastAPI application into a service that ChatGPT (web and Android) can use through a remote MCP server. The existing REST API and the stdio MCP server keep running. The design adds:

- a multi-tenant data model built by additive Alembic migrations,
- PostgreSQL row-level security (RLS) enforced for a non-bypass application role,
- a built-in OAuth 2.0 authorization server (Authorization Code with PKCE S256),
- a stateless remote MCP server at `/mcp` exposing exactly 22 tools,
- one service layer (`Business_Services`) used by both the REST API and the MCP server,
- idempotent writes that reconcile after a lost response (T24),
- append-only records with linked corrections, an audit log, register export, metrics, and encrypted backups,
- an acceptance suite for T01 to T24 and a documented Android feasibility gate.

The implementation language is Python 3 (FastAPI, SQLAlchemy 2, psycopg2, Alembic, pytest, Hypothesis). Code samples use Python.

### Key design decisions

| # | Decision | Reason |
|---|----------|--------|
| D1 | Compliance logic lives only in `services/`. MCP tools and REST endpoints call the same functions. | Req 14.1, 14.5, 24.1 |
| D2 | Tenant isolation is enforced by PostgreSQL (RLS, non-owner non-BYPASSRLS role, per-transaction `set_config(..., true)`). The service layer also checks establishment membership. | Req 2 |
| D3 | The remote MCP server and the OAuth server share one code base and image, and run as separate containers (`mcp-server`, `auth`). | Req 24.8 |
| D4 | Legacy tables are extended, not replaced. Rows written by the new services are "governed" (`is_governed = true`) and are append-only. Legacy rows and legacy REST behavior stay as they are. | Req 1.2, 3.1, 18 |
| D5 | Schema changes come only from Alembic. `create_all` keeps creating only the legacy tables. | Alembic is listed in `requirements.txt` but unused |
| D6 | Writes carry an `idempotency_key`. The key row commits in the same transaction as the business rows, so a retry can tell whether the first attempt committed. | Req 20, T24 |

## Differences between proposed architecture and existing implementation

The repository was inspected before writing this design (`models.py`, `schemas.py`, `main.py`, `scripts/init.sql`, `requirements.txt`).

| Area | Existing implementation | Proposed | Resolution |
|------|------------------------|----------|------------|
| Tenant | `organizations` with integer id. Most business tables have a nullable `organization_id`. | Tenant on every row, enforced by the database | Keep `organizations` as Tenant. New tables have `organization_id NOT NULL`. RLS applies to every table that has `organization_id`. Legacy rows with `organization_id IS NULL` become invisible to the application role. The migration reports their count and does not guess an owner. |
| Establishment | None | `establishments` with timezone | New table. Legacy rows keep `establishment_id NULL`. |
| `users` | `role` is a free string (`admin`, `manager`, `staff` in `init.sql`). One `organization_id` per user. | Memberships with a Role per establishment | New `memberships` table, backfilled with one tenant-wide membership per active user: `admin` → Client_Admin, `manager` → Manager, anything else → Operator (least privilege). The mapping is in `migrations/role_mapping.py` and can be overridden by an environment variable. |
| `TemperatureLog` | `location`, free-string `equipment_id`, `temperature` DECIMAL(5,2), `is_within_limits`, `created_at`. REST has `PUT` and `DELETE`. | `temperature_records` with policy version, source, supersedes, thresholds | Logical `temperature_records` is the physical `temperature_logs`, extended with nullable columns. The string `equipment_id` stays. New `equipment_ref_id` links to `equipment`. |
| `CleaningRecord` | `area`, `cleaning_type`, `performed_by`, `notes`, `created_at` | zone, date, time, result, observations | Logical `cleaning_records` is the physical table, extended. |
| `Incident` | `title`, `severity`, `category`, `status`, text `corrective_actions`, `resolved_at` | Linked to its source record, with corrective actions and closure data | Extended with link and closure columns. The text field stays. New table `corrective_actions`. |
| `CleaningPlan`, `RoomCleaning` | Plan has a JSON list of room names and a frequency string. Room cleaning is an event row. | `cleaning_zones`, versioned `cleaning_policies` | New tables. The legacy tables are not read by the new tools and are not migrated, because a room name is not a zone with an id. |
| `Configuration` | Global key/value table without `organization_id`, seeded with numeric temperature limits. | Per-establishment configuration | Unchanged and outside RLS (global). The MCP code path never reads it (Req 9.11). |
| `UserTemperatureRange` | Per-user row with Python-side defaults 0/4, -25/-18, 15/25. `UserTemperatureRangeCreate` repeats them. `main.py` creates a default row when none exists, and help text quotes safe ranges. | No silent thresholds | Defaults removed from the model, the schema, and the create-default branch. Rows equal to the former defaults are marked unconfirmed per category. See [No silent thresholds](#no-silent-thresholds). |
| Schema management | Three DDL sources: `scripts/init.sql`, models with `create_all`, ad hoc scripts. No Alembic revisions. | Versioned additive migrations | Alembic with baseline `0001` that creates legacy tables only if absent, then additive revisions. `init.sql` stays for first boot. A one-shot `migrate` service runs Alembic. |
| MCP | Two stdio servers (`src/mcp_server.py`, `src/backend/mcp_server.py`). The backend pins `mcp==1.0.0`, which predates Streamable HTTP. | Remote Streamable HTTP server | New package `src/backend/remote_mcp/` with its own requirements file and a newer `mcp` release that supports `stateless_http` and `json_response`. The legacy pin is not touched. A spike at the start of implementation confirms the SDK. If it falls short, a hand-written JSON-RPC handler (`initialize`, `tools/list`, `tools/call`, `ping`) replaces it. |
| Authentication | Existing JWT login and SSO in `main.py` with one secret | OAuth 2.0 server | New `oauth/` package that reuses the existing password check and SSO session. Access tokens are asymmetric JWTs with `kid`. |
| Database role | The application most likely connects as the owner | Non-owner, no BYPASSRLS | Roles `haccp_owner`, `haccp_app`, `haccp_auth`, provisioned by `scripts/db/provision_roles.sql` in the `migrate` service. |
| Frontend | React app always started | Optional profile | `frontend` gets `profiles: ["frontend"]`. |
| `shared` submodule | Present, not audited | Recorded dependency | Documented with URL, pinned commit, and "not audited". New packages must not import it (Req 30.2). A CI check greps for `import shared` and `from shared`. |
| Hardcoded limits elsewhere | `configuration` seed rows, help text in `main.py`, legacy `is_within_limits` logic | None in the MCP path | Legacy REST evaluates compliance through `services.policy.evaluate_range` with confirmed ranges only. A static test scans `remote_mcp/`, `services/`, and `docs/chatgpt-instructions.md` for numeric limits. |

## Architecture

### Topology

```mermaid
flowchart LR
  subgraph Internet
    GPT[ChatGPT web / Android]
    Browser[Browser: login and consent]
  end
  GPT -->|HTTPS| NGX
  Browser -->|HTTPS| NGX
  subgraph Docker network
    NGX[nginx: public TLS]
    MCP[mcp-server]
    AUTH[auth]
    API[api: legacy REST]
    FE[frontend: optional profile]
    PG[(postgres: private)]
    BK[backup]
    MIG[migrate: one-shot]
  end
  NGX -->|/mcp, protected-resource metadata| MCP
  NGX -->|/oauth, /login, authorization-server metadata| AUTH
  NGX -->|/api| API
  NGX -.->|/| FE
  MCP --> PG
  AUTH --> PG
  API --> PG
  BK --> PG
  MIG --> PG
```

### Services

| Compose service | Exposure | Role | DB role |
|-----------------|----------|------|---------|
| `nginx` | Public 80 (redirect only) and 443 | TLS termination, HSTS, routing, IP rate limiting, body size limit, hides `/metrics` | none |
| `mcp-server` | Internal 8001 | `/mcp`, protected-resource metadata, `/health`, `/ready`, `/metrics`, `/exports/{token}` | `haccp_app` |
| `auth` | Internal 8002 | OAuth endpoints, JWKS, login and consent pages, metadata | `haccp_auth` |
| `api` | Internal 8000 | Existing REST API (`main.py`) | `haccp_app` |
| `postgres` | Private network only | Data. `archive_mode=on`, `archive_timeout=60` | owner `haccp_owner` |
| `backup` | None | Daily full backup, retention, restore drill | read-only data volume |
| `migrate` | None, runs once | `alembic upgrade head` and role provisioning as `haccp_owner` | `haccp_owner` |
| `frontend` | Through nginx | Legacy React app, profile `frontend` | none |

`mcp-server` keeps no session state. It runs the MCP SDK in stateless mode with JSON responses, so any replica can serve any request (Req 7.7, 24.2). Each container runs one worker, and scaling is by replicas, which keeps `prometheus_client` metrics simple.

### nginx

- Port 80 only redirects to HTTPS (Req 7.6).
- `/mcp` has `proxy_buffering off` and a 120 s read timeout.
- `limit_req` per source IP on `/oauth/token`, `/oauth/authorize`, `/login`, and `/mcp` is the coarse outer limit. The per-user limit is in the application.
- `/metrics` returns 404 on the public server block. Prometheus scrapes `mcp-server:8001/metrics` on the internal network with a bearer token (`METRICS_TOKEN`).
- Auth pages carry `Content-Security-Policy`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer`.

### Code layout

```
src/backend/
  services/        # Business_Services: no FastAPI or MCP imports
    context.py     # TenantContext, Role, permission matrix
    errors.py      # ServiceError(code, message, details)
    policy.py      # evaluate_range(), policy resolution
    schedule.py    # pure: expected instances and control statuses
    temperatures.py, cleanings.py, incidents.py, configuration.py
    corrections.py, exports.py
    audit.py       # write_event(), hash chain, verify_chain()
    idempotency.py # run_idempotent()
    uow.py         # unit of work: tenant context + transaction
  remote_mcp/      # MCP transport, tool registry, auth middleware, metrics
  oauth/           # authorization server, login and consent, token service
  migrations/      # Alembic env and versions
```

`main.py` keeps its endpoints. Where a legacy endpoint computes compliance, it calls `services.policy.evaluate_range`.

## Components and interfaces

### Unit of work and tenant context

Every database access goes through one helper. It opens a transaction and sets the tenant context with `set_config(..., is_local => true)`, so the value disappears at commit or rollback. This happens before any query (Req 2.5).

```python
@dataclass(frozen=True)
class TenantContext:
    user_id: int
    organization_id: int
    memberships: tuple[Membership, ...]   # establishment_id | None, role, can_export
    scopes: frozenset[str]
    grant_id: str | None                  # None for legacy REST sessions
    request_id: str

@contextmanager
def unit_of_work(ctx: TenantContext, *, read_only=False, isolation="READ COMMITTED"):
    with engine.connect() as conn:
        tx = conn.begin()
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"),
                     {"t": str(ctx.organization_id)})
        conn.execute(text("SELECT set_config('app.establishment_ids', :e, true)"),
                     {"e": ",".join(map(str, sorted(ctx.establishment_ids())))})
        yield UnitOfWork(conn, tx)   # caller commits through uow.commit(), see Idempotency
```

If no context is set, `current_setting('app.tenant_id', true)` is null and every policy evaluates to false. A forgotten call returns no rows instead of every row.

The REST API gets the same helper through a FastAPI dependency (`get_db`) built from the user in the existing JWT. Lookups that happen before a tenant is known (find the user by username at login) use `SECURITY DEFINER` functions that return only the needed columns.

### Authorization: scope and role

A call needs both layers (Req 6.10): the token Scope and the user's Role for the target establishment.

| Tool | Scope | Operator | Manager | Client_Admin |
|------|-------|:--:|:--:|:--:|
| get_user_context | `haccp.profile.read` | yes | yes | yes |
| list_establishments | `haccp.profile.read` | yes | yes | yes |
| create_establishment | `haccp.config.write` | no | no | yes |
| get_establishment_config | `haccp.config.read` | yes | yes | yes |
| configure_establishment | `haccp.config.write` | no | yes, except the `operators` section | yes |
| list_equipment | `haccp.config.read` | yes | yes | yes |
| register_equipment | `haccp.config.write` | no | yes | yes |
| update_equipment | `haccp.config.write` | no | yes | yes |
| list_cleaning_zones | `haccp.config.read` | yes | yes | yes |
| configure_cleaning_zone | `haccp.config.write` | no | yes | yes |
| record_temperatures | `haccp.records.write` | yes | yes | yes |
| record_cleaning | `haccp.records.write` | yes | yes | yes |
| list_temperature_records | `haccp.records.read` | yes | yes | yes |
| list_cleaning_records | `haccp.records.read` | yes | yes | yes |
| list_incidents | `haccp.incidents.read` | yes | yes | yes |
| record_corrective_action | `haccp.incidents.write` | yes | yes | yes |
| close_incident | `haccp.incidents.write` | no | yes | yes |
| get_daily_status | `haccp.records.read` | yes | yes | yes |
| get_missing_controls | `haccp.records.read` | yes | yes | yes |
| correct_record | `haccp.records.correct` | no | yes | yes |
| export_register | `haccp.export` | only with `can_export` | yes | yes |
| get_audit_history | `haccp.audit.read` | no | yes | yes |

Decisions that fill gaps in the requirements:

- `create_establishment` is Client_Admin only, because it creates a site and an administrative membership.
- `get_audit_history` is Manager and Client_Admin. Req 19.2 names no role.
- `configure_establishment` takes sections. The `operators` section (membership changes) needs Client_Admin and attaches existing users of the same tenant by username or email. It never creates accounts or passwords through chat. All other sections need Manager.

### Scope names and tool mapping (resolves the Open Item)

Ten scopes, no wildcard, and each tool needs exactly one.

| Scope | Tools |
|-------|-------|
| `haccp.profile.read` | get_user_context, list_establishments (2) |
| `haccp.config.read` | get_establishment_config, list_equipment, list_cleaning_zones (3) |
| `haccp.config.write` | create_establishment, configure_establishment, register_equipment, update_equipment, configure_cleaning_zone (5) |
| `haccp.records.read` | list_temperature_records, list_cleaning_records, get_daily_status, get_missing_controls (4) |
| `haccp.records.write` | record_temperatures, record_cleaning (2) |
| `haccp.incidents.read` | list_incidents (1) |
| `haccp.incidents.write` | record_corrective_action, close_incident (2) |
| `haccp.records.correct` | correct_record (1) |
| `haccp.export` | export_register (1) |
| `haccp.audit.read` | get_audit_history (1) |

The counts add up to 22. A single registry holds the mapping, and a unit test checks that each of the 22 names appears once.

```python
TOOL_REGISTRY: dict[str, ToolSpec] = {
    "record_temperatures": ToolSpec(
        scope="haccp.records.write", mutates=True, idempotent_hint=True,
        roles={Role.OPERATOR, Role.MANAGER, Role.CLIENT_ADMIN},
        input_schema=RECORD_TEMPERATURES_SCHEMA, output_schema=RECORD_TEMPERATURES_OUT,
        handler=services.temperatures.record_temperatures),
    # ... 21 more
}
```

`tools/list` returns the tools whose scope is in the token (Req 6.4). It does not filter by Role, because the Role depends on the establishment named in the call. Role checks run at call time and return ACCESS_DENIED.

The consent page lists the ten scopes in French with one line each. ChatGPT requests all ten by default, and the user may untick write scopes.

### MCP server

Transport: Streamable HTTP, `POST /mcp`, stateless, JSON responses. An ASGI middleware runs before any tool code:

1. Read `Authorization: Bearer`. Missing or invalid gives HTTP 401 with `WWW-Authenticate: Bearer resource_metadata="<PUBLIC_BASE_URL>/.well-known/oauth-protected-resource"` (Req 5.3) and `AUTH_REQUIRED` in the body.
2. Validate signature (JWKS and `kid`), `iss`, `aud` (the `/mcp` resource URL), and `exp`. Then call `auth_grant_status(grant_id)` to check that the grant is not revoked and the user is active (Req 4.13 to 4.15). This is a primary-key lookup, so revocation applies on the next request, inside the 5-second limit (Req 4.12).
3. Load memberships and build the `TenantContext`.
4. Apply the per-user rate limit.

Tool pipeline `dispatch(tool, arguments, ctx)`:

1. Find the tool and check the scope. A missing scope returns ACCESS_DENIED that names it (Req 6.3).
2. Validate `arguments` with the tool's JSON Schema (`additionalProperties: false`). No schema accepts a tenant or operator field, so such a field fails validation (Req 2.1, 11.4).
3. Resolve the establishment: the argument, else the only permitted one, else an ACCESS_DENIED error with `reason = ESTABLISHMENT_REQUIRED` listing the permitted establishments (Req 1.13).
4. Check the Role.
5. Run the handler in `unit_of_work`. Write tools go through `run_idempotent`.
6. Return `structuredContent` plus a one-line French text summary (Req 7.5).
7. Write usage to `usage_logs` through the existing `log_usage` (Req 19.8) and update metrics.

**Schema errors and the closed error-code set.** Req 7.4 asks for a tool error that names the invalid fields. Req 22.2 says every failure uses one of ten codes, and none fits "schema violation". The design returns schema violations as a JSON-RPC `-32602` error with `data.fields = [{path, problem}]`, which sits outside the tool-error code set. To keep business failures inside the closed set, `temperature` accepts a number or a string and `unit` accepts any string in the schema, and the service rejects bad values with INVALID_TEMPERATURE. An amendment to Req 7.4 or 22.2 is recommended.

**Tool annotations.**

| Group | `readOnlyHint` | `destructiveHint` | `idempotentHint` | `openWorldHint` |
|-------|----------------|-------------------|------------------|-----------------|
| 12 read tools (Req 8.2) | true | false | true | false |
| 8 keyed writes (all other write tools) | false | false | true (same key, no extra effect) | false |
| correct_record, close_incident | false | false | false (Req 8.9) | false |

No tool deletes or edits in place (Req 8.11, 18.5). A call to an unknown name such as `delete_record` returns a protocol error and changes nothing.

### Error model

```python
class ServiceError(Exception):
    code: ErrorCode      # closed enum of the 10 codes
    message: str         # plain French sentence, no SQL, no internal ids
    details: dict        # whitelisted keys only
```

Tool errors are `isError: true` with `structuredContent = {"error": {"code", "message", "details"}}`. A catch-all maps connection failures to DATABASE_UNAVAILABLE and logs any other exception server-side. A message never carries a stack trace, SQL, or an internal identifier (Req 8.10).

Situations the requirements leave without a dedicated code reuse the closed set and add a machine-readable `details.reason`:

| Situation | Code | `details.reason` |
|-----------|------|------------------|
| Record, incident, or zone id absent or in another tenant | ACCESS_DENIED | `RESOURCE_NOT_ACCESSIBLE` (same message in both cases, Req 2.8) |
| Cleaning zone not configured | MISSING_CONFIGURATION | `ZONE_NOT_CONFIGURED` |
| Incident closure without action, disposition, or verification | CONFIRMATION_REQUIRED | `CLOSURE_PREREQUISITES_MISSING`, with `missing` list |
| `correct_record` on an already superseded record | CONFIRMATION_REQUIRED | `NOT_EFFECTIVE_RECORD`, with the effective record id |
| `correct_record` without a reason | CONFIRMATION_REQUIRED | `REASON_REQUIRED` |
| Several establishments and none given | ACCESS_DENIED | `ESTABLISHMENT_REQUIRED`, with permitted establishments |

Dedicated codes for these cases are a recommended requirement change. The `reason` field makes that change non-breaking.

## Data models

### Logical-to-physical mapping

| Logical table (Req 1.3) | Physical table | Strategy |
|---|---|---|
| establishments | `establishments` | New |
| users | `users` | Existing. Only a unique `(organization_id, id)` is added. |
| memberships | `memberships` | New, backfilled from `users` |
| equipment | `equipment` | New |
| equipment_aliases | `equipment_aliases` | New |
| temperature_policies | `temperature_policies` | New, versioned |
| temperature_records | `temperature_logs` | Existing, extended |
| cleaning_zones | `cleaning_zones` | New |
| cleaning_policies | `cleaning_policies` | New, versioned |
| cleaning_records | `cleaning_records` | Existing, extended |
| control_schedules | `control_schedules` | New, versioned |
| incidents | `incidents` | Existing, extended |
| corrective_actions | `corrective_actions` | New |
| record_corrections | `record_corrections` | New |
| audit_events | `audit_events` | New |
| idempotency_keys | `idempotency_keys` | New |
| support tables | `oauth_clients`, `oauth_codes`, `oauth_grants`, `oauth_refresh_tokens`, `rate_limits`, `auth_attempts`, `export_files` | New |

### New columns on existing tables

All are nullable and carry no default that would rewrite the table.

- `temperature_logs`: `establishment_id`, `equipment_ref_id`, `policy_id`, `policy_version`, `measured_date` (DATE), `measured_time` (TIME), `measured_at` (TIMESTAMPTZ), `recorded_at` (TIMESTAMPTZ), `source` (`mcp`, `rest`, `legacy`), `compliant`, `threshold_min`, `threshold_max`, `deviation` (DECIMAL(5,2)), `supersedes_id`, `is_governed`, `idempotency_key_id`.
- `cleaning_records`: `establishment_id`, `zone_id`, `policy_id`, `policy_version`, `measured_date`, `measured_time`, `measured_at`, `recorded_at`, `result` (`compliant`, `non_compliant`), `observations`, `source`, `supersedes_id`, `is_governed`, `idempotency_key_id`.
- `incidents`: `establishment_id`, `source_record_type` (`temperature`, `cleaning`), `source_record_id`, `deviation`, `closed_by`, `closed_at`, `closure_treatment`, `has_corrective_action`, `is_governed`.
- `user_temperature_ranges`: `refrigerated_unconfirmed`, `frozen_unconfirmed`, `ambient_unconfirmed` (BOOLEAN), `confirmed_by`, `confirmed_at`. In the model the six limit columns lose their defaults.

Stored temperatures keep the `DECIMAL(5,2)` column: at most two decimals and an absolute value of 999.99 or less. Any other value raises INVALID_TEMPERATURE and is never rounded, because rounding would change a stated value (Req 12.4).

`created_at` stays the legacy server time. `recorded_at` is set from the database clock in the same insert (Req 21.2). `measured_at` is computed only when `measured_time` is present (local date and time in the establishment timezone, converted to UTC). It is never filled from `recorded_at` (Req 21.3, T21).

### New tables (key columns)

Every new table has `organization_id INT NOT NULL REFERENCES organizations(id)`. Establishment-scoped tables also have `establishment_id INT NOT NULL`.

```
establishments(id, organization_id, name, timezone DEFAULT 'Europe/Paris', created_at, updated_at,
               UNIQUE (organization_id, id))
memberships(id, organization_id, user_id, establishment_id NULL, role, can_export, active, created_by, created_at)
equipment(id, organization_id, establishment_id, name, name_norm, type, active, created_at,
          UNIQUE (establishment_id, name_norm), UNIQUE (organization_id, id))
equipment_aliases(id, organization_id, establishment_id, equipment_id, alias, alias_norm,
                  UNIQUE (establishment_id, alias_norm))
temperature_policies(id, organization_id, establishment_id, equipment_id, version, min_c, max_c,
                     unit DEFAULT 'C', status IN ('confirmed','unconfirmed_default'),
                     source IN ('user','legacy_confirmed'), entered_by, entered_at,
                     confirmed_by, confirmed_at, UNIQUE (equipment_id, version),
                     CHECK (min_c IS NOT NULL OR max_c IS NOT NULL), CHECK (min_c <= max_c))
cleaning_zones(id, organization_id, establishment_id, name, description, active,
               UNIQUE (establishment_id, name))
cleaning_policies(id, organization_id, establishment_id, zone_id, version, frequency_type,
                  frequency_params JSONB, protocol, entered_by, entered_at, UNIQUE (zone_id, version))
control_schedules(id, organization_id, establishment_id, version, working_days SMALLINT[],
                  opening_hours JSONB, exceptions JSONB, temperature_slots JSONB,
                  tolerance_minutes, entered_by, entered_at, UNIQUE (establishment_id, version))
corrective_actions(id, organization_id, establishment_id, incident_id, description, product_disposition,
                   verification_record_type, verification_record_id, performed_at, declared_by, declared_at)
record_corrections(id, organization_id, establishment_id, record_type, original_id, correction_id,
                   reason, corrected_by, corrected_at)
audit_events(id, organization_id NULL, establishment_id NULL, seq, actor_user_id NULL, client_id,
             action, resource_type, resource_id, request_id, result, details JSONB, occurred_at,
             prev_hash, hash)
idempotency_keys(id, organization_id, operation, key, fingerprint, response JSONB, created_at,
                 UNIQUE (organization_id, operation, key))
export_files(token_hash, organization_id, user_id, content, media_type, expires_at, downloaded_at)
```

Rules:

- Policy rows are inserted, never updated. The active version is the highest `version`. Compliance reads only versions with `status = 'confirmed'`.
- Composite foreign keys `(organization_id, X_id)` reference parents that have `UNIQUE (organization_id, id)`, so a child cannot point at another tenant's parent (Req 1.7). On columns added to legacy tables the foreign keys use `MATCH SIMPLE`, so rows with a null `establishment_id` remain valid.
- Indexes: `(organization_id, establishment_id, measured_date)` on both record tables, `(equipment_ref_id, measured_date)`, `(establishment_id, status)` on incidents, `(organization_id, establishment_id, occurred_at)` on audit events, plus the unique indexes above (Req 1.8).
- `name_norm` and `alias_norm` are lower case, accent-stripped (Unicode NFKD), with whitespace collapsed. The service computes them and the unique indexes enforce them.

### Additive migrations

| Revision | Content |
|----------|---------|
| `0001_baseline` | Creates legacy tables with `IF NOT EXISTS` and stamps existing databases. |
| `0002_tenancy_core` | `establishments`, `memberships`, `equipment`, `equipment_aliases`, unique `(organization_id, id)` on parents, membership backfill. |
| `0003_records_extension` | Nullable columns on `temperature_logs`, `cleaning_records`, `incidents`. Policy, zone, schedule, corrective action, and correction tables. Indexes. |
| `0004_threshold_confirmation` | Columns on `user_temperature_ranges`. Marks former defaults as unconfirmed. |
| `0005_audit_idempotency_oauth` | `audit_events`, `idempotency_keys`, OAuth tables, `rate_limits`, `auth_attempts`, `export_files`. |
| `0006_roles_grants_rls` | Grants, RLS policies, triggers, security-definer functions. Last, because it changes what the application role can see. Released together with the code that sets the tenant context in REST. |

Each upgrade uses `CREATE TABLE IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, and `DO $$ ... IF NOT EXISTS` guards for constraints and policies, so a second run changes nothing (Req 1.11). A lint test parses each revision and rejects `DROP`, `RENAME`, `ALTER COLUMN ... TYPE`, and `SET NOT NULL` on existing objects (Req 1.9). One narrow exception: if a live database carries a SQL-level default on the six threshold columns (the models use Python-side defaults, so none is expected), the migration runs `ALTER COLUMN ... SET DEFAULT NULL`. That changes a default and drops nothing, and the lint allows only that form.

Data preservation (Req 1.10) is tested by loading a seeded dump, applying the migrations, and comparing the row set of every legacy table before and after. The membership backfill and the legacy-range marking only insert or set new columns.

## Row-level security design

### Roles

```sql
CREATE ROLE haccp_owner LOGIN NOSUPERUSER;                         -- owns tables, runs Alembic
CREATE ROLE haccp_app   LOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT;   -- REST and MCP
CREATE ROLE haccp_auth  LOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT;   -- OAuth server
```

`haccp_app` owns nothing, so it cannot disable RLS, alter policies, or disable triggers. Tables use `ENABLE` and `FORCE ROW LEVEL SECURITY`. `api` and `mcp-server` connect as `haccp_app`, `auth` as `haccp_auth`, and only the `migrate` service uses `haccp_owner`. At startup `api` and `mcp-server` run `SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user` and a table-ownership check, and refuse to start if the role is a superuser, has BYPASSRLS, or owns a business table (Req 2.4).

### Policies

```sql
-- tenant-only table
CREATE POLICY tenant_isolation ON temperature_logs
  USING      (organization_id = NULLIF(current_setting('app.tenant_id', true), '')::int)
  WITH CHECK (organization_id = NULLIF(current_setting('app.tenant_id', true), '')::int);

-- establishment-scoped table
CREATE POLICY tenant_establishment_isolation ON equipment
  USING (organization_id = NULLIF(current_setting('app.tenant_id', true), '')::int
     AND establishment_id = ANY (string_to_array(current_setting('app.establishment_ids', true), ',')::int[]))
  WITH CHECK (<same expression>);
```

- A missing setting gives null, so no rows are visible or writable (fail closed).
- A user with a tenant-wide membership gets all establishment ids of the tenant in `app.establishment_ids` when the context is built. A restricted user gets only theirs (Req 2.9).
- On extended legacy tables the policy adds `OR establishment_id IS NULL`, so legacy REST keeps seeing legacy rows. The MCP services never select those rows.
- RLS covers every table that has an `organization_id` column. `organizations` and `users` use a policy limited to the caller's tenant. `configuration` has no tenant column and stays outside RLS.
- `test_rls_coverage` lists all tables in the schema and asserts RLS is enabled and forced on each, except an explicit allow-list (`configuration`, `alembic_version`, `hazard_categories`, and any other table without a tenant column).

### Security-definer functions

Owned by `haccp_owner`, with `SET search_path = public, pg_temp` and `EXECUTE` granted to one role each:

- `auth_find_user(username)`: columns needed to verify a login.
- `auth_grant_status(grant_id)`: `(active, user_id, organization_id)`.
- `metrics_open_incidents()`: a bare count for the `haccp_open_incidents` gauge, so the application role gets no cross-tenant read.

### Append-only enforcement (Req 18.6)

- New record tables (`corrective_actions`, `record_corrections`, `audit_events`, `idempotency_keys`, policy tables): `GRANT SELECT, INSERT` only, no `UPDATE`, no `DELETE`.
- Extended legacy tables must still allow legacy `PUT` and `DELETE` on legacy rows, so those verbs stay granted. A `BEFORE UPDATE OR DELETE` trigger `forbid_governed_mutation()` raises when `OLD.is_governed IS TRUE`. On `incidents` it allows an update that changes only `status`, `closed_by`, `closed_at`, `closure_treatment`, `has_corrective_action`, and `resolved_at` (compared through `to_jsonb(OLD)` and `to_jsonb(NEW)`).
- A correction needs no update of the old row. The new row points to it through `supersedes_id`, and the "effective" views derive the chain.
- Legacy `PUT` and `DELETE` endpoints catch the trigger error for governed rows and return HTTP 409. Legacy rows behave as before.
- Triggers are `ENABLE ALWAYS`.

## OAuth 2.0 authorization server

### Endpoints

Served by `auth` and routed by nginx.

| Endpoint | Purpose |
|----------|---------|
| `GET /.well-known/oauth-authorization-server` | Metadata: issuer, endpoints, scopes, `grant_types_supported` (`authorization_code`, `refresh_token`), `code_challenge_methods_supported: ["S256"]`, `token_endpoint_auth_methods_supported: ["none"]` |
| `GET /oauth/authorize` | Validates the request, sends the user to login, then consent |
| `POST /oauth/consent` | Records approval, issues the code, redirects |
| `POST /oauth/token` | Code exchange and refresh |
| `POST /oauth/revoke` | Token revocation (RFC 7009) |
| `POST /oauth/register` | Dynamic registration (RFC 7591), disabled by default |
| `GET /oauth/jwks.json` | Public signing keys |
| `GET, POST /login` | Existing password check, or SSO redirect |
| `GET /account/grants`, `POST /account/grants/{id}/revoke` | A user lists and revokes their own grants. A Client_Admin may revoke any grant of the tenant. |

`mcp-server` serves `/.well-known/oauth-protected-resource` with `resource`, `authorization_servers`, and `scopes_supported`. Every metadata URL is built from `PUBLIC_BASE_URL` (Req 5.5).

### Flow

1. The client calls `/oauth/authorize` with `client_id`, `redirect_uri`, `response_type=code`, `scope`, `state`, `code_challenge`, `code_challenge_method=S256`, and `resource`. A missing challenge or a method other than S256 returns `invalid_request` (Req 4.2). An unknown `client_id` or a `redirect_uri` that does not match a registered one exactly shows an error page and does not redirect (Req 4.11).
2. The user logs in with the existing password check or SSO (Req 4.3). The pending request is kept server-side under an opaque id in a signed `HttpOnly`, `SameSite=Lax` cookie. Consent forms carry a CSRF token.
3. The consent page shows the client name and scopes. Approval creates an `oauth_grants` row (user, client, scopes, tenant) and a code of 256 random bits, stored as SHA-256, with `expires_at = now + 60 s` (Req 4.4, 4.5, 4.10).
4. `/oauth/token` with `authorization_code` runs one transaction. It marks the code used with `UPDATE ... WHERE used_at IS NULL RETURNING`, then checks expiry, `client_id`, `redirect_uri`, and `BASE64URL(SHA256(code_verifier)) == code_challenge` with a constant-time compare (Req 4.6). A second use of a code returns `invalid_grant` and revokes the grant with all tokens issued from it (Req 4.7).
5. The response carries an access token (JWT, 15 minutes by default, 60 at most) and an opaque refresh token (256 random bits, stored as SHA-256, 30 days) (Req 4.8, 4.10).
6. Refresh: the presented token is found by hash, marked used, and replaced by a new token of the same family. Presenting a used refresh token revokes the grant (reuse detection) (Req 4.9).

Access token claims: `iss`, `aud` (`<PUBLIC_BASE_URL>/mcp`), `sub` (user id), `org` (tenant id), `scope`, `sid` (grant id), `jti`, `iat`, `exp`; header `kid`. The algorithm is ES256. `OAUTH_SIGNING_KEYS` holds PEM keys: the first signs, all verify. Rotation adds the new key, promotes it, and retires the old one after the maximum token lifetime. Refresh tokens are opaque and stored by hash, so rotation does not invalidate them (Req 23.9).

Registration (Req 5.4): pre-registered clients live in `oauth_clients`, seeded from `OAUTH_PREREGISTERED_CLIENTS`. Dynamic registration is implemented behind `OAUTH_DCR_ENABLED` and limited to public clients with HTTPS redirect URIs, rate-limited. The feasibility gate result sets the default. Until the gate runs, the default is pre-registered. The ChatGPT redirect URI is taken from OpenAI's connector documentation at deployment time and recorded in the gate file. It is not hardcoded in source.

Audit: each authorization, token exchange, refresh, revocation, and failed login writes an `audit_events` row whose `details` hold only client id, scopes, and reason (Req 19.3, 19.4).

SSO: the login page reuses the existing SSO callback described in `docs/SSO_README.md`, and the OAuth server needs only the authenticated user id from it. The exact hook is confirmed when that code is touched during implementation.

### Rate limiting and login throttling

- Tool calls: `rate_limits(user_id, window_start, count)` with `INSERT ... ON CONFLICT DO UPDATE SET count = count + 1` for the current minute. Above `MCP_RATE_LIMIT_PER_MINUTE` the server returns HTTP 429 with `Retry-After` (Req 23.5). Counting in PostgreSQL keeps the limit correct across replicas.
- Failed logins: `auth_attempts(subject_type, subject, window_start, count)` per account and per source address, with limits from `LOGIN_MAX_FAILURES_PER_ACCOUNT` and `LOGIN_MAX_FAILURES_PER_IP` (Req 23.6).
- nginx `limit_req` is the first defense against floods.

## Business services

### Write pattern, idempotency, and PERSISTENCE_UNKNOWN reconciliation (T24)

Every write goes through `run_idempotent`. All 10 write tools require an `idempotency_key` (ChatGPT supplies a UUID).

```python
def run_idempotent(ctx, operation, key, args, work):
    fp = fingerprint(operation, args)       # sha256 of canonical JSON, key excluded
    with unit_of_work(ctx) as uow:
        uow.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                    {"k": f"{ctx.organization_id}:{operation}:{key}"})
        row = uow.find_key(ctx.organization_id, operation, key)
        if row:
            if row.fingerprint != fp:
                raise ServiceError(IDEMPOTENCY_CONFLICT)
            metrics.idempotency_hits.inc()
            return {**row.response, "idempotent_replay": True}      # nothing written
        result = work(uow)                  # business rows, incidents, audit event
        uow.insert_key(ctx.organization_id, operation, key, fp, result)
        uow.commit()                        # classified below
        return result
```

The fingerprint covers the operation, the resolved establishment, and the canonical arguments (sorted keys, `Decimal` strings). The unique index binds each key to tenant and operation (Req 20.3). Business rows, audit event, and key row commit together, so a committed request always has a key row and a rolled-back request never does.

`uow.commit()` separates three outcomes:

| Outcome | Condition | Result |
|---------|-----------|--------|
| Not committed | Any error before `COMMIT` is sent: connect failure, statement error, serialization failure | Rollback. Connect failures return DATABASE_UNAVAILABLE. `persisted` is never true (Req 20.4). |
| Committed | `COMMIT` returned normally | The result carries `persisted: true`, set only after commit returns (Req 11.7). |
| Unknown | The connection fails or times out while `COMMIT` is in flight | PERSISTENCE_UNKNOWN. `persisted` is never true (Req 20.5). |

Reconciliation happens on retry with the same key:

1. The retry takes the advisory lock in a new transaction.
2. If a key row exists with the same fingerprint, the first attempt committed. The stored response returns with `idempotent_replay: true` and nothing is written (Req 20.6).
3. If no key row exists, the first attempt did not commit, and the work runs as a first attempt.
4. A different fingerprint returns IDEMPOTENCY_CONFLICT with no change (Req 20.2).

The stored response is the full first result, so a replay equals the original apart from the replay flag. Concurrent duplicates serialize on the advisory lock, and the unique index is the backstop: a unique violation at the final insert rolls back and re-reads the stored result.

Retention: a daily owner-role job deletes key rows older than `IDEMPOTENCY_RETENTION_DAYS` (default 30). A retry after that window is outside the guarantee, and the documentation says so.

Audit events for refused writes (denied, invalid) are written in a second short transaction, so the refusal is recorded although the business transaction rolled back.

Test hooks live in `uow.py`. With `HACCP_TEST_FAULTS=1`, a `FaultInjector` can raise a connection error before `COMMIT` (T10) or drop the response after a real commit (T24). The flag is rejected at startup when `ENVIRONMENT=production`.

### Temperature recording

`record_temperatures(establishment_id, idempotency_key, records[])`:

1. Check the Role.
2. Resolve each entry's equipment from `equipment_id`, or from `equipment_name` (an optional addition to Req 11.1; exactly one of the two per entry). Name resolution tries a normalized exact match on name or alias first. If none matches, it tries a word-subset match, so "frigo" matches "frigo légumes" and "frigo viande". More than one candidate returns AMBIGUOUS_EQUIPMENT with the candidates and writes nothing (T07, Req 12.2). No candidate returns EQUIPMENT_NOT_FOUND (Req 11.11).
3. Parse `measured_date`: an ISO date, `"today"`, or `"yesterday"`, evaluated in the establishment timezone (Europe/Paris when none is set) (Req 21.4, 21.5).
4. Validate each temperature. It must parse to a `Decimal` from a number or numeric string, be finite, have at most two decimals, have an absolute value of 999.99 or less, and the unit must be `"C"`. Otherwise INVALID_TEMPERATURE (Req 11.9).
5. An entry with no temperature is skipped, listed in `skipped` with reason `TEMPERATURE_MISSING`, and gets no record (Req 11.10, T08). If every entry is skipped, nothing is written and the result is `status: "not_recorded"`, `persisted: false`, with no idempotency row.
6. Find the active confirmed policy for each equipment. If none exists, or only an unconfirmed one, raise MISSING_CONFIGURATION naming the equipment (Req 9.2, 9.8).
7. Evaluate, insert rows (`is_governed = true`, `source = 'mcp'`, operator from `ctx.user_id`, `recorded_at = now()`), open an incident per non-compliant row, and write one audit event for the call.
8. Any hard error in steps 1 to 6 aborts the whole call before anything is written. All rows of a call commit in one transaction (Req 11.13).

Result:

```json
{
  "status": "committed", "persisted": true,
  "establishment_id": 12, "operator_id": 41,
  "records": [{
    "record_id": 9001, "equipment": {"id": 5, "name": "Congélateur 1"},
    "temperature": -4.0, "threshold_min": -25.0, "threshold_max": -18.0, "policy_version": 3,
    "compliant": false, "deviation": 14.0, "violated_limit": "max",
    "incident_id": 77, "corrective_action_required": true
  }],
  "skipped": [],
  "warnings": [{"code": "MEASUREMENT_TIME_NOT_PROVIDED", "equipment_id": 5}]
}
```

The numbers in this example are illustrative output, not rules. An out-of-threshold value is a normal result, never an error (Req 11.8, 22.3). A stated unusual but valid value is stored as stated (Req 12.4). The operator comes only from authentication: no schema field accepts one (Req 11.4).

### Compliance evaluation and the deviation decision (resolves the Open Item)

```python
def evaluate_range(value: Decimal, lo: Decimal | None, hi: Decimal | None) -> Evaluation:
    if lo is None and hi is None:
        raise ServiceError(MISSING_CONFIGURATION)
    if lo is not None and value < lo:
        return Evaluation(False, lo - value, "min")
    if hi is not None and value > hi:
        return Evaluation(False, value - hi, "max")
    return Evaluation(True, Decimal("0"), None)
```

Decisions:

- Limits are inclusive. A value equal to a limit is compliant (T02 and T05 depend on this).
- `deviation` is **0** when the value is in range, not null. Out of range it is the positive distance in °C, with two decimals, to the nearest violated limit. The sign is not encoded in `deviation`. `violated_limit` (`min`, `max`, or `null`) gives the direction.
- A policy may have only one limit. The missing limit is unbounded and returned as `null`.
- Every result carries `threshold_min`, `threshold_max`, and `policy_version` (Req 9.3).
- REST uses the same function. Legacy `is_within_limits` comes from the caller's confirmed range for the category, and is `NULL` when the range is unset or unconfirmed.

### Cleaning recording

`record_cleaning(establishment_id, idempotency_key, zone_id | zone_name, measured_date, measured_time?, result, observations?)`. The zone must exist in the establishment, otherwise MISSING_CONFIGURATION with reason `ZONE_NOT_CONFIGURED`, and no row is written (Req 13.4). `result` is `compliant` or `non_compliant`. A `non_compliant` result opens an incident with `source_record_type = 'cleaning'` in the same transaction (Req 13.5). A zone without a policy can still receive records, and its schedule status is UNKNOWN.

`cleaning_policies.frequency_type` values (Req 13.3):

| Type | Params | Instance windows |
|------|--------|------------------|
| `daily` | none | One window per open day, from opening to closing |
| `working_days` | none | Like `daily`, but only days in `working_days`, and an exception that opens a normally closed day does not create an instance |
| `every_n_hours` | `n` | Consecutive windows of `n` hours from opening, within opening hours |
| `every_n_days` | `n`, `anchor_date` | A day window on days where `(date - anchor) mod n = 0`. If the site is closed that day the instance is NOT_REQUIRED and is not shifted. |
| `weekly` | `weekday` | One day window per matching weekday |
| `monthly` | `day_of_month` | One day window on that day, clamped to the last day of short months |
| `custom_calendar` | `dates[]` | One day window per listed date |

### Incidents and corrective actions

- Incident creation runs in the record transaction (Req 14.2). `list_incidents` filters by establishment, status, and period (Req 14.4).
- A later compliant record does not touch an open incident (Req 14.6). Only `close_incident` closes.
- `record_corrective_action(incident_id, description, product_disposition, performed_at, verification_record_id?)` inserts a `corrective_actions` row and sets `incidents.has_corrective_action = true` (Req 15.1, 15.2, T19). `product_disposition` is free text with suggested values (`TRANSFERRED`, `DISCARDED`, `KEPT_AFTER_CHECK`). It is not checked against a list, so the server imposes no sanitary rule.
- `close_incident` (Manager, Client_Admin) needs at least one corrective action with a non-empty `product_disposition`, and a `verification_record_id` that points at a governed temperature or cleaning record of the same establishment recorded at or after the incident. If any element is missing, the incident stays open and the call returns CONFIRMATION_REQUIRED with `details.missing`. On success it stores `closed_by`, `closed_at`, and `closure_treatment` (Req 15.3 to 15.6). Nothing closes an incident automatically.

### Corrections (append-only)

`correct_record(record_type, record_id, reason, corrected_values, idempotency_key)`, Manager and Client_Admin:

1. A reason is mandatory (Req 18.3).
2. The target must be governed and currently effective, meaning no row has `supersedes_id = record_id`. Otherwise CONFIRMATION_REQUIRED with `NOT_EFFECTIVE_RECORD`.
3. The service inserts a new governed row copying the original and applying `corrected_values`, with `supersedes_id` set. It re-evaluates compliance against the policy active at correction time and stores that version. It adds a `record_corrections` row and an audit event (Req 18.2).
4. If the corrected row is non-compliant it opens a new incident. An incident linked to the original stays open until closed by the normal process.
5. The original row is untouched (T12).

Views `temperature_records_effective` and `cleaning_records_effective` return the rows that no later row supersedes. Registers show the effective value and the full history (Req 18.4).

### Configuration services

- `configure_establishment(establishment_id, idempotency_key, thresholds?, schedule?, cleaning_policies?, operators?, confirm_legacy_ranges?, confirmed?)` applies each present section in one transaction and returns the stored configuration (Req 10.2).
- A threshold entry creates a new `temperature_policies` version with `status = 'confirmed'`, the user, and the entry time. The earlier version is untouched (Req 9.4, 9.12, T13). Tool descriptions contain no numeric limits.
- `register_equipment` stores the equipment and its aliases. A name or alias whose normalized form already belongs to another equipment of the establishment is rejected with AMBIGUOUS_EQUIPMENT and the existing equipment as candidate (Req 10.5).
- `update_equipment` renames, deactivates, or adds aliases. Operators get ACCESS_DENIED for threshold changes (Req 10.6).
- `configure_cleaning_zone` creates a zone and, optionally, a new `cleaning_policies` version.
- `get_establishment_config` returns the establishment and timezone, equipment with aliases and active policy versions, zones with active policies, the active schedule, memberships (Manager and above), and `legacy_ranges_pending_confirmation` for the caller (Req 10.3).

## No silent thresholds

- The model columns lose `default=0.0/4.0/...`. The `UserTemperatureRangeCreate` defaults become `None`. The "create default ranges" branch in `main.py` creates a row with null limits (Req 9.5, 9.6).
- Migration `0004` marks a category unconfirmed when both its limits equal the former defaults, for example `refrigerated_min = 0.0 AND refrigerated_max = 4.0`. Values are not changed (Req 9.7). Marking is per category, a refinement of "per row" in the requirement, because one row can hold one default category and two edited ones.
- REST range responses add `refrigerated_unconfirmed`, `frozen_unconfirmed`, and `ambient_unconfirmed`. Existing fields stay (Req 9.10). New rows can return null limits, which is a change of value and not of field name or type, and Req 9.6 requires it.
- Legacy `is_within_limits` is computed with `evaluate_range` only when the category is confirmed with both limits. Otherwise it is `NULL`. This removes the silent default from legacy REST and keeps the field.
- The MCP path reads only `temperature_policies` with `status = 'confirmed'`, and never reads `user_temperature_ranges` to evaluate a record (Req 9.1, 9.8).
- Confirmation (Req 9.9): a Manager or Client_Admin calls `configure_establishment(confirm_legacy_ranges=["refrigerated"], confirmed=true)` or the new REST endpoint `POST /temperature-ranges/confirm`. The service clears the flag on the caller's own row and stores `confirmed_by` and `confirmed_at`. For the matching equipment type it creates `temperature_policies` versions with `source = 'legacy_confirmed'`, only for equipment in the establishment that has no active policy. Without `confirmed=true` the call returns CONFIRMATION_REQUIRED with the values to confirm. A confirmation covers the caller's row only.
- `docs/chatgpt-instructions.md` uses placeholders such as `<seuil>` and contains no numeric limit presented as a rule. A test greps it, the tool descriptions, and `remote_mcp/` for limit patterns (Req 9.11). The only numbers allowed in examples are dictation examples for sign handling (Req 12.5), marked as dictation examples.

## Missing-control computation

`services/schedule.py` is pure. It takes a configuration snapshot, the effective records, and `now` (a timezone-aware datetime), and returns control instances. It makes no database call, so it can be property-tested directly.

Inputs: the active `control_schedules` row (working days, opening hours, exceptions, temperature slots, tolerance), equipment with active confirmed policies, cleaning zones with active cleaning policies, and the effective records of the period.

For a date `D` in the establishment timezone:

1. If `D` is closed (not in `working_days`, or an exception closes it), every control of `D` is `NOT_REQUIRED` (T15).
2. Temperature controls: each active equipment gets one instance per slot `T` in `temperature_slots`, with deadline `D T + tolerance`. Equipment without a schedule or slots gets one `UNKNOWN` instance.
3. Matching: a timed record matches the instance whose window `[T - tolerance, T + tolerance]` contains it. Remaining timed records go to the nearest unmatched instance. Records without time fill the earliest unmatched instances in slot order and add the warning `MEASUREMENT_TIME_NOT_PROVIDED`. A record matches at most one instance.
4. Cleaning controls: windows come from the frequency table. A zone without a policy gets one `UNKNOWN` instance per day. A cleaning record on the zone dated inside a window matches it.
5. Status of an instance:

| Condition | Status |
|-----------|--------|
| Day closed | NOT_REQUIRED |
| No schedule or no policy | UNKNOWN |
| Matched record, compliant | COMPLETED |
| Matched record, non-compliant | NON_COMPLIANT |
| No match and `now` ≤ deadline | PENDING |
| No match, `now` > deadline, and `now` still on the deadline's local date | OVERDUE |
| No match and `now` after the end of the deadline's local date | MISSED |

No record never yields COMPLETED (Req 16.3). `get_daily_status` returns:

```json
{
  "date": "2025-03-14", "establishment_id": 12, "timezone": "Europe/Paris",
  "temperature_controls": {"expected": 6, "completed": 4, "compliant": 3, "non_compliant": 1},
  "cleaning_controls": {"expected": 3, "completed": 2, "pending": 1, "schedule_unknown": 0},
  "open_incidents": [{"id": 77, "equipment": "Congélateur 1", "status": "open", "has_corrective_action": false}],
  "missing_controls": [{"type": "temperature", "equipment": "Frigo légumes", "slot": "16:00", "status": "OVERDUE"}],
  "warnings": []
}
```

`completed` counts COMPLETED and NON_COMPLIANT (a control was done), and `compliant` counts COMPLETED only. NOT_REQUIRED instances are excluded from `expected`. `get_missing_controls(from, to)` returns OVERDUE, MISSED, and UNKNOWN instances. A missing daily cleaning on a working day appears as OVERDUE and later MISSED (Req 16.9, T14).

Daylight-saving days: windows are built in local time with `zoneinfo`. Non-existent or ambiguous local times use `fold=0`. Tests include both clock-change days.

## Register export

`export_register(establishment_id, register_type, start_date, end_date, format)` with `register_type` in `temperatures`, `cleanings`, `incidents`, `corrective_actions`, `modification_history`, and `format` in `csv`, `json`, `pdf`.

- The export runs in a read-only `REPEATABLE READ` transaction, so one export sees one snapshot. It reads only from the database (Req 17.4).
- CSV is UTF-8 without BOM, RFC 4180 quoting, CRLF line ends, a fixed column order per register, one header row, ordered by `measured_date`, `measured_time` (nulls first), then `id`.
- The temperatures register holds exactly one row per stored row of the period, originals and corrections. Columns include `record_id`, `supersedes_id`, `effective` (`yes` for the head of a chain), `superseded_by`, `correction_reason`, `policy_version`, `threshold_min`, `threshold_max`, `compliant`, and `recorded_at` (UTC ISO). The effective value and the full history are both visible, and the row count equals the stored count (Req 17.6, 17.8, T16).
- Text columns that begin with `=`, `+`, `-`, `@`, tab, or CR get a leading apostrophe against spreadsheet formula injection. Numeric columns are never altered, so `-18.00` stays numeric.
- JSON mirrors the CSV rows. PDF (`reportlab`) renders the same rows and is delivered only by URL.
- Delivery (Req 17.5): CSV and JSON up to `EXPORT_INLINE_MAX_BYTES` (default 200 KB) return inline as text content. Larger files and PDF go to `export_files` and return a URL `/exports/{token}`. The token is 256 random bits, stored as a hash, bound to user and tenant, valid 10 minutes, and good for one download. The endpoint also checks that the user is still active. The token is a bearer capability, which is a residual risk: anyone holding the URL within the window can fetch the file once. `docs/mcp-tools.md` states this.
- Permission: Manager and Client_Admin, or an Operator with `can_export`. Otherwise ACCESS_DENIED (Req 17.7). Each export writes an audit event.

## Audit

- `audit.write_event(uow, ctx, action, resource, result, details)` runs inside each write service's transaction and in the failure path in a second transaction.
- `details` is built from a whitelist per action, so a password, code, or token cannot be copied in by accident (Req 19.4).
- Hash chain (`AUDIT_HASH_CHAIN=true`): per tenant, `pg_advisory_xact_lock(hash(tenant, 'audit'))` serializes appends. Then `seq = last_seq + 1`, `prev_hash = last.hash`, and `hash = SHA256(prev_hash || canonical_json(event))`. `verify_chain(tenant)` recomputes the chain and reports the first break (Req 19.5).
- External anchoring (`AUDIT_ANCHOR_URL` set): a scheduled job posts the latest `(tenant, seq, hash)`. A failure raises a metric and retries, and never blocks writes (Req 19.6).
- Documentation calls the chain a tamper-evidence measure. An owner-role user could rewrite a whole chain, which only the external anchor would reveal (Req 19.7).
- `get_audit_history(establishment_id, resource?, from?, to?)` uses a cursor and a maximum page size of 200 (Req 19.2).
- Events with `organization_id IS NULL` (failed login for an unknown user) are written by `haccp_auth` and are invisible to the application role.

## Metrics, health, and readiness

- `GET /health` and `GET /ready` return success when the database answers `SELECT 1`. `/ready` also checks that `alembic_version` is at the expected head. Both return 503 when the database is unreachable (Req 24.5, 24.6).
- `/metrics` requires `Authorization: Bearer ${METRICS_TOKEN}` and nginx does not expose it publicly (Req 24.4).

| Metric | Type | Labels |
|--------|------|--------|
| `haccp_mcp_requests_total` | counter | `tool`, `outcome` (`ok`, `tool_error`, `protocol_error`, `denied`) |
| `haccp_mcp_request_duration_seconds` | histogram | `tool` |
| `haccp_temperature_records_total` | counter | `compliant` |
| `haccp_cleaning_records_total` | counter | `result` |
| `haccp_non_compliance_total` | counter | `record_type` |
| `haccp_open_incidents` | gauge | none, from `metrics_open_incidents()` |
| `haccp_database_errors_total` | counter | `kind` (`unavailable`, `persistence_unknown`, `other`) |
| `haccp_authentication_failures_total` | counter | `reason` |
| `haccp_export_requests_total` | counter | `register_type`, `format` |
| `haccp_idempotency_hits_total` | counter | none |

Label values come from closed enumerations, so no operator id, tenant id, or personal data appears (Req 24.10). Histogram buckets include 0.5 s so the 95th-percentile target can be read directly (Req 26.1).

## Deployment, configuration, and backups

`.env.example` documents every new variable: `PUBLIC_BASE_URL`, `DATABASE_URL_APP`, `DATABASE_URL_AUTH`, `DATABASE_URL_OWNER`, `OAUTH_SIGNING_KEYS`, `OAUTH_ACCESS_TOKEN_TTL_SECONDS`, `OAUTH_REFRESH_TOKEN_TTL_DAYS`, `OAUTH_AUTH_CODE_TTL_SECONDS`, `OAUTH_PREREGISTERED_CLIENTS`, `OAUTH_DCR_ENABLED`, `MCP_RATE_LIMIT_PER_MINUTE`, `LOGIN_MAX_FAILURES_PER_ACCOUNT`, `LOGIN_MAX_FAILURES_PER_IP`, `CORS_ALLOWED_ORIGINS`, `METRICS_TOKEN`, `AUDIT_HASH_CHAIN`, `AUDIT_ANCHOR_URL`, `EXPORT_INLINE_MAX_BYTES`, `IDEMPOTENCY_RETENTION_DAYS`, `BACKUP_*` (Req 24.14). Secrets come from environment variables or a secret store and are not in the repository (Req 23.8). The existing `.env.prod` is checked for committed secrets before the first release, and any found are rotated.

Compose:

- `frontend` has `profiles: ["frontend"]`. `docker compose up` starts nginx, mcp-server, auth, api, postgres, backup, and migrate. `docker compose --profile frontend up` also starts the frontend with its previous behavior (Req 24.11 to 24.13).
- `postgres` is on a private network with no published port. `mcp-server`, `auth`, and `api` depend on `migrate` completing.
- CORS: `mcp-server` and `auth` allow only origins in `CORS_ALLOWED_ORIGINS` (Req 23.7).

Backups (Req 25):

- The Postgres image includes WAL-G. `archive_command` runs `wal-g wal-push` with `archive_timeout=60`, which bounds the loss window to about one minute plus archive latency, inside the 5-minute RPO.
- The `backup` service mounts the data volume read-only and runs `wal-g backup-push` daily, then `wal-g delete retain FULL ${BACKUP_RETENTION_FULL}`. Archives and base backups are encrypted with `WALG_LIBSODIUM_KEY` and stored in an off-host S3-compatible bucket from `BACKUP_STORAGE_URL`.
- `docs/deployment.md` gives a monthly restore drill: restore into a scratch instance, run `alembic current`, run the acceptance suite's read-only subset, and record the elapsed time against the 2-hour RTO. The drill is the only evidence for the RTO.
- The sizing note (1,000 restaurants, 20 operations a day, about 7.3 million operations and 15 GB a year) and the minimum size (2 to 4 vCPU, 8 GB) go into `docs/deployment.md`, with a load-test script that checks the 500 ms 95th-percentile target (Req 26).

## Security hardening

- ChatGPT is untrusted. Every argument is validated by schema and by the service. Free-text fields (observations, descriptions) are stored and returned as data. The server never interprets them, and tool results mark them as `user_text` in structured fields so instructions inside them are not treated as server commands (Req 23.2).
- All SQL uses SQLAlchemy bound parameters. No tool builds SQL from client text. A test sends injection strings through every free-text and filter field (Req 23.4).
- Every response of a write tool echoes only ids and values the caller may see.
- The static API token path does not exist in the MCP server. Tests assert that a token not issued by the authorization server is refused (Req 4.16).
- Logs hold request ids, tool names, and outcomes. They hold no tokens, passwords, or free text.

## ChatGPT Android feasibility gate

The gate is a documented manual procedure against a deployed HTTPS instance, with results in `docs/feasibility/android-gate.md`. It blocks product validation, not MCP server development (Req 28.10).

| Step | Check | Evidence |
|------|-------|----------|
| G1 | A custom MCP connector is created in ChatGPT Web on a Business, Enterprise, or Edu plan with the needed permission | Screenshot, plan name |
| G2 | Client registration mode works: pre-registered, else dynamic | Mode, client id |
| G3 | OAuth sign-in and consent complete from the Android app | App version, device and OS |
| G4 | `tools/list` shows the permitted tools | Tool names shown |
| G5 | One read tool (`get_user_context`) and one write tool (`record_temperatures`) succeed. The record is found in the database. | Record id, audit event id |
| G6 | Dictation followed by send triggers the tools (T22) | Spoken sentence, resulting call |
| G7 | Distribution path through the ChatGPT Apps SDK is checked | Notes |

The file records date, app version, device or OS version, connector mode, plan, and the result of each step (Req 28.6). Real-time voice mode is not assumed to support tools (Req 28.7).

Outcomes:

- All steps pass: the gate result sets the registration default and Android steps in `docs/chatgpt-setup.md`.
- G2 or G3 fails: record the cause. Switch registration mode if that fixes it. Otherwise the product is not reported as validated until the user accepts the limitation in writing (Req 28.9).
- The documentation does not claim Android compatibility before G5 passes on a real device (Req 28.8).

## Error Handling

| Failure | Behavior |
|---------|----------|
| Missing, invalid, expired, or revoked token | HTTP 401 with `WWW-Authenticate`, error code AUTH_REQUIRED, no data change |
| Missing scope or insufficient Role | ACCESS_DENIED, naming the scope when it is the cause |
| Cross-tenant or unknown id | ACCESS_DENIED with the same text either way |
| Unknown tool | Protocol error, no change |
| Schema violation | JSON-RPC `-32602` with field list |
| Bad temperature or unit | INVALID_TEMPERATURE, no record |
| Unknown or ambiguous equipment | EQUIPMENT_NOT_FOUND or AMBIGUOUS_EQUIPMENT with candidates |
| No confirmed threshold, unconfirmed default, zone not configured | MISSING_CONFIGURATION |
| Unconfirmed sign or legacy confirmation, closure prerequisites, reason missing | CONFIRMATION_REQUIRED |
| Same key, different content | IDEMPOTENCY_CONFLICT |
| Database cannot be reached | DATABASE_UNAVAILABLE, `persisted` never true |
| Commit outcome unknown | PERSISTENCE_UNKNOWN, `persisted` never true. Client retries with the same key. |
| Rate limit | HTTP 429 with `Retry-After` |
| Governed row mutated through legacy REST | HTTP 409 |

## Testing Strategy

### Layers

| Layer | Tooling | Scope |
|-------|---------|-------|
| Pure unit and property tests | pytest, Hypothesis (at least 100 examples per property) | `policy`, `schedule`, normalization, fingerprinting, CSV rendering, token and PKCE logic |
| Service tests against PostgreSQL | pytest with a real PostgreSQL container, connecting as `haccp_app` | RLS, triggers, transactions, idempotency, audit chain |
| MCP protocol tests | HTTP client against the ASGI app and a real database | auth middleware, schema validation, tool catalogue, annotations |
| Regression | Existing backend tests and a recorded REST contract suite | Req 3, Req 27.30 |
| Manual | `docs/feasibility/android-gate.md` | T22 |

Rules:

- Tests always connect as `haccp_app`. A fixture asserts the role is neither superuser nor BYPASSRLS, so RLS tests cannot pass by accident.
- The suite creates its own tenants, establishments, and users per run and removes them at the end (Req 27.29). It runs against a freshly migrated database (Req 27.27) with one command, `make acceptance`, which exits non-zero on any failure (Req 27.28).
- Thresholds in T01 to T06 are fixtures of a test establishment, never defaults (Req 27.2). Example fixtures: a freezer with a maximum limit, a fridge and a vegetable fridge with their own limits. The values live only in the test fixtures.
- Each property test carries a tag of the form `Feature: ai-haccp-mcp, Property <number>: <title>`, where the number and title come from the Correctness Properties section.
- Coverage gate: `pytest --cov=services --cov-fail-under=90` (Req 26.3). The tenant-isolation tests (T11 and Properties 3, 4) must all pass (Req 26.4).
- Property tests are not used for infrastructure checks (nginx, Compose, backups), the Android gate, or documentation. Those use smoke checks, integration tests, or the manual gate.

### T01 to T24

| ID | Behavior | Test type | Notes |
|----|----------|-----------|-------|
| T01 | Freezer -19 compliant | Example plus Property 10 | Fixture limits |
| T02 | Freezer -18 compliant | Example (boundary) plus Property 10 | Inclusive limit equal to fixture maximum |
| T03 | Freezer -4 creates an Incident | Example plus Property 16 | `deviation` and `violated_limit` checked |
| T04 | Vegetable fridge 2 compliant | Example | |
| T05 | Fridge 5 compliant | Example (boundary) | |
| T06 | Fridge 6 non-compliant | Example (boundary) | |
| T07 | Ambiguous equipment | Example plus Property 15 | Two fridges, name "frigo" |
| T08 | Missing temperature creates no record | Example | Row count unchanged, `skipped` lists it |
| T09 | Repeated request, no duplicate | Property 25 | |
| T10 | PostgreSQL unavailable | Integration, fault injection | DATABASE_UNAVAILABLE, no `persisted: true`, no rows |
| T11 | Other tenant refused | Property 3 | Includes direct SQL as `haccp_app` |
| T12 | Correction keeps original | Property 21 | |
| T13 | Threshold change preserves history | Property 12 | |
| T14 | Missing daily cleaning flagged | Example plus Property 18 | |
| T15 | Closed restaurant respects calendar | Example plus Property 18 | |
| T16 | Monthly CSV exact | Property 20 | Golden file for one month, plus round trip |
| T17 | New conversation retrieves the register | Integration | A fresh HTTP client with a new token and no shared state calls `get_daily_status` and `list_temperature_records` and sees earlier data |
| T18 | Data kept after restart | Integration | Restart `mcp-server` and `postgres` containers, then read |
| T19 | Corrective action updates incident | Example plus Property 17 | |
| T20 | Deletion refused | Example | `tools/list` has no delete tool, a `delete_record` call is refused, and `DELETE` and `UPDATE` on governed rows fail as `haccp_app` (Property 22) |
| T21 | Unknown time stays empty | Property 27 | `measured_time` and `measured_at` null, warning present |
| T22 | Android dictation end to end | Manual, gate step G6 | Recorded in the gate file |
| T23 | Expired token refused | Property 9 plus example | Expired, revoked, wrong audience, wrong signature |
| T24 | Commit succeeded, response lost | Integration with fault injection, plus Property 25 | See below |

T24 procedure: with the fault injector on, call `record_temperatures` with key K. The injector commits and then drops the response, so the client sees a failure. The test asserts one set of rows exists. It retries with key K and checks that the response equals the stored first result with `idempotent_replay: true`, and the row count is unchanged. A second variant makes the `COMMIT` round trip fail, so the client sees PERSISTENCE_UNKNOWN. Both variants of the retry must produce no duplicate, whichever side of the commit the failure fell on. A third variant fails before `COMMIT`, and the retry must create the rows exactly once.

### Static and structural checks

- Tool catalogue: exactly the 22 names, correct read and write classification, annotations (Req 8.1 to 8.9).
- Migration lint: no `DROP`, `RENAME`, type change, or `SET NOT NULL` on existing objects, apart from the one allowed default form.
- RLS coverage: every table with a tenant column has RLS enabled and forced.
- No numeric temperature limits in `remote_mcp/`, `services/`, tool descriptions, or `docs/chatgpt-instructions.md`.
- No `import shared` or `from shared` in new packages.
- Documentation checks: the French instructions contain the 19 rules, the 22 tool examples, and the scripted ambiguity cases of Req 12.5 to 12.10.

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system, essentially a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

Reflection on redundancy: the prework produced about 40 testable items. Items that test the same invariant were merged. Compliance (11.3, 11.6, 11.8, 14.3) is one property. Token validation (4.13 to 4.15) is one property. Isolation of reads, writes, and unknown ids (2.1, 2.2, 2.6 to 2.9) is one property. The three append-only items (18.2, 18.4, 18.5, 18.6) form two properties, one for the service and one for the database. Items that are structural (14.5, 8.1) or manual (T22) are covered by the static checks and the gate and are not properties.

### Property 1: Migration preserves data and is idempotent

*For any* database populated with legacy rows, applying the migrations preserves every existing row of every existing table unchanged, and applying them a second time leaves the schema and data unchanged.

**Validates: Requirements 1.9, 1.10, 1.11**

### Property 2: Composite foreign keys prevent cross-tenant references

*For any* two tenants and any child row of one tenant that names a parent row of the other tenant, the database rejects the insert or update.

**Validates: Requirements 1.7**

### Property 3: Tenant isolation of every tool

*For any* set of tenants with arbitrary data, any caller, any tool, and any arguments (including foreign establishment ids, foreign record ids, and a tenant identifier in the arguments), the tool returns only rows of the caller's tenant and permitted establishments, changes no foreign data, and answers an inaccessible or nonexistent id with the same error text. When the caller has several establishments and gives none, the error lists exactly the permitted establishments.

**Validates: Requirements 1.13, 2.1, 2.2, 2.6, 2.7, 2.8, 2.9**

### Property 4: Tenant context does not leak between transactions

*For any* sequence of transactions on a shared pooled connection with arbitrary tenants (including a transaction that sets no context), each transaction sees only its own tenant's rows, and a transaction without context sees no rows.

**Validates: Requirements 2.5**

### Property 5: Authorization is the conjunction of scope and Role

*For any* token scope set, Role, and tool, the call is permitted exactly when the token holds the tool's scope and the Role allows the tool for the target establishment, a denied call changes no data, and `tools/list` returns exactly the tools whose scope is in the token.

**Validates: Requirements 6.2, 6.3, 6.4, 6.7, 6.8, 6.9, 6.10, 10.6, 15.5**

### Property 6: Authorization code safety

*For any* authorization request and code exchange, a request without an S256 challenge, with an unregistered redirect URI, or with a verifier that does not hash to the challenge, a different client id, or a different redirect URI is rejected. A valid code is accepted at most once within 60 seconds, and presenting it again is rejected and revokes the tokens issued from it.

**Validates: Requirements 4.2, 4.5, 4.6, 4.7, 4.11**

### Property 7: Refresh rotation

*For any* refresh token, using it yields a new access token and a new refresh token, and the old refresh token is no longer accepted. Presenting a used refresh token revokes the grant. No stored code or refresh token equals its plaintext.

**Validates: Requirements 4.8, 4.9, 4.10**

### Property 8: Access token validation

*For any* access token that is expired, revoked, signed with an unknown key, issued by another issuer, or issued for another audience, and any token of an inactive user, the server rejects the call with HTTP 401 and AUTH_REQUIRED and changes no data. A valid token signed by any currently published key is accepted, including after a key rotation, and a grant revoked at time t is refused for every request after t plus 5 seconds.

**Validates: Requirements 4.12, 4.13, 4.14, 4.15, 4.16, 23.9**

### Property 9: Schema validation rejects malformed arguments

*For any* tool and any argument object that violates its JSON Schema (missing required field, wrong type, extra field), the server reports every invalid field and changes no data.

**Validates: Requirements 7.3, 7.4, 11.4**

### Property 10: Compliance evaluation

*For any* configured limits and any valid measured value, the record is compliant if and only if the value lies within the limits inclusive. The result carries the limits and the policy version used. `deviation` is 0 when compliant, and otherwise the positive distance to the nearest violated limit. An out-of-range value is a successful result and never an error.

**Validates: Requirements 9.3, 11.3, 11.6, 11.8, 14.3, 22.3**

### Property 11: No threshold, no verdict

*For any* equipment with no confirmed active policy (none at all, or only an "unconfirmed default"), `record_temperatures` returns MISSING_CONFIGURATION and creates no record.

**Validates: Requirements 9.1, 9.2, 9.8**

### Property 12: Policy versions keep history

*For any* sequence of threshold changes on an equipment, each change adds a version with the user and time, all earlier versions remain unchanged, and records stored before a change keep their stored policy version and limits.

**Validates: Requirements 9.4, 9.12**

### Property 13: Legacy default marking

*For any* set of `user_temperature_ranges` rows, the migration marks a category unconfirmed exactly when both its limits equal the former defaults, changes no limit value, and new rows created without limits store null.

**Validates: Requirements 9.6, 9.7**

### Property 14: Temperature calls are atomic, truthful, and use the authenticated operator

*For any* `record_temperatures` call, with arbitrary entries including invalid units, non-finite values, unknown equipment, and missing values, either all valid records of the call are stored in one transaction and the result lists them with the authenticated user as operator, or a hard error is returned and nothing is stored. Entries with a missing temperature create no record. A result reports `persisted: true` only if the rows are visible in a new transaction.

**Validates: Requirements 11.4, 11.7, 11.9, 11.10, 11.11, 11.13, 20.4, 20.5**

### Property 15: Equipment resolution never guesses

*For any* establishment with arbitrary equipment names and aliases, a name that matches exactly one equipment resolves to it, a name that matches several returns AMBIGUOUS_EQUIPMENT with every candidate and creates no record, and registering a name or alias already used in the establishment (after normalization) is rejected.

**Validates: Requirements 10.5, 12.1, 12.2**

### Property 16: Non-conformity opens one linked incident atomically

*For any* non-compliant temperature or cleaning record, an incident linked to that record exists in the same committed transaction. For any compliant record, no incident is created. A later compliant record leaves earlier open incidents open.

**Validates: Requirements 13.5, 14.2, 14.6**

### Property 17: Incident closure preconditions

*For any* incident state and caller Role, `close_incident` succeeds exactly when the caller is a Manager or Client_Admin and a corrective action with a disposition and a linked verification record exists. Otherwise the incident stays open, and on success the closing user, time, and treatment are stored. Declaring a corrective action marks the incident as having one.

**Validates: Requirements 15.1, 15.2, 15.3, 15.4, 15.6**

### Property 18: Control status computation

*For any* schedule, calendar, set of records, and current time, every expected control gets exactly one status. A control with no matching record is never COMPLETED. Controls on a closed day are NOT_REQUIRED. Controls without a schedule are UNKNOWN. A missing daily cleaning on a working day is OVERDUE on that day and MISSED afterwards. For every frequency type, the generated instances follow the frequency definition.

**Validates: Requirements 13.3, 16.1, 16.2, 16.3, 16.4, 16.5, 16.9**

### Property 19: Daily status is consistent with stored data

*For any* establishment and date, the counts in `get_daily_status` equal the counts derived from the stored effective records and the schedule, and `get_missing_controls` returns exactly the OVERDUE, MISSED, and UNKNOWN instances of the period.

**Validates: Requirements 16.6, 16.7, 16.8**

### Property 20: Export fidelity

*For any* establishment and period, parsing a CSV export yields exactly the stored rows of that period, with the correction chain visible and the effective value marked. The export is identical when generated twice on the same data, and an export request by a user without export rights is refused.

**Validates: Requirements 17.1, 17.6, 17.7, 17.8**

### Property 21: Corrections append and never overwrite

*For any* governed record and any non-empty reason, `correct_record` leaves the original row byte-for-byte unchanged, adds a linked row and an audit event, and makes the new row the effective one. A call without a reason changes nothing.

**Validates: Requirements 18.2, 18.3, 18.4**

### Property 22: Governed rows are immutable in the database

*For any* governed record row and any `UPDATE` or `DELETE` issued as the application role, the database rejects it, with the single exception of the incident status and closure fields. Legacy rows keep their previous behavior.

**Validates: Requirements 18.5, 18.6**

### Property 23: Audit completeness and hygiene

*For any* write tool call, successful or refused, an audit event exists with the identity, tenant, establishment, action, resource, request id, and result. For any OAuth or login event, an event exists. No audit event field contains a password, code, or token used in the test.

**Validates: Requirements 19.1, 19.3, 19.4**

### Property 24: Audit chain tamper evidence

*For any* sequence of audit events with chaining enabled, `verify_chain` succeeds on the unmodified chain and fails at the first event that was altered, removed, or reordered.

**Validates: Requirements 19.5**

### Property 25: Idempotent replay

*For any* write call and any number of retries with the same key and the same content, including retries after a lost response or a PERSISTENCE_UNKNOWN result, exactly one set of rows exists and every retry returns the first result. A retry with the same key and different content returns IDEMPOTENCY_CONFLICT and changes nothing.

**Validates: Requirements 20.1, 20.2, 20.3, 20.6**

### Property 26: Date and time semantics

*For any* establishment timezone, instant, and optional measured time, "today" and "yesterday" resolve to the local dates of that timezone (Europe/Paris when none is set), `measured_date`, `measured_time`, `measured_at`, and `recorded_at` are stored separately, `recorded_at` comes from the server clock, and an absent measured time leaves `measured_time` and `measured_at` null with the warning MEASUREMENT_TIME_NOT_PROVIDED.

**Validates: Requirements 11.12, 21.1, 21.2, 21.3, 21.4, 21.5**

### Property 27: Error contract

*For any* failing tool call, the response has exactly one code from the closed set of ten, a plain-language message, and no stack trace, SQL, or internal identifier.

**Validates: Requirements 8.10, 22.1, 22.2**

### Property 28: Input is data

*For any* string, including SQL fragments and instruction-like text, used in any free-text or filter field, the string is stored and returned unchanged and causes no other effect.

**Validates: Requirements 12.4, 23.2, 23.4**

### Property 29: Configuration round trip

*For any* valid configuration of equipment, aliases, thresholds, zones, policies, and schedule, saving it and reading it back with `get_establishment_config` returns an equivalent configuration, with each threshold stored as a new confirmed version.

**Validates: Requirements 10.2, 10.3, 10.4**

### Property 30: Metrics carry no personal labels

*For any* sequence of tool calls by arbitrary users and tenants, no metric label value contains a user identifier, tenant identifier, or personal data, and label values belong to the closed sets listed in this design.

**Validates: Requirements 24.10**

## Open items and decisions

| Open item (requirements) | Decision |
|--------------------------|----------|
| Scope names and tool mapping | Ten scopes, listed in [Scope names and tool mapping](#scope-names-and-tool-mapping-resolves-the-open-item). Each of the 22 tools needs exactly one scope. The role matrix is applied in addition. |
| `deviation` for a record within range | `deviation = 0`, never null. Out of range it is the positive distance to the nearest violated limit, and `violated_limit` gives the direction. |
| `shared` submodule | Recorded as an unaudited dependency. No new import. Unchanged until the user decides. |
| Dynamic registration or pre-registered client | Both implemented. Default is pre-registered until the feasibility gate runs. |

Requirement wording that this design could not satisfy literally, for the requirements owner to review:

1. Req 7.4 (tool error naming invalid fields) conflicts with Req 22.2 (only ten codes). The design returns a JSON-RPC `-32602` error for schema violations.
2. Several refusals have no dedicated code (closure prerequisites, record not accessible, zone not configured). The design reuses the ten codes with a `details.reason`.
3. Req 9.7 speaks of rows. The design marks categories, which is finer.
4. Req 11.1 lists `equipment_id` only. The design adds an optional `equipment_name` so that AMBIGUOUS_EQUIPMENT (T07) can occur.
5. Req 18.6 denies `UPDATE` and `DELETE` on record tables. Legacy tables that the REST API still updates are protected by a trigger for governed rows only.
6. Export download URLs are bearer capabilities with a 10-minute single-use limit. Inline delivery is the default for the MVP.
