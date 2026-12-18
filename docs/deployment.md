# Deployment guide

This guide covers deploying the AI-HACCP remote MCP stack with Docker Compose: services, secrets, database roles, backups, the monthly restore drill, and the service targets. See `docs/architecture.md` for the design and `.env.example` for every variable.

## Services

`docker compose up` starts these services. `docker compose --profile frontend up` also starts the legacy React frontend, unchanged.

| Service | Role | Network | Published port |
|---------|------|---------|----------------|
| `nginx` | Public HTTPS edge. Port 80 only redirects to HTTPS. | `haccp-network` | `HTTP_REDIRECT_PORT` (default 80) to 80, `HTTPS_PORT` (default 9000) to 443 |
| `mcp-server` | Remote MCP server (`/mcp`, `/health`, `/ready`, `/metrics`), internal port 8001. Connects as `haccp_app`. | `haccp-network`, `db-network` | None |
| `auth` | OAuth 2.1 authorization server and login pages. Connects as `haccp_auth`. | `haccp-network`, `db-network` | None |
| `api` | Legacy REST API (gunicorn). Connects as `haccp_app`. Previously named `backend`. | `haccp-network`, `db-network` | None |
| `postgres` | PostgreSQL 16 with WAL-G, WAL archiving on. | `db-network`, `backup-egress` | None |
| `migrate` | One-shot job: provisions roles, then `alembic upgrade head` as `haccp_owner`. | `db-network` | None |
| `backup` | Daily WAL-G base backup, retention, and the restore drill. Mounts `pgdata` read-only. | `db-network`, `backup-egress` | None |
| `frontend` | Legacy React frontend. Only with `--profile frontend`. | `haccp-network` | `HTTP_PORT2` (default 9002) |

Notes:

- **The `api` service listens on port 9001** inside the network, and nginx reaches it as `api:9001`. The service was called `backend` before this feature. Update any local scripts, monitoring, or proxy rules that still use the old name.
- `db-network` is `internal: true`, so `postgres` is not reachable from outside. `backup-egress` gives `postgres` (for `wal-push`) and `backup` outbound-only access to the backup storage.
- `/metrics` returns 404 on the public nginx server block and requires `Authorization: Bearer <METRICS_TOKEN>` on the internal network. A Prometheus example is in `monitoring/prometheus.example.yml`.
- `mcp-server` is stateless. You can run several replicas behind nginx. When you scale, scrape every replica.

## Deployment steps

1. Prepare the host: Docker with Compose v2, a DNS name for `PUBLIC_BASE_URL`, and a TLS certificate and key in `./ssl/` (nginx mounts it read-only). `scripts/generate-ssl.sh` creates a self-signed pair for tests only.
2. Create the environment file from `.env.example`. Fill in secrets from a secret store or the shell environment. Do not commit the file.
3. Generate the secrets listed under "Secrets" below.
4. Create the off-host backup bucket and credentials, and set the `BACKUP_*` and `WALG_LIBSODIUM_KEY` variables. Compose refuses to start without `BACKUP_STORAGE_URL` and `WALG_LIBSODIUM_KEY`.
5. Build and start: `docker compose build && docker compose up -d`. Add `--profile frontend` if you need the legacy frontend.
6. Check that `migrate` finished (`docker compose ps -a migrate` shows exit code 0), then check `https://<PUBLIC_BASE_URL host>/.well-known/oauth-protected-resource` and `/ready`.
7. Confirm the first backup: `docker compose logs backup` must show `done`. The backup service takes a base backup at start when the storage holds none.
8. Run the restore drill once before going live (see below), then monthly.

### Required variables

Compose uses `:?` checks, so a missing required variable stops `docker compose up` with a message.

