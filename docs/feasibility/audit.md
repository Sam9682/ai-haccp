# Repository audit (task 1.3)

Scope: facts the later tasks depend on. No secret values are copied into this file. Line numbers refer to the repository state when the audit was done.

## 1. Committed secrets

### `.env.prod` is tracked by git

- `.gitignore` lists `.env.prod`, but `git ls-files` shows the file is tracked, so the ignore rule has no effect. Five commits touch it, so its values are in history.
- Variables in the file. Rotate every one that held a real value:

| Variable | Action |
|----------|--------|
| `JWT_SECRET` | Rotate. It signs all legacy JWTs (HS256). |
| `POSTGRES_PASSWORD` | Rotate. |
| `POSTGRES_USER` | Treat as exposed. Replace with the new roles from task 2.2. |
| `POSTGRES_DB` | Exposed, low risk. |
| `DATABASE_URL` | Rotate. The URL embeds credentials. |
| `DOMAIN`, `SSL_EMAIL`, `AWS_REGION` | Not secret. |

- My check could not tell placeholders from real values for `JWT_SECRET` and `POSTGRES_PASSWORD` (a pattern match flagged them as placeholder-like). Treat all as real until the owner confirms.
- Remediation (outside this spec's code tasks, needs a decision from the owner): `git rm --cached .env.prod`, rotate values, and decide whether to rewrite history. Task 12 must read secrets from the environment or a secret store.
- `.env.example` is tracked and holds placeholders only.

### Hardcoded credentials and weak defaults in source

| Location | Issue |
|----------|-------|
| `src/backend/main.py` (line 52) | `JWT_SECRET` falls back to a literal default when the variable is unset. |
| `src/backend/main.py` `ensure_admin_user` | Creates `admin@ai-automorph.com` with an unsalted SHA-256 hash of a trivial password. |
| `src/backend/database.py` (lines 38-80) | Same demo admin, created through string-interpolated SQL. |
| `src/backend/create_demo_user.py`, `create_demo_data.py` | Same demo admin. `create_demo_user.py` also resets the password on every run. |
| `scripts/setup-demo.sql` | Demo admin with a bcrypt hash (line 10). |
| `scripts/deploy-https.sh`, `Makefile` (line 67), `README.md`, `docs/*.md`, `src/frontend/src/translations/translations.js`, `pages/Login.js`, `pages/Help.js` | Print or display the demo credentials. |
| `docker-compose.yml` (line 13) | `SECRET_KEY` default `change-this-in-production`. |
| `src/backend/main.py` `options_handler` | Answers CORS preflight with `Access-Control-Allow-Origin: *` together with `Allow-Credentials: true`. Design requires `CORS_ALLOWED_ORIGINS` for the new services; the legacy API is unchanged by this feature. |
| `src/backend/main.py` `POST /organizations`, `POST /users` | No authentication dependency. Out of scope, noted for the owner. |
| `src/frontend/src/pages/Login.js` | `console.log` prints the email and password on submit. |

Legacy password verification accepts bcrypt and unsalted SHA-256 (see `docs/feasibility/spike-sso-hook.md`). The new OAuth login must reuse the same check without issuing the legacy JWT.

## 2. Hardcoded temperature limits

Requirement 9.5 and 9.11 apply. "Action" says which task deals with each place. "Left" means the place is outside the MCP path and the task list does not change it.

### Backend

| File | Content | Action |
|------|---------|--------|
| `src/backend/models.py` (lines 190-195) | `UserTemperatureRange` Python defaults 0.0/4.0, -25.0/-18.0, 15.0/25.0 | Remove defaults (2.8) |
| `src/backend/schemas.py` (lines 243-248) | `UserTemperatureRangeCreate` repeats the same defaults | Default `None` (2.8) |
| `src/backend/main.py` `get_temperature_ranges` (around line 791) | Creates a default-range row when none exists | Null limits (9.2) |
| `src/backend/main.py` `/help` (line 588) | Help text quotes "0-4°C (fridge), -18 to -15°C (freezer)" | Remove numbers (9.2) |
| `src/backend/mcp_server.py` `_check_temperature_limits` (lines 483-486) | Legacy stdio server accepts 0 to 4 or -18 to -15 for any location | Left. Req 3.3 keeps the legacy server unchanged. The remote server must not import it. |
| `src/backend/database.py` (lines 49-52) | Demo products with `storage_temp_min/max` (0/4, -18/-15) inserted by raw SQL | 9.3 (demo data) |
| `src/backend/create_demo_data.py` (lines 63-82) | Demo products with 0.0/4.0. Temperature generator centred on -18 and 2 to 4 | 9.3 |
| `src/backend/init_temp_config.py` (lines 30-35) | Fallback dict: refrigerated -18/4, frozen -25/-18, ambient 15/25 | 9.3. Note the refrigerated minimum (-18) differs from the model default (0.0). |
| `src/backend/schemas.py` product schemas | `storage_temp_min/max` are optional, no defaults | None (user-supplied per product) |
| `src/backend/models.py` `Product`, `CriticalControlPoint` | Per-product and per-CCP limit columns, nullable, no defaults | None |

`TemperatureLog.is_within_limits` is stored by the client. `POST /temperature-logs` (main.py lines 264-284) copies the client value and computes nothing. The legacy stdio server computes it with the fixed ranges above.

### SQL scripts

| File | Content | Action |
|------|---------|--------|
| `scripts/init.sql` (lines 222-226) | `configuration` seed: `max_temperature_fridge` 4.0, `min_temperature_fridge` 0.0, `max_temperature_freezer` -15.0, `min_temperature_freezer` -18.0, `temperature_alert_threshold` 5.0 | Left. The table is global and the MCP path never reads it (design). |
| `scripts/user_temperature_ranges_migration.sql` (lines 8-13) | SQL `DEFAULT` clauses 0.0/4.0, -25.0/-18.0, 15.0/25.0 on `user_temperature_ranges`. This is the only place a SQL-level default exists in the repository, so the optional `SET DEFAULT NULL` in revision 0004 is needed for databases created from this script. | 9.3, 2.5 |
| `scripts/setup-demo.sql` | Demo products 0/4, 18/25, -18/-15. Sample logs with `is_within_limits` set by hand. Incident text mentions 4°C. | 9.3 |
| `scripts/init.sql` `products`, `critical_control_points` | Limit columns without defaults | None |

### Frontend

| File | Content | Action |
|------|---------|--------|
| `src/frontend/src/pages/TemperatureLogs.js` (lines 36-45) | Initial state min -18, max 4 and the six range values | 9.3 |
| `src/frontend/src/pages/TemperatureLogs.js` (line 228) | Banner "safe temperature range" built from the state above | 9.3 |
| `src/frontend/src/pages/AIChat.js` (line 98) | `temperature >= -18 && temperature <= 4` decides the status shown, for every location | 9.3 |
| `src/frontend/src/pages/Help.js` (lines 303-321) | Table: refrigerated 0 to 4, frozen -18 or below, hot holding 60 or above, danger zone 4 to 60 | 9.3 |
| `src/frontend/src/pages/Configuration.js` (lines 108-130) | Displays the six ranges, `N/A` when missing | Add confirmation status (9.3) |
| `src/frontend/src/translations/translations.js` | Labels only (`minStorageTemp`, `maxStorageTemp`). No numeric limits. | None |
| `src/frontend/src/pages/Products.js`, `MaterialReception.js` | Form fields and display only | None |

### Documentation and examples

Numeric ranges appear as rules in `docs/USER_GUIDE.md` (lines 37-40 and 405), `docs/TROUBLESHOOTING.md` (lines 51-53), and `docs/README_MCP.md` (lines 131 and 135). `README.md`, `docs/QUICK_START.md`, `docs/README_INTERFACES.md`, and `docs/ARCHITECTURE_GUIDE.md` use -18 as an example value to log. These files are outside the `check_no_thresholds.py` scan list in task 9.4, which covers `remote_mcp/`, `services/`, and `docs/chatgpt-instructions.md`. Task 13 should decide whether to edit the legacy guides.

## 3. DDL sources

Three independent sources define the schema, and none matches the others exactly.

1. `scripts/init.sql`. Plain `CREATE TABLE` without `IF NOT EXISTS`. Covers organizations, users, usage_logs, hazard_categories, products, suppliers, critical_control_points, temperature_logs, cleaning_records, supplier_deliveries, batch_tracking, incidents, audits, configuration, cleaning_plans, room_cleanings, material_receptions. `docker-compose.yml` does not mount it, and the committed compose file has no `postgres` service (see section 7).
2. SQLAlchemy models. `Base.metadata.create_all` runs in `src/backend/database.py` (lines 23 and 32) at startup. It also creates `user_temperature_ranges`, which `init.sql` lacks.
3. Ad hoc scripts. `scripts/user_temperature_ranges_migration.sql` (creates `user_temperature_ranges`), `scripts/apply_user_isolation.sh`, `scripts/setup-demo.sql`, and raw SQL inside `database.py`.

Other findings relevant to migrations:

- `alembic` is listed in `src/backend/requirements.txt` but there is no `alembic.ini`, `env.py`, or revision anywhere.
- `docker-compose.yml` sets `DATABASE_URL: sqlite:///./data/ai_haccp.db` for the `backend` service. `database.py` also defaults to SQLite. The `Makefile` and `.env.prod` assume PostgreSQL (`psql -U postgres -d ai_haccp`). Which database the deployed instance uses must be confirmed before task 2.1. The RLS design requires PostgreSQL, and the compose file in task 12 must add it.
- Raw SQL in `database.py` builds statements with f-strings from constants (no user input).

## 4. Existing tests

- There is no pytest suite. No `tests/` directory, `conftest.py`, `pytest.ini`, or `test_*.py` exists outside `scripts/` and `node_modules`.
- `Makefile` target `test` runs `docker-compose exec api python -m pytest`. It currently finds nothing to run.
- `scripts/test_auth.py`, `scripts/test_login.py`, and `scripts/test_sso_integration.py` are manual scripts. They call a running server with `requests`, and the SSO scripts also need the external SSO provider. They are not isolated or repeatable, and cannot serve as the regression baseline.
- The frontend declares `react-scripts test` and Testing Library dependencies, but no test files exist.
- Consequence for Requirement 3.5: "existing automated backend tests" is an empty set today. Task 1.4 must create the baseline (`tests/regression/`) and record that the starting count is zero.

## 5. Legacy `PUT` and `DELETE` endpoints that touch record tables

All endpoints are in `src/backend/main.py`. Both are scoped to the user's `organization_id`.

| Endpoint | Table | Behavior | Impact |
|----------|-------|----------|--------|
| `PUT /temperature-logs/{log_id}` | `temperature_logs` | Overwrites every field from `TemperatureLogCreate` (no history) | Must return HTTP 409 for governed rows (9.1). Legacy rows stay editable (Req 3.1). |
| `DELETE /temperature-logs/{log_id}` | `temperature_logs` | Hard delete | Same as above. |

Other mutating endpoints that matter:

| Endpoint | Table | Note |
|----------|-------|------|
| `PUT /temperature-ranges` | `user_temperature_ranges` | Upsert of the six limits. Needs confirmation handling (9.2). |
| `PUT /configuration/{param_id}` | `configuration` | Admin only, global table, left as is. |
| `PATCH /products/{product_id}` | `products` | Not a record table. |
| `PATCH /material-receptions/{reception_id}` | `material_receptions` | Receipt record edited in place. Not covered by the governed-row trigger because the feature does not govern this table. Noted for the owner. |

No `PUT`, `PATCH`, or `DELETE` exists for `cleaning_records`, `incidents`, `room_cleanings`, or `batch_tracking`. Those tables only have `POST` and `GET`. The stdio server in `src/backend/mcp_server.py` also has no update or delete tool.

Two further observations:

- `GET /temperature-logs` caps the list at 100 rows with no filters.
- `POST /temperature-logs` stores no establishment, policy version, or `recorded_at`. Tasks 2.4 and 9.1 add these.

## 6. The `shared` submodule

| Item | Value |
|------|-------|
| Path | `shared` |
| URL (`.gitmodules`) | `https://github.com/Sam9682/ai-swautomorph--shared.git` |
| Pinned commit (`git ls-files -s shared`, mode 160000) | `a93854110a14212ac294b12e3abe5d46391fdee5` |
| Checked out in this workspace | No, the directory is empty |
| Audit status | Not audited |

The contents have not been reviewed. This feature does not depend on them. New packages (`remote_mcp/`, `oauth/`, `services/`) must not import from `shared`, and `scripts/check_no_shared_imports.sh` (task 9.4) enforces this. Anyone who adopts `shared` later must audit that commit first.

## 7. Other findings

- `src/mcp_server.py` (top level) and `src/backend/mcp_server.py` are two separate stdio servers. The backend one has 11 tools and pins `mcp==1.0.0`, which predates Streamable HTTP.
- `docker-compose.yml` defines the services `backend`, `frontend`, and `nginx`, and the volumes `uploads` and `data`. It has no `postgres` service. `Makefile` targets (`logs-db`, `shell-db`, `backup`, `restore`, `setup`, `test`) refer to services named `postgres` and `api`, which do not exist in the committed file. Task 12 must add PostgreSQL and rename or map services.
