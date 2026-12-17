# Implementation Plan: ai-haccp-mcp

## Overview

This plan adds a remote MCP server (22 tools), a built-in OAuth 2.0 server, a multi-tenant data model with PostgreSQL row-level security, and the supporting services, tests, deployment, and documentation to the existing AI-HACCP FastAPI backend. The implementation language is Python 3 (FastAPI, SQLAlchemy 2, psycopg2, Alembic, pytest, Hypothesis), as set in the design.

Phases from the brief map to top-level tasks as follows:

| Phase | Task | Phase | Task |
|-------|------|-------|------|
| 0 Audit and feasibility spike | 1 | 5 Legacy REST integration | 9 |
| 1 Migrations, roles, RLS | 2 | 6 Acceptance suite and property tests | 10 |
| 2 Services | 4 | 7 Compose, nginx, backup, metrics | 12 |
| 3 OAuth server | 6 | 8 Documentation | 13 |
| 4 Remote MCP server and 22 tools | 7 | 9 Android feasibility gate | 14 |

Checkpoints are tasks 3, 5, 8, 11, and 15.

## Tasks

- [x] 1. Phase 0: Audit and feasibility spike
  - [x] 1.1 Spike the MCP SDK for Streamable HTTP
    - Create `src/backend/remote_mcp/requirements.txt` with a newer `mcp` release. Leave the legacy `mcp==1.0.0` pin in `src/backend/requirements.txt` untouched.
    - Build a throwaway ASGI app with `stateless_http` and `json_response` that serves `initialize`, `tools/list`, and `tools/call` for one dummy tool, and exercise it with an HTTP client.
    - Check that annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`), `structuredContent`, and `outputSchema` pass through, and that an ASGI middleware can return HTTP 401 with `WWW-Authenticate` before the SDK handles the request.
    - Record the result in `docs/feasibility/spike-mcp-sdk.md`: SDK version, what works, what does not, and the decision between the SDK and a hand-written JSON-RPC handler (`initialize`, `tools/list`, `tools/call`, `ping`).
    - _Requirements: 7.1, 7.2, 7.3, 7.5, 7.7, 8.8, 8.9, 24.2_

  - [x] 1.2 Spike the SSO hook for the OAuth login page
    - Read the SSO callback in `src/backend/main.py` and `docs/SSO_README.md`, and the password check used by the existing login.
    - Write a small proof of concept that returns the authenticated user id from both the password login and the SSO callback without issuing the legacy JWT.
    - Record the exact hook (function names, session or cookie behavior, what is needed to call it from a separate `auth` process) in `docs/feasibility/spike-sso-hook.md`.
    - _Requirements: 4.3_

  - [x] 1.3 Audit the repository and record dependencies
    - Write `docs/feasibility/audit.md` covering: committed secrets in `.env.prod` and other files (list the variables to rotate, do not copy values), every location with hardcoded temperature limits (`models.py`, `schemas.py`, `main.py`, `scripts/*.sql`, `src/backend/init_temp_config.py`, `create_demo_data.py`, frontend pages and translations), the three DDL sources, the existing backend tests, and the legacy `PUT` and `DELETE` endpoints that touch record tables.
    - Record the `shared` submodule URL (`https://github.com/Sam9682/ai-swautomorph--shared.git`), the pinned commit read from git, and the statement that it has not been audited.
    - _Requirements: 3.5, 9.5, 9.11, 23.8, 30.1, 30.2_

  - [x] 1.4 Record the REST regression baseline before any schema change
    - Run the existing backend tests and record the result.
    - Add a recorded REST contract suite (`tests/regression/`) that captures status codes and body shapes of existing endpoints against the unmigrated schema and stores them as fixtures, so later tasks can compare against them. This task is required because the baseline cannot be captured after the migrations.
    - _Requirements: 3.1, 3.2, 3.5, 27.30_

- [x] 2. Phase 1: Migrations, roles, and row-level security
  - [x] 2.1 Set up Alembic and the baseline revision
    - Create the Alembic environment under `src/backend/migrations/` (`env.py`, `alembic.ini`, `versions/`), reading `DATABASE_URL_OWNER`.
    - Add `0001_baseline` that creates the legacy tables with `IF NOT EXISTS` and stamps databases that already contain them. Leave `scripts/init.sql` and `create_all` for the legacy tables as they are.
    - _Requirements: 1.2, 1.9, 1.10, 1.11_

  - [x] 2.2 Provision database roles
    - Write `scripts/db/provision_roles.sql` creating `haccp_owner`, `haccp_app`, and `haccp_auth` (no superuser, no BYPASSRLS for the last two, `NOINHERIT`), idempotent, with passwords read from environment variables at run time.
    - Add a `migrate` entrypoint script that runs role provisioning and `alembic upgrade head` as `haccp_owner`.
    - _Requirements: 2.4, 23.8_

  - [x] 2.3 Add revision `0002_tenancy_core`
    - Create `establishments` (timezone default `Europe/Paris`), `memberships`, `equipment`, and `equipment_aliases`. Add `UNIQUE (organization_id, id)` on parent tables, including `users`.
    - Backfill one tenant-wide membership per active user with the mapping in `migrations/role_mapping.py` (`admin` to Client_Admin, `manager` to Manager, anything else to Operator), overridable by an environment variable.
    - Use only additive operations, with `IF NOT EXISTS` guards.
    - _Requirements: 1.1, 1.3, 1.4, 1.7, 1.8, 1.9, 1.11, 6.5_

  - [x] 2.4 Add revision `0003_records_extension`
    - Add the nullable columns listed in the design to `temperature_logs`, `cleaning_records`, and `incidents`.
    - Create `temperature_policies`, `cleaning_zones`, `cleaning_policies`, `control_schedules`, `corrective_actions`, and `record_corrections`, with composite foreign keys that include `organization_id`, the check constraints, and the lookup indexes.
    - Report the count of legacy rows with `organization_id IS NULL` in the migration log without assigning an owner.
    - _Requirements: 1.2, 1.3, 1.5, 1.6, 1.7, 1.8, 1.9, 1.10, 1.11, 9.4_

  - [x] 2.5 Add revision `0004_threshold_confirmation`
    - Add `refrigerated_unconfirmed`, `frozen_unconfirmed`, `ambient_unconfirmed`, `confirmed_by`, and `confirmed_at` to `user_temperature_ranges`.
    - Mark a category unconfirmed when both its limits equal the former defaults (0.0/4.0, -25.0/-18.0, 15.0/25.0) and leave all values unchanged.
    - Run `ALTER COLUMN ... SET DEFAULT NULL` on the six limit columns only if a SQL-level default exists.
    - _Requirements: 9.5, 9.6, 9.7, 1.9, 1.11_

  - [x] 2.6 Add revision `0005_audit_idempotency_oauth`
    - Create `audit_events` (with `seq`, `prev_hash`, `hash`), `idempotency_keys`, `oauth_clients`, `oauth_codes`, `oauth_grants`, `oauth_refresh_tokens`, `rate_limits`, `auth_attempts`, and `export_files`.
    - Store code, refresh token, and export token values only as hashes. Add unique indexes that bind an idempotency key to tenant and operation.
    - _Requirements: 1.3, 4.10, 19.5, 20.3, 23.5, 23.6_

  - [x] 2.7 Add revision `0006_roles_grants_rls`
    - Grant the application roles only the privileges they need. Give the new record tables `SELECT, INSERT` only.
    - Enable and force RLS on every table with an `organization_id` column, with the tenant and establishment policies from the design (fail closed on a missing setting, `OR establishment_id IS NULL` on extended legacy tables).
    - Add the `forbid_governed_mutation()` trigger (`ENABLE ALWAYS`) with the incident status-field exception, the `temperature_records_effective` and `cleaning_records_effective` views, and the security-definer functions `auth_find_user`, `auth_grant_status`, and `metrics_open_incidents` with a fixed `search_path`.
    - _Requirements: 2.3, 2.4, 2.5, 18.6, 3.2_

  - [x] 2.8 Update SQLAlchemy models and Pydantic schemas
    - Extend `src/backend/models.py` with the new columns and tables, and remove the Python-side defaults on the six `UserTemperatureRange` limit columns.
    - Update `src/backend/schemas.py`: `UserTemperatureRangeCreate` defaults become `None`, and range responses gain the three `*_unconfirmed` fields without removing any existing field.
    - Keep `create_all` limited to the legacy tables.
    - _Requirements: 9.5, 9.6, 9.10, 1.2, 3.1_

  - [x] 2.9 Build the test infrastructure
    - Add `pytest`, `hypothesis`, and `pytest-cov` to a test requirements file, and `tests/conftest.py` with a PostgreSQL container fixture that applies the migrations to a fresh database.
    - Connect tests as `haccp_app` and add a fixture that asserts the role is neither superuser nor BYPASSRLS and owns no business table.
    - Add factories that create tenants, establishments, users, memberships, and test thresholds, and a teardown that removes them at the end of the run.
    - _Requirements: 2.4, 27.2, 27.27, 27.29_

- [x] 3. Checkpoint - Migrations and roles
  - Apply the migrations twice to a seeded database and confirm the second run changes nothing and the REST baseline from task 1.4 still passes.
  - Ensure all tests pass, ask the user if questions arise.

- [x] 4. Phase 2: Business services
  - [x] 4.1 Implement service foundations
    - Create `services/errors.py` with `ErrorCode` (the closed set of ten codes) and `ServiceError(code, message, details)` with whitelisted detail keys.
    - Create `services/context.py` with `TenantContext`, `Role`, `Membership`, and the role and permission matrix.
    - Create `services/uow.py` with `unit_of_work` (sets `app.tenant_id` and `app.establishment_ids` through `set_config(..., true)` before any query), commit classification (not committed, committed, unknown), the `FaultInjector` enabled by `HACCP_TEST_FAULTS=1` and rejected when `ENVIRONMENT=production`, and the startup guard that refuses to start if the role is a superuser, has BYPASSRLS, or owns a business table.
    - _Requirements: 2.4, 2.5, 8.10, 20.4, 20.5, 22.1, 22.2_

  - [x] 4.2 Implement `services/policy.py`
    - Implement `evaluate_range` (inclusive limits, `deviation` 0 when in range, `violated_limit`, one-sided policies, MISSING_CONFIGURATION when no limit exists).
    - Implement active-policy resolution that considers only `status = 'confirmed'` versions and never reads `user_temperature_ranges` or `configuration`.
    - _Requirements: 9.1, 9.2, 9.3, 9.8, 11.8, 14.3, 14.5, 22.3_

  - [x] 4.3 Implement `services/schedule.py` as pure functions
    - Generate control instances for temperature slots and for the seven cleaning frequency types, with calendar, exceptions, tolerance, and timezone handling through `zoneinfo` (`fold=0` for non-existent or ambiguous local times).
    - Implement record matching and the status table (PENDING, COMPLETED, OVERDUE, MISSED, NON_COMPLIANT, NOT_REQUIRED, UNKNOWN). The module makes no database call.
    - _Requirements: 13.3, 16.1, 16.2, 16.3, 16.4, 16.5, 16.9, 21.4, 21.5_

  - [x] 4.4 Implement `services/audit.py`
    - Implement `write_event` with a per-action whitelist for `details`, the failure-path second transaction, the per-tenant hash chain (advisory lock, `seq`, `prev_hash`, SHA-256), `verify_chain`, and the optional external anchor poster.
    - _Requirements: 19.1, 19.3, 19.4, 19.5, 19.6_

  - [x] 4.5 Implement `services/idempotency.py`
    - Implement `fingerprint` (canonical JSON, key excluded) and `run_idempotent` (advisory lock, replay with `idempotent_replay: true`, IDEMPOTENCY_CONFLICT, unique-violation fallback that re-reads the stored result, key row committed with the business rows).
    - Map commit outcomes to DATABASE_UNAVAILABLE and PERSISTENCE_UNKNOWN, and never set `persisted` before the commit returns.
    - _Requirements: 11.7, 20.1, 20.2, 20.3, 20.4, 20.5, 20.6, 20.7_

  - [x] 4.6 Implement `services/configuration.py`
    - Implement establishment creation, equipment and alias registration with normalization (NFKD, lower case, whitespace collapsed) and AMBIGUOUS_EQUIPMENT on duplicates, equipment update, cleaning zones and versioned cleaning policies, versioned control schedules, versioned temperature policies (new confirmed version with user and time), and the `operators` section (attach existing users by username or email, Client_Admin only).
    - Implement legacy range confirmation (`confirm_legacy_ranges` with `confirmed=true`, CONFIRMATION_REQUIRED otherwise) and `get_config` with `legacy_ranges_pending_confirmation`.
    - Enforce Role rules: Operators are refused for thresholds, zones, and configuration.
    - _Requirements: 1.4, 1.5, 9.4, 9.9, 9.12, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 6.7, 6.9_

  - [x] 4.7 Implement `services/temperatures.py`
    - Implement `record_temperatures` as designed: equipment resolution by id or name (exact then word-subset match), date resolution in the establishment timezone, `Decimal` validation (finite, at most two decimals, absolute value at most 999.99, unit `C`), skipped entries, MISSING_CONFIGURATION, one transaction per call, `recorded_at` from the database clock, `measured_at` only when a time is given, and the MEASUREMENT_TIME_NOT_PROVIDED warning.
    - Create an incident per non-compliant row in the same transaction through `services/incidents.py`, and write one audit event per call.
    - Implement `list_temperature_records` with period and equipment filters.
    - _Requirements: 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7, 11.8, 11.9, 11.10, 11.11, 11.12, 11.13, 12.1, 12.2, 12.4, 14.2, 21.1, 21.2, 21.3, 21.4_

  - [x] 4.8 Implement `services/cleanings.py`
    - Implement `record_cleaning` (zone by id or name, MISSING_CONFIGURATION with reason `ZONE_NOT_CONFIGURED`, `compliant` or `non_compliant` result, linked incident for a non-compliant result in the same transaction, operator from authentication) and `list_cleaning_records`.
    - _Requirements: 13.1, 13.2, 13.4, 13.5, 13.6, 14.2, 20.1_

  - [x] 4.9 Implement `services/incidents.py`
    - Implement incident creation linked to its source record, `list_incidents` with status and period filters, `record_corrective_action` (stores the action and sets `has_corrective_action`), and `close_incident` (Manager and Client_Admin only, requires an action, a non-empty `product_disposition`, and a verification record of the same establishment recorded at or after the incident, otherwise CONFIRMATION_REQUIRED with `details.missing`).
    - A later compliant record never changes an open incident.
    - _Requirements: 14.2, 14.4, 14.6, 15.1, 15.2, 15.3, 15.4, 15.5, 15.6_

  - [x] 4.10 Implement `services/corrections.py`
    - Implement `correct_record` for governed, currently effective records: reason required, insert a linked row with `supersedes_id`, re-evaluate against the policy active at correction time, add a `record_corrections` row and an audit event, open a new incident when the corrected row is non-compliant, and leave the original row untouched.
    - Return CONFIRMATION_REQUIRED with `NOT_EFFECTIVE_RECORD` or `REASON_REQUIRED` where the design says so.
    - _Requirements: 18.1, 18.2, 18.3, 18.4, 18.5, 6.7_

  - [x] 4.11 Implement `services/status.py`
    - Implement `get_daily_status` and `get_missing_controls` on top of `services/schedule.py` and the effective records, with the counts and field names defined in the design (`completed` counts COMPLETED and NON_COMPLIANT, `compliant` counts COMPLETED only, NOT_REQUIRED excluded from `expected`).
    - _Requirements: 16.1, 16.2, 16.3, 16.6, 16.7, 16.8, 16.9_

  - [x] 4.12 Implement `services/exports.py`
    - Generate temperatures, cleanings, incidents, corrective actions, and modification history registers in CSV (UTF-8 no BOM, RFC 4180, CRLF, fixed column order, deterministic ordering, formula-injection guard on text columns only), JSON, and PDF (`reportlab`) inside a read-only `REPEATABLE READ` transaction.
    - Implement inline delivery up to `EXPORT_INLINE_MAX_BYTES` and single-use hashed download tokens valid for 10 minutes stored in `export_files`. Enforce the export permission and write an audit event per export.
    - _Requirements: 17.1, 17.2, 17.3, 17.4, 17.5, 17.6, 17.7, 17.8, 6.8_

  - [ ]* 4.13 Write unit tests for the services
    - Cover `evaluate_range` boundaries, name normalization, fingerprinting, schedule edge cases (clock-change days, closed days, every-N-days), CSV quoting and the formula-injection guard, and the audit chain.
    - _Requirements: 9.3, 14.3, 16.4, 17.8, 19.5_

- [x] 5. Checkpoint - Services
  - Ensure all tests pass, ask the user if questions arise.

- [x] 6. Phase 3: OAuth 2.0 authorization server
  - [x] 6.1 Implement keys and the token service
    - Create `src/backend/oauth/` with ES256 key loading from `OAUTH_SIGNING_KEYS` (the first key signs, all verify, `kid` in the header), the JWKS document, access token issue and verify (claims `iss`, `aud`, `sub`, `org`, `scope`, `sid`, `jti`, `iat`, `exp`), PKCE S256 verification with constant-time compare, and SHA-256 hashing for codes and refresh tokens.
    - Cap the access token lifetime at 60 minutes and the refresh token lifetime at 30 days, and the code lifetime at 60 seconds.
    - _Requirements: 4.1, 4.5, 4.6, 4.8, 4.10, 23.8, 23.9_

  - [x] 6.2 Implement metadata, client registry, and the OAuth endpoints
    - Implement `/.well-known/oauth-authorization-server`, `/oauth/authorize` (reject a missing challenge or a method other than S256 with `invalid_request`, exact redirect URI match, error page instead of redirect for an unknown client), `/oauth/token` (single-transaction code exchange, reuse detection that revokes the grant, refresh rotation with reuse detection), `/oauth/revoke`, `/oauth/jwks.json`, and `/oauth/register` behind `OAUTH_DCR_ENABLED`.
    - Seed pre-registered clients from `OAUTH_PREREGISTERED_CLIENTS`. Build every metadata URL from `PUBLIC_BASE_URL`. Do not hardcode the ChatGPT redirect URI.
    - _Requirements: 4.1, 4.2, 4.5, 4.6, 4.7, 4.8, 4.9, 4.10, 4.11, 5.1, 5.4, 5.5_

  - [x] 6.3 Implement login, consent, SSO hook, and throttling
    - Implement `/login` on top of the hook recorded in task 1.2 (password check through `auth_find_user`, or the SSO redirect), the pending-request cookie (signed, `HttpOnly`, `SameSite=Lax`), the consent page in French that lists the ten scopes and the client name, CSRF tokens, and the security headers (CSP, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`).
    - Implement failed-login throttling per account and per source address through `auth_attempts` with `LOGIN_MAX_FAILURES_PER_ACCOUNT` and `LOGIN_MAX_FAILURES_PER_IP`.
    - _Requirements: 4.3, 4.4, 23.6, 6.1_

  - [x] 6.4 Assemble the `auth` application
    - Add `GET /account/grants` and `POST /account/grants/{id}/revoke` (a user revokes their own grants, a Client_Admin revokes any grant of the tenant), so revocation invalidates the grant's tokens for the next request.
    - Write audit events for authorization, token exchange, refresh, revocation, and failed login with whitelisted details only.
    - Create the ASGI entry point that wires the routes, CORS restricted to `CORS_ALLOWED_ORIGINS`, and the `haccp_auth` database connection.
    - _Requirements: 4.12, 19.3, 19.4, 23.7, 24.8_

  - [ ]* 6.5 Write unit tests for the OAuth components
    - Cover PKCE verification, code single-use and expiry, redirect URI matching, token claims, key rotation (token signed by an older published key still verifies), and hash-only storage.
    - _Requirements: 4.5, 4.6, 4.10, 4.11, 23.9_

- [x] 7. Phase 4: Remote MCP server and 22 tools
  - [x] 7.1 Implement the metrics module
    - Create `remote_mcp/metrics.py` with the ten `haccp_*` metrics and their closed label sets (no user, tenant, or personal data), histogram buckets that include 0.5 s, and the `/metrics` bearer check against `METRICS_TOKEN`.
    - _Requirements: 24.4, 24.9, 24.10, 26.1_

  - [x] 7.2 Implement the tool registry and schemas
    - Create `remote_mcp/registry.py` with `ToolSpec` and `TOOL_REGISTRY` for exactly the 22 tools: scope, roles, mutates flag, annotations (12 read tools read-only, `correct_record` and `close_incident` non-idempotent, other write tools idempotent with the same key), JSON input schemas with `additionalProperties: false` and no tenant or operator field, output shapes, and descriptions that state purpose, required arguments, and whether data changes, with no numeric limits.
    - Require `idempotency_key` on all 10 write tools. Expose no delete or in-place edit tool.
    - _Requirements: 6.1, 6.2, 8.1, 8.2, 8.3, 8.4, 8.6, 8.8, 8.9, 8.11, 9.11, 11.4_

  - [x] 7.3 Implement the authentication middleware
    - Read the bearer token and validate signature, `iss`, `aud`, and `exp`, then call `auth_grant_status` for revocation and user status. Return HTTP 401 with `WWW-Authenticate: Bearer resource_metadata="<PUBLIC_BASE_URL>/.well-known/oauth-protected-resource"` and AUTH_REQUIRED for any failure, before any tool code runs. Accept no static token.
    - Load memberships, build the `TenantContext`, and apply the per-user rate limit through `rate_limits` (HTTP 429 with `Retry-After`).
    - _Requirements: 4.12, 4.13, 4.14, 4.15, 4.16, 5.3, 23.5_

  - [x] 7.4 Implement the dispatch pipeline
    - Create `remote_mcp/dispatch.py`: scope check (ACCESS_DENIED naming the missing scope), schema validation (JSON-RPC `-32602` with a field list), establishment resolution (ACCESS_DENIED with `ESTABLISHMENT_REQUIRED` listing permitted establishments), Role check, handler run in `unit_of_work` (write tools through `run_idempotent`), structured content plus a one-line French summary, and `usage_logs` through the existing `log_usage`.
    - Map `ServiceError` and connection failures to the ten error codes, and hide stack traces, SQL, and internal ids. Return the same text for an inaccessible and a nonexistent id. Filter `tools/list` by token scope.
    - _Requirements: 1.13, 2.1, 2.2, 2.8, 6.3, 6.4, 6.10, 7.3, 7.4, 7.5, 8.5, 8.7, 8.10, 19.8, 22.1, 22.2_

  - [x] 7.5 Implement the configuration tool handlers
    - Implement `get_user_context`, `list_establishments`, `create_establishment`, `get_establishment_config`, `configure_establishment`, `list_equipment`, `register_equipment`, `update_equipment`, `list_cleaning_zones`, and `configure_cleaning_zone` as thin calls into `services/configuration.py`.
    - _Requirements: 6.5, 6.6, 6.7, 6.9, 8.1, 9.4, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6_

  - [x] 7.6 Implement the record tool handlers
    - Implement `record_temperatures`, `record_cleaning`, `list_temperature_records`, and `list_cleaning_records` as thin calls into the services, with the result shapes from the design.
    - _Requirements: 8.1, 8.7, 11.1, 11.5, 11.6, 13.1, 13.2_

  - [x] 7.7 Implement the incident, status, correction, export, and audit tool handlers
    - Implement `list_incidents`, `record_corrective_action`, `close_incident`, `get_daily_status`, `get_missing_controls`, `correct_record`, `export_register`, and `get_audit_history` (cursor pagination, maximum page size 200).
    - _Requirements: 8.1, 14.4, 15.1, 15.3, 16.6, 16.8, 17.1, 18.2, 19.2_

  - [x] 7.8 Assemble the transport application
    - Create the ASGI app: stateless Streamable HTTP at `/mcp` (using the SDK or the fallback decided in task 1.1), the middleware chain, `/.well-known/oauth-protected-resource` (resource, authorization servers, scopes), `/health`, `/ready` (database reachable and `alembic_version` at head, 503 otherwise), `/metrics`, `/exports/{token}` (single use, user still active), and CORS restricted to `CORS_ALLOWED_ORIGINS`.
    - Run the startup role guard from task 4.1 and keep no session state between requests. Make no call to any other LLM API.
    - _Requirements: 5.2, 7.1, 7.2, 7.7, 23.7, 24.2, 24.3, 24.4, 24.5, 24.6, 24.7_

  - [ ]* 7.9 Write unit tests for the tool catalogue
    - Assert the registry holds exactly the 22 names once each, the read and write classification, the annotations, the scope counts (2, 3, 5, 4, 2, 1, 2, 1, 1, 1), and that no tool or description contains a numeric limit.
    - _Requirements: 6.2, 8.1, 8.2, 8.3, 8.8, 8.9, 9.11_

- [x] 8. Checkpoint - OAuth and MCP server
  - Ensure all tests pass, ask the user if questions arise.

- [x] 9. Phase 5: Legacy REST integration and removal of hardcoded thresholds
  - [x] 9.1 Give the REST API a tenant context
    - In `src/backend/main.py`, build `get_db` from the user in the existing JWT using `unit_of_work`, so REST runs as `haccp_app` under RLS.
    - Store the user's establishment id on records created through REST when the user belongs to exactly one establishment. Catch the `forbid_governed_mutation` error on legacy `PUT` and `DELETE` and return HTTP 409 for governed rows only.
    - Keep every existing endpoint path, request schema, and response schema.
    - _Requirements: 1.12, 2.5, 3.1, 3.2, 18.6_

  - [x] 9.2 Remove hardcoded thresholds from the REST path
    - In `main.py`, change the default-range branch to create a row with null limits, compute `is_within_limits` through `services.policy.evaluate_range` only for a confirmed category with both limits (otherwise `NULL`), remove numeric safe ranges from help text, add the `*_unconfirmed` fields to range responses, and add `POST /temperature-ranges/confirm` (Manager and Client_Admin, records user and time).
    - _Requirements: 9.5, 9.6, 9.9, 9.10, 14.5, 3.1_

  - [x] 9.3 Remove silent defaults from scripts and frontend
    - Remove or null the numeric default limits in `scripts/init.sql`, `scripts/setup-demo.sql`, `scripts/user_temperature_ranges_migration.sql`, `src/backend/init_temp_config.py`, and `create_demo_data.py` where they act as defaults for users, and show the confirmation status in the legacy frontend pages that display ranges. Leave the global `configuration` table untouched, since the MCP path never reads it.
    - _Requirements: 9.5, 9.6, 9.11, 3.5_

  - [x] 9.4 Add static check scripts
    - Add `scripts/check_no_shared_imports.sh` (fails on `import shared` or `from shared` in new packages) and `scripts/check_no_thresholds.py` (scans `remote_mcp/`, `services/`, tool descriptions, and `docs/chatgpt-instructions.md` for numeric limit patterns, allowing marked dictation examples), and add `make check-static` to the `Makefile`.
    - _Requirements: 9.11, 30.2_

  - [ ]* 9.5 Extend REST regression tests
    - Compare responses of existing endpoints with the baseline from task 1.4 after the migrations, including range responses (new fields added, no field removed) and legacy `PUT` and `DELETE` on legacy rows. Also assert that `src/backend/mcp_server.py` still lists its 11 tools with unchanged names and arguments, and that the remote server does not depend on it.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 9.10, 27.30_

- [x] 10. Phase 6: Acceptance suite T01-T24 and property tests
  - [x] 10.1 Build the acceptance harness
    - Create `tests/acceptance/` fixtures: tenants, establishments, users, and tokens issued by the real token service, an HTTP client against the ASGI app and real database, the threshold fixtures for a freezer, a fridge, and a vegetable fridge defined only in test fixtures, and the fault-injection controls from `services/uow.py`.
    - _Requirements: 27.2, 27.29_

  - [x] 10.2 Add the single acceptance command
    - Add `make acceptance` that applies the migrations to a fresh database, runs the T01 to T24 tests, the REST regression checks, and `pytest --cov=services --cov-fail-under=90`, and exits non-zero on any failure. Name each test with its identifier.
    - Run the tenant-isolation tests (T11 and Property 3) as a named group and fail the run if any of them fails.
    - _Requirements: 26.3, 26.4, 26.5, 26.6, 27.1, 27.27, 27.28, 27.30_

  - [x] 10.3 Write tests T01 to T06 (temperature compliance)
    - T01 freezer compliant, T02 freezer at the limit compliant, T03 freezer out of range creates an incident, T04 vegetable fridge compliant, T05 fridge at the limit compliant, T06 fridge above the limit non-compliant. Use the fixture thresholds.
    - _Requirements: 27.2, 27.3, 27.4, 27.5, 27.6, 27.7, 27.8_

  - [x] 10.4 Write tests T07, T08, and T21
    - T07 ambiguous equipment returns a confirmation request and creates no record, T08 a missing temperature creates no record, T21 an unknown measurement time leaves `measured_time` and `measured_at` empty with the warning.
    - _Requirements: 27.9, 27.10, 27.23_

  - [x] 10.5 Write tests T09, T10, and T24
    - T09 repeated request creates no duplicate, T10 database unavailable never returns `persisted: true`, T24 commit succeeded and response lost reconciles on retry. Cover the three T24 variants (response dropped after commit, `COMMIT` round trip fails, failure before `COMMIT`).
    - _Requirements: 27.11, 27.12, 27.26, 20.1, 20.4, 20.5, 20.6_

  - [x] 10.6 Write tests T11, T20, and T23
    - T11 another tenant is refused (including direct SQL as `haccp_app`), T20 a deletion attempt is refused (no delete tool, `delete_record` call refused, `UPDATE` and `DELETE` on governed rows fail), T23 expired, revoked, wrong-audience, and wrong-signature tokens are refused.
    - _Requirements: 27.13, 27.22, 27.25, 2.2, 18.5, 4.15_

  - [x] 10.7 Write tests T12, T13, and T19
    - T12 a correction keeps the original, T13 a threshold change preserves history and the stored policy versions of earlier records, T19 a declared corrective action updates the incident.
    - _Requirements: 27.14, 27.15, 27.21_

  - [x] 10.8 Write tests T14, T15, and T16
    - T14 a missing daily cleaning is flagged, T15 a closed restaurant respects the calendar, T16 a monthly CSV export matches a golden file and the stored rows exactly.
    - _Requirements: 27.16, 27.17, 27.18_

  - [x] 10.9 Write integration tests T17 and T18
    - T17 a fresh client with a new token and no shared state retrieves earlier data through `get_daily_status` and `list_temperature_records`. T18 data is still present after restarting the `mcp-server` and `postgres` containers.
    - _Requirements: 27.19, 27.20, 20.7_

  - [x] 10.10 Add the T22 manual-test entry
    - Add a test named with `T22` that is skipped with a message pointing to `docs/feasibility/android-gate.md` (step G6), so the suite lists all 24 identifiers while the result stays a manual record.
    - _Requirements: 27.1, 27.24, 28.4_

  - [ ]* 10.11 Write property test for migration data preservation and idempotence
    - **Property 1: Migration preserves data and is idempotent**
    - **Validates: Requirements 1.9, 1.10, 1.11**

  - [ ]* 10.12 Write property test for composite foreign keys
    - **Property 2: Composite foreign keys prevent cross-tenant references**
    - **Validates: Requirements 1.7**

  - [ ]* 10.13 Write property test for tenant isolation of every tool
    - **Property 3: Tenant isolation of every tool**
    - **Validates: Requirements 1.13, 2.1, 2.2, 2.6, 2.7, 2.8, 2.9**

  - [ ]* 10.14 Write property test for tenant context isolation between transactions
    - **Property 4: Tenant context does not leak between transactions**
    - **Validates: Requirements 2.5**

  - [ ]* 10.15 Write property test for scope and Role authorization
    - **Property 5: Authorization is the conjunction of scope and Role**
    - **Validates: Requirements 6.2, 6.3, 6.4, 6.7, 6.8, 6.9, 6.10, 10.6, 15.5**

  - [ ]* 10.16 Write property test for authorization code safety
    - **Property 6: Authorization code safety**
    - **Validates: Requirements 4.2, 4.5, 4.6, 4.7, 4.11**

  - [ ]* 10.17 Write property test for refresh rotation
    - **Property 7: Refresh rotation**
    - **Validates: Requirements 4.8, 4.9, 4.10**

  - [ ]* 10.18 Write property test for access token validation
    - **Property 8: Access token validation**
    - **Validates: Requirements 4.12, 4.13, 4.14, 4.15, 4.16, 23.9**

  - [ ]* 10.19 Write property test for schema validation
    - **Property 9: Schema validation rejects malformed arguments**
    - **Validates: Requirements 7.3, 7.4, 11.4**

  - [ ]* 10.20 Write property test for compliance evaluation
    - **Property 10: Compliance evaluation**
    - **Validates: Requirements 9.3, 11.3, 11.6, 11.8, 14.3, 22.3**

  - [ ]* 10.21 Write property test for no threshold, no verdict
    - **Property 11: No threshold, no verdict**
    - **Validates: Requirements 9.1, 9.2, 9.8**

  - [ ]* 10.22 Write property test for policy version history
    - **Property 12: Policy versions keep history**
    - **Validates: Requirements 9.4, 9.12**

  - [ ]* 10.23 Write property test for legacy default marking
    - **Property 13: Legacy default marking**
    - **Validates: Requirements 9.6, 9.7**

  - [ ]* 10.24 Write property test for atomic, truthful temperature calls
    - **Property 14: Temperature calls are atomic, truthful, and use the authenticated operator**
    - **Validates: Requirements 11.4, 11.7, 11.9, 11.10, 11.11, 11.13, 20.4, 20.5**

  - [ ]* 10.25 Write property test for equipment resolution
    - **Property 15: Equipment resolution never guesses**
    - **Validates: Requirements 10.5, 12.1, 12.2**

  - [ ]* 10.26 Write property test for incident creation
    - **Property 16: Non-conformity opens one linked incident atomically**
    - **Validates: Requirements 13.5, 14.2, 14.6**

  - [ ]* 10.27 Write property test for incident closure preconditions
    - **Property 17: Incident closure preconditions**
    - **Validates: Requirements 15.1, 15.2, 15.3, 15.4, 15.6**

  - [ ]* 10.28 Write property test for control status computation
    - **Property 18: Control status computation**
    - **Validates: Requirements 13.3, 16.1, 16.2, 16.3, 16.4, 16.5, 16.9**

  - [ ]* 10.29 Write property test for daily status consistency
    - **Property 19: Daily status is consistent with stored data**
    - **Validates: Requirements 16.6, 16.7, 16.8**

  - [ ]* 10.30 Write property test for export fidelity
    - **Property 20: Export fidelity**
    - **Validates: Requirements 17.1, 17.6, 17.7, 17.8**

  - [ ]* 10.31 Write property test for append-only corrections
    - **Property 21: Corrections append and never overwrite**
    - **Validates: Requirements 18.2, 18.3, 18.4**

  - [ ]* 10.32 Write property test for database immutability of governed rows
    - **Property 22: Governed rows are immutable in the database**
    - **Validates: Requirements 18.5, 18.6**

  - [ ]* 10.33 Write property test for audit completeness and hygiene
    - **Property 23: Audit completeness and hygiene**
    - **Validates: Requirements 19.1, 19.3, 19.4**

  - [ ]* 10.34 Write property test for audit chain tamper evidence
    - **Property 24: Audit chain tamper evidence**
    - **Validates: Requirements 19.5**

  - [ ]* 10.35 Write property test for idempotent replay
    - **Property 25: Idempotent replay**
    - **Validates: Requirements 20.1, 20.2, 20.3, 20.6**

  - [ ]* 10.36 Write property test for date and time semantics
    - **Property 26: Date and time semantics**
    - **Validates: Requirements 11.12, 21.1, 21.2, 21.3, 21.4, 21.5**

  - [ ]* 10.37 Write property test for the error contract
    - **Property 27: Error contract**
    - **Validates: Requirements 8.10, 22.1, 22.2**

  - [ ]* 10.38 Write property test that input is data
    - **Property 28: Input is data**
    - **Validates: Requirements 12.4, 23.2, 23.4**

  - [ ]* 10.39 Write property test for configuration round trip
    - **Property 29: Configuration round trip**
    - **Validates: Requirements 10.2, 10.3, 10.4**

  - [ ]* 10.40 Write property test for metric labels
    - **Property 30: Metrics carry no personal labels**
    - **Validates: Requirements 24.10**

  - [ ]* 10.41 Write static and structural checks
    - Add a migration lint test (rejects `DROP`, `RENAME`, `ALTER COLUMN ... TYPE`, and `SET NOT NULL` on existing objects, allowing only `SET DEFAULT NULL`), the RLS coverage test (RLS enabled and forced on every table with a tenant column, with an explicit allow-list), and tests that run the scripts from task 9.4.
    - _Requirements: 1.9, 2.3, 9.11, 30.2_

- [x] 11. Checkpoint - Acceptance suite
  - Run `make acceptance` and confirm T01 to T24 are listed, T22 is recorded as manual, and coverage is at least 90 percent.
  - Ensure all tests pass, ask the user if questions arise.

- [x] 12. Phase 7: Docker Compose, nginx, backup, and metrics
  - [x] 12.1 Build the container images
    - Add Dockerfiles or entrypoints for `mcp-server` and `auth` from the shared code base using `remote_mcp/requirements.txt`, one worker per container. Keep `src/backend/Dockerfile` working for `api`.
    - _Requirements: 24.2, 24.8_

  - [x] 12.2 Update Docker Compose
    - Define `nginx`, `mcp-server`, `auth`, `api`, `postgres` (private network, no published port), `backup`, a one-shot `migrate`, and `frontend` under `profiles: ["frontend"]`. Make `mcp-server`, `auth`, and `api` depend on `migrate` completing, and connect each service with its own database role.
    - `docker compose up` must start everything except the frontend, and `docker compose --profile frontend up` must also start the frontend with its previous behavior.
    - _Requirements: 24.8, 24.11, 24.12, 24.13, 2.4_

  - [x] 12.3 Add the nginx configuration
    - Redirect port 80 to HTTPS, terminate TLS with HSTS, route `/mcp` and protected-resource metadata to `mcp-server` (`proxy_buffering off`, 120 s read timeout), `/oauth`, `/login`, `/account`, and authorization-server metadata to `auth`, `/api` to `api`, and `/` to `frontend` when present.
    - Add `limit_req` on `/oauth/token`, `/oauth/authorize`, `/login`, and `/mcp`, a body size limit, the security headers on auth pages, and a 404 for `/metrics` on the public server block.
    - _Requirements: 7.6, 24.4, 23.5, 5.5_

  - [x] 12.4 Add PostgreSQL archiving and the backup service
    - Build a Postgres image with WAL-G, set `archive_mode=on`, `archive_command` with `wal-g wal-push`, and `archive_timeout=60`. Add the `backup` service scripts for the daily `wal-g backup-push`, `wal-g delete retain FULL ${BACKUP_RETENTION_FULL}`, encryption with `WALG_LIBSODIUM_KEY`, and off-host storage from `BACKUP_STORAGE_URL`.
    - Add a restore-drill script that restores into a scratch instance, runs `alembic current`, runs the read-only acceptance subset, and prints the elapsed time.
    - _Requirements: 25.1, 25.2, 25.3, 25.4, 25.5, 25.6, 25.7_

  - [x] 12.5 Add scheduled maintenance jobs
    - Add the owner-role job that deletes idempotency keys older than `IDEMPOTENCY_RETENTION_DAYS` and expired export files, and the audit anchor job that posts `(tenant, seq, hash)` to `AUDIT_ANCHOR_URL`, raises a metric on failure, and never blocks writes.
    - _Requirements: 19.6, 20.6, 17.5_

  - [x] 12.6 Add the Prometheus scrape example and the load test
    - Add a sample Prometheus scrape config that targets `mcp-server:8001/metrics` with the bearer token, and a load-test script that measures the 95th-percentile latency of tool calls (excluding `export_register`) against the 500 ms target.
    - _Requirements: 24.4, 24.9, 26.1, 26.8_

  - [ ]* 12.7 Write Compose smoke checks
    - Check that `docker compose up` omits the frontend and the profile adds it, that `/ready` returns 503 when the database is stopped and success when it is up, that `/metrics` returns 404 on the public port and 401 without the token internally, and that port 80 only redirects.
    - _Requirements: 24.5, 24.6, 24.12, 24.13, 7.6_

- [x] 13. Phase 8: Documentation
  - [x] 13.1 Write `docs/chatgpt-instructions.md` in French
    - Include the 19 imperative rules from Requirement 29.2, the first-use onboarding flow (name, operators, equipment, thresholds, zones, cleaning frequencies, opening days and hours, control frequencies, saved only after user validation), daily use with concise phone-friendly answers, the statement that the instructions are behavioral aids and guarantees stay server-side, the 22 tools with one example request each, and common errors with remedies (expired sign-in, missing scope, MISSING_CONFIGURATION).
    - Include the scripted ambiguity cases: "Congélateur moins quatre", "Congélateur quatre", "le frigo est à deux", "les frigos sont bons", "comme hier", a range such as "entre moins 18 et moins 20", and "oublié de relever hier".
    - Use placeholders such as `<seuil>` and present no numeric limit as a rule. Mark dictation examples as examples.
    - _Requirements: 9.11, 12.5, 12.6, 12.7, 12.8, 12.9, 12.10, 29.1, 29.2, 29.3, 29.4, 29.5, 29.6, 29.9_

  - [x] 13.2 Write `docs/architecture.md`
    - Describe topology, services, code layout, the tenant context and RLS design, the OAuth flow, the idempotency and PERSISTENCE_UNKNOWN reconciliation, hash chaining and external anchoring as tamper evidence and not absolute tamper-proofing, and the legacy stdio server staying unchanged.
    - _Requirements: 19.7, 24.1, 24.2, 24.8, 29.10_

  - [x] 13.3 Write `docs/mcp-tools.md`
    - Document each of the 22 tools: scope, Roles, read or write, input, output, error codes, and idempotency behavior. Document the schema-error exception, the `details.reason` values, and the bearer-capability risk of export download URLs.
    - _Requirements: 8.1, 8.4, 8.6, 22.1, 29.10_

  - [x] 13.4 Write `docs/chatgpt-setup.md`
    - Describe how to add the connector, sign in, approve scopes, and revoke access. Add an Android section that states only what the feasibility gate has confirmed, and say clearly that Android compatibility is not claimed until the gate passes.
    - _Requirements: 28.7, 28.8, 29.7, 29.8, 29.10_

  - [x] 13.5 Write `docs/deployment.md`
    - Cover deployment steps, role provisioning, secrets handling and rotation of anything found in task 1.3, the monthly restore drill, RPO and RTO, the sizing note (1,000 restaurants, 20 operations a day, about 7.3 million operations and about 15 GB a year), the minimum size (2 to 4 vCPU, 8 GB, to be validated by load tests), the idempotency retention window, and the availability target.
    - _Requirements: 25.6, 26.2, 26.7, 26.8, 29.10_

  - [x] 13.6 Write `.env.example`
    - Document every new variable with a comment: `PUBLIC_BASE_URL`, `DATABASE_URL_APP`, `DATABASE_URL_AUTH`, `DATABASE_URL_OWNER`, `OAUTH_SIGNING_KEYS`, `OAUTH_ACCESS_TOKEN_TTL_SECONDS`, `OAUTH_REFRESH_TOKEN_TTL_DAYS`, `OAUTH_AUTH_CODE_TTL_SECONDS`, `OAUTH_PREREGISTERED_CLIENTS`, `OAUTH_DCR_ENABLED`, `MCP_RATE_LIMIT_PER_MINUTE`, `LOGIN_MAX_FAILURES_PER_ACCOUNT`, `LOGIN_MAX_FAILURES_PER_IP`, `CORS_ALLOWED_ORIGINS`, `METRICS_TOKEN`, `AUDIT_HASH_CHAIN`, `AUDIT_ANCHOR_URL`, `EXPORT_INLINE_MAX_BYTES`, `IDEMPOTENCY_RETENTION_DAYS`, `ENVIRONMENT`, and the `BACKUP_*` and WAL-G variables. Use placeholders only, no real secret.
    - _Requirements: 24.14, 23.8_

  - [x] 13.7 Update the README
    - Add an overview of the remote MCP service, links to the five documents, the `make acceptance` command, the Compose profile for the legacy frontend, the `shared` submodule dependency (URL, pinned commit, not audited), and the statement that regulatory compliance must be validated independently of technical compliance.
    - _Requirements: 29.10, 29.11, 30.1, 27.28_

  - [ ]* 13.8 Write documentation checks
    - Test that `docs/chatgpt-instructions.md` contains the 19 rules, the 22 tool examples, and the scripted ambiguity cases, and that all five documents and `.env.example` exist.
    - _Requirements: 12.5, 12.6, 12.7, 12.8, 12.9, 12.10, 29.2, 29.6, 29.10_

- [ ] 14. Phase 9: Android feasibility gate (manual, blocks product validation only)
  - [x] 14.1 Create the gate record
    - Create `docs/feasibility/android-gate.md` with steps G1 to G7, the evidence column for each, and fields for date, app version, device and OS version, connector mode, ChatGPT plan, and outcome. State that the gate does not block MCP server development.
    - _Requirements: 28.1, 28.2, 28.3, 28.4, 28.5, 28.6, 28.7, 28.10_

  - [~] 14.2 Run the gate against a deployed HTTPS instance (manual, run by a person)
    - Perform G1 to G7 on ChatGPT Web and a real Android device, including one read tool, one write tool with the row found in the database, and dictation followed by send (T22). Record each outcome, and record the failing check and cause for any failure.
    - Do not report the product as validated or claim Android compatibility until a real end-to-end write has passed on Android or the user accepts the limitation in writing.
    - _Requirements: 28.1, 28.3, 28.4, 28.8, 28.9, 28.10, 27.24_

  - [~] 14.3 Apply the gate result
    - Set the default registration mode (`OAUTH_DCR_ENABLED` and `OAUTH_PREREGISTERED_CLIENTS` guidance in `.env.example`), record the ChatGPT redirect URI in the gate file, and update the Android section of `docs/chatgpt-setup.md` with the confirmed steps only.
    - _Requirements: 5.4, 28.9, 29.8_

- [~] 15. Final checkpoint - Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for a faster MVP. Required tests are the REST baseline (1.4), the acceptance harness and the T01 to T24 tests (10.1 to 10.10), because Requirement 27 makes the acceptance suite a deliverable. Property tests, unit tests, static checks, smoke checks, and documentation checks are optional.
- Property tests are grouped in phase 6 as requested in the phase plan. Each property has its own sub-task and should live in its own file under `tests/property/` so tasks can run in parallel.
- Task 1.4 must run before any schema change, because the REST baseline cannot be captured afterward.
- Task 14.2 is a manual task for a person with a real Android device and a deployed instance. It blocks product validation, not development, and no agent should mark it complete without the recorded evidence.
- Open requirement-wording items from the design (schema errors outside the ten codes, `details.reason` values, `equipment_name` as an addition to Requirement 11.1) are implemented as the design describes.
- Each task references specific requirements for traceability.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3"] },
    { "id": 1, "tasks": ["1.4", "2.1"] },
    { "id": 2, "tasks": ["2.2", "2.3", "2.5"] },
    { "id": 3, "tasks": ["2.4", "2.6"] },
    { "id": 4, "tasks": ["2.7", "2.8"] },
    { "id": 5, "tasks": ["2.9", "4.1", "6.1", "7.1"] },
    { "id": 6, "tasks": ["4.2", "4.3", "4.4", "4.5", "6.2", "7.2"] },
    { "id": 7, "tasks": ["4.6", "4.9", "6.3"] },
    { "id": 8, "tasks": ["4.7", "4.8", "4.11", "6.4"] },
    { "id": 9, "tasks": ["4.10", "4.12", "4.13", "6.5", "7.3", "9.1", "9.3"] },
    { "id": 10, "tasks": ["7.4", "9.2"] },
    { "id": 11, "tasks": ["7.5", "7.6", "7.7", "9.5"] },
    { "id": 12, "tasks": ["7.8", "7.9"] },
    { "id": 13, "tasks": ["9.4", "10.1", "12.1", "12.5", "13.1"] },
    {
      "id": 14,
      "tasks": [
        "10.2", "10.3", "10.4", "10.5", "10.6", "10.7", "10.8", "10.10",
        "10.11", "10.12", "10.13", "10.14", "10.15", "10.16", "10.17", "10.18",
        "10.19", "10.20", "10.21", "10.22", "10.23", "10.24", "10.25", "10.26",
        "10.27", "10.28", "10.29", "10.30", "10.31", "10.32", "10.33", "10.34",
        "10.35", "10.36", "10.37", "10.38", "10.39", "10.40", "10.41",
        "12.2", "12.3", "12.4", "12.6", "13.2", "13.3", "13.4", "14.1"
      ]
    },
    { "id": 15, "tasks": ["10.9", "12.7", "13.5", "13.6"] },
    { "id": 16, "tasks": ["13.7", "14.2"] },
    { "id": 17, "tasks": ["13.8", "14.3"] }
  ]
}
```