| Variable | Used by | Purpose |
|----------|---------|---------|
| `POSTGRES_ADMIN_PASSWORD` (`POSTGRES_ADMIN_USER`, default `haccp_admin`) | postgres, backup | Bootstrap administrator. No application service uses it. |
| `HACCP_OWNER_PASSWORD`, `HACCP_APP_PASSWORD`, `HACCP_AUTH_PASSWORD` | postgres, migrate, services | Passwords of the three database roles. |
| `PUBLIC_BASE_URL` | mcp-server, auth | Public HTTPS base URL (port 443). OAuth endpoint URLs derive from it. |
| `OAUTH_ISSUER`, `MCP_PUBLIC_RESOURCE_URL`, `MCP_RESOURCE_METADATA_URL`, `OAUTH_TOKEN_AUDIENCE` | mcp-server, auth | Optional public identifiers behind a path-prefixed proxy; default from `PUBLIC_BASE_URL`. See `docs/MCP_ENDPOINT_FIX.md`. |
| `OAUTH_SIGNING_KEYS` | mcp-server, auth | PEM signing keys. The first signs, all verify. |
| `OAUTH_COOKIE_SECRET` | auth | Secret for login session cookies. |
| `METRICS_TOKEN` | mcp-server | Bearer token for `/metrics`. |
| `BACKUP_STORAGE_URL` | postgres, backup | Off-host S3-compatible location, for example `s3://bucket/haccp`. |
| `WALG_LIBSODIUM_KEY` | postgres, backup | 64 hex characters (32 bytes). Encrypts archives and base backups. |
| `JWT_SECRET` | api | Legacy REST API signing secret. |

Optional variables (token lifetimes, rate limits, CORS origins, login throttling, audit anchoring, export size, idempotency retention) are listed with their defaults in `.env.example`.

### Backup variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `BACKUP_STORAGE_URL` | none, required | Becomes `WALG_S3_PREFIX`. Must be off-host. |
| `WALG_LIBSODIUM_KEY` | none, required | Encryption key, 64 hex characters. Compose sets `WALG_LIBSODIUM_KEY_TRANSFORM=hex`. |
| `BACKUP_ACCESS_KEY_ID`, `BACKUP_SECRET_ACCESS_KEY` | empty | S3 credentials (`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` for WAL-G). |
| `BACKUP_ENDPOINT` | empty | Endpoint URL for non-AWS S3-compatible storage. |
| `BACKUP_REGION` | `us-east-1` | Region. |
| `BACKUP_S3_FORCE_PATH_STYLE` | `false` | Set `true` for MinIO and similar. |
| `BACKUP_RETENTION_FULL` | `7` | Number of full backups kept. The scheduler runs `wal-g delete retain FULL <n>` after each backup. Must be a positive integer. |
| `BACKUP_HOUR_UTC` | `02` | Hour (0 to 23, UTC) of the daily full backup. |
| `BACKUP_RETRY_SECONDS` | `900` | Wait before retrying a failed backup. |

Store `WALG_LIBSODIUM_KEY` outside the backup bucket and outside the host. A backup cannot be decrypted without it. Back it up separately (for example in a password manager or a secret store with its own recovery path).

## Database roles

Three roles are used, none of them a superuser:

| Role | Used by | Notes |
|------|---------|-------|
| `haccp_owner` | `migrate`, maintenance jobs | Owns the tables and runs Alembic. |
| `haccp_app` | `mcp-server`, `api` | No `BYPASSRLS`. Owns nothing. Row-level security applies. |
| `haccp_auth` | `auth` | No `BYPASSRLS`. Owns nothing. |

### New database

On the first start of an empty `pgdata` volume, `scripts/db/initdb-roles.sh` runs inside `postgres` as the bootstrap administrator. It runs `scripts/db/provision_roles.sql` and then makes `haccp_owner` the owner of the database. Nothing else is needed.

### Existing database (provisioning roles on existing DBs)

The init script only runs on an empty data directory. If `pgdata` already holds a database, the roles do not exist yet. Provision them by hand with an account that may create roles, then let `migrate` run:

```bash
export HACCP_APP_PASSWORD=... HACCP_AUTH_PASSWORD=... HACCP_OWNER_PASSWORD=...
psql -X -v ON_ERROR_STOP=1 -f scripts/db/provision_roles.sql "postgresql://<admin>@<host>:5432/<db>"
```

Or run `scripts/db/migrate.sh` with `PROVISION_DATABASE_URL` set to that administrator URL and `DATABASE_URL_OWNER` set to the owner URL. The script is idempotent. It reapplies role attributes and passwords on every run, so rotating a role password means changing the variable and running it again.

Then transfer ownership of the existing objects to `haccp_owner` if they belong to another role, for example:

```sql
ALTER DATABASE "<db>" OWNER TO haccp_owner;
REASSIGN OWNED BY <old_owner> TO haccp_owner;
```

Keep `log_statement` at `none` or `mod`. With `all` or `ddl`, password literals can appear in the server log.

### Existing `pgdata` volume: collation and image caveat

The `postgres` service now builds from `postgres:16-bookworm` (Debian, glibc) with WAL-G. If you reuse a `pgdata` volume that was initialized by another image, check before starting:

- **Major version.** PostgreSQL 16 cannot open a data directory from another major version. Dump and restore, or use `pg_upgrade`.
- **Collation.** A volume created by an Alpine-based image (musl) or a different glibc version can sort text differently. Starting it on this image can leave text indexes inconsistent, which gives wrong query results and missed unique-constraint checks without any error. Before the cutover, run `SELECT datname, datcollate, datctype FROM pg_database;` and compare with the new image. Then either `REINDEX DATABASE <db>;` (after taking a backup) or, safer, take a `pg_dump` from the old instance and restore it into a fresh volume.
- **Archive start.** WAL archiving begins when the new `postgres` starts. Take a base backup (the `backup` service does this at start) before relying on point-in-time recovery.

Always back up the old volume (`pg_dump` or a volume copy) before the first start on the new image.

## WAL-G binary: unverified asset

`docker/postgres/Dockerfile` downloads a pinned WAL-G release (`WALG_VERSION=v3.0.5`, asset `wal-g-pg-ubuntu-22.04-amd64`) on a Debian bookworm base. **This asset name and its compatibility with bookworm have not been verified by a build in this environment.** `WALG_SHA256` is empty by default, so the download is not checked against a hash.

Before production:

1. Run `docker compose build postgres backup` and confirm that `wal-g --version` succeeds (the Dockerfile runs it as its last step).
2. Check that the release page of the pinned version lists the asset. If not, set `WALG_ASSET` and `WALG_VERSION` build arguments to an existing one, or build WAL-G from source.
3. Set `WALG_SHA256` to the SHA-256 of the `.tar.gz` archive taken from a source you trust.
4. Confirm that WAL files reach the bucket: `docker compose exec postgres wal-g wal-verify integrity` (or check the bucket after `SELECT pg_switch_wal();`).

Do not call the backup configuration production ready until the restore drill has passed with this image.

## Secrets handling and rotation

Secrets come from environment variables or a secret store. They are never in the repository, in images, or in logs (Req 23.8).

`docs/feasibility/audit.md` (task 1.3) found that `.env.prod` is tracked by git, with five commits in history, and that several files hold weak defaults and demo credentials. Before the first release:

1. Remove the file from the index: `git rm --cached .env.prod`. Keep it ignored through `.gitignore`. Deciding whether to rewrite history is the owner's decision. Without a rewrite, treat every value in history as exposed.
2. Rotate every real value that file held: `JWT_SECRET` (it signs all legacy JWTs, so rotating it signs out legacy sessions), `POSTGRES_PASSWORD`, the credentials inside `DATABASE_URL`, and treat `POSTGRES_USER` and `POSTGRES_DB` as exposed. The audit could not tell placeholders from real values, so treat all as real until the owner confirms.
3. Change or remove the demo administrator `admin@ai-automorph.com` and its trivial password in every environment that ever ran `create_demo_user.py`, `create_demo_data.py`, `scripts/setup-demo.sql`, or the legacy `ensure_admin_user`.
4. Set `SECRET_KEY` and `JWT_SECRET` explicitly. The Compose default `change-this-in-production` for `SECRET_KEY` is not acceptable in production.

Rotation of the secrets of this stack:

| Secret | How to rotate |
|--------|---------------|
| Database role passwords | Change `HACCP_*_PASSWORD`, run `scripts/db/migrate.sh` (or restart `migrate`) to reapply the role passwords, then restart `mcp-server`, `auth`, `api`. |
| `OAUTH_SIGNING_KEYS` | Add the new key first (so it verifies), promote it to the signing position, and remove the old key after the maximum access token lifetime. Refresh tokens are opaque and stay valid. |
| `OAUTH_COOKIE_SECRET` | Replace and restart `auth`. Users in the middle of a login must restart it. |
| `METRICS_TOKEN` | Replace in the environment and in the Prometheus token file, then restart `mcp-server`. |
| `WALG_LIBSODIUM_KEY` | Backups already written need the old key. Keep the old key until the last backup that used it has left retention, and take a new full backup right after changing the key. |
| Backup storage credentials | Issue new credentials, update `BACKUP_ACCESS_KEY_ID` and `BACKUP_SECRET_ACCESS_KEY`, recreate `postgres` and `backup`, then check that `wal-push` still succeeds. |

## Backup and recovery

- **Full backup:** the `backup` service runs `wal-g backup-push` daily at `BACKUP_HOUR_UTC`, and once at start when the storage holds none. After each backup it runs `wal-g delete retain FULL ${BACKUP_RETENTION_FULL}`. A failed run is retried after `BACKUP_RETRY_SECONDS`.
- **Continuous WAL archiving:** `postgres` runs with `archive_mode=on`, `archive_command=wal-g wal-push "%p"` and `archive_timeout=60`.
- **Encryption and location:** WAL-G encrypts archives and base backups with `WALG_LIBSODIUM_KEY` and writes them to the off-host bucket at `BACKUP_STORAGE_URL`.
- **RPO (Req 25.3): 5 minutes or less.** `archive_timeout=60` forces a WAL segment switch every minute, so the loss window is about one minute plus archive latency. This holds only while archiving works. Alert on archive failures (`pg_stat_archiver.failed_count`, `docker compose logs postgres`).
- **RTO (Req 25.4): 2 hours or less.** The only evidence for it is the elapsed time of the restore drill. Record it every month.

### Monthly restore drill (Req 25.6)

Run the drill once a month, and after any change to the backup image, the key, or the storage. The drill restores into a scratch instance on the backup container's local disk. It never writes to the production database or to the archive.

1. Check the preconditions: the `backup` service is running, `docker compose exec backup wal-g backup-list` shows recent backups, and the disk of the host has room for a copy of the database (see sizing below).
2. Run:

   ```bash
   docker compose run --rm --entrypoint /scripts/restore-drill.sh backup
   ```

   Useful variables: `DRILL_DIR` (default `/tmp/restore-drill`), `DRILL_PORT` (default `55432`), `DRILL_RECOVERY_TIMEOUT` (default `7200` seconds), `ACCEPTANCE_READONLY_CMD` (the read-only acceptance command; by default the script runs built-in read-only SQL counts on `organizations`, `establishments`, and `audit_events`).
3. The script runs these steps and exits non-zero on any failure:
   1. `wal-g backup-fetch ... LATEST` into the scratch directory.
   2. Starts a scratch PostgreSQL (local only, archiving off) and replays archived WAL with `restore_command`.
   3. `alembic current` against the scratch instance. When Alembic is not in the backup image, the script reads `alembic_version` directly. The revision must be the current head.
   4. The read-only acceptance subset.
   5. Prints `drill: OK. Elapsed HH:MM:SS (recovery time objective: 02:00:00)`.
4. Record the date, the base backup used, the elapsed time, and the result in your operations log. Compare the elapsed time with the 2-hour RTO. If it exceeds the RTO, or the drill fails, treat that as an incident and fix backups before anything else.
5. The script removes the scratch directory on exit. Check that no `postmaster` of the drill is left running (`docker compose ps` shows no leftover `run` container).

Real recovery after a loss follows the same steps, except that you restore into a new `pgdata` volume, remove the old one, start `postgres`, and run `migrate`.

## Sizing, capacity, and targets

- **Volume (Req 26.7).** 1,000 restaurants at 20 operations per day produce about 7.3 million operations and about 15 GB per year. Plan disk for the database, the WAL archive cache, and a scratch copy for the restore drill.
- **Minimum MVP size (Req 26.8).** 2 to 4 vCPU and 8 GB of memory. This is a starting point, **to be validated by load tests**. Use the load-test script from task 12.6 against the 500 ms 95th-percentile target (excluding `export_register`) before you rely on it.
- **Availability target (Req 26.2).** 99.9 percent, which allows about 8.8 hours of downtime per year (about 43 minutes per month). A single host with one `postgres` cannot reach it on its own. It needs a monitored `/ready`, fast restarts (`restart: always` is set), and a tested restore. The 2-hour RTO alone exceeds a month's budget, so a database loss spends it, and the target is not demonstrated by this repository.
- **Idempotency retention window.** Idempotency keys are deleted by an owner-role job after `IDEMPOTENCY_RETENTION_DAYS` (default 30). A retry of a write after that window is outside the no-duplicate guarantee. Keep the value larger than the longest time a client could retry.
- **Other retention.** Backups follow `BACKUP_RETENTION_FULL`. Export files and audit anchoring are handled by the maintenance jobs (`AUDIT_ANCHOR_URL`, `EXPORT_INLINE_MAX_BYTES`).

## Regulatory note

Technical controls here (append-only records, audit trail, encrypted backups) do not establish regulatory compliance. Validate compliance independently.
