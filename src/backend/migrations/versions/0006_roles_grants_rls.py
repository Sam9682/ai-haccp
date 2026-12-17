"""Roles, grants, row-level security, append-only triggers, views, functions.

Last revision of the chain: it changes what the application roles can see.
Release it together with the code that sets the tenant context in REST
(task 9.1). Until that code exists, REST running as haccp_app sees no rows.

Every statement is idempotent (guards on pg_policies / pg_trigger, CREATE OR
REPLACE, GRANT / REVOKE / ENABLE are naturally repeatable), so a second run
changes nothing. Nothing is dropped or renamed.

What it does
  * Grants haccp_app and haccp_auth only the privileges they need. The new
    record tables get SELECT, INSERT only. Grants are skipped, with a NOTICE,
    when a role does not exist (roles come from scripts/db/provision_roles.sql).
  * ENABLE and FORCE row-level security on every table that has an
    organization_id column, plus organizations. Policies fail closed: a missing
    app.tenant_id / app.establishment_ids setting gives NULL, so no row is
    visible or writable. Extended legacy tables add OR establishment_id IS NULL.
    Tables with an organization_id column that this file does not know about
    (for example those created only by scripts/init.sql) get the tenant-only
    policy through a discovery block.
  * Adds an owner_access policy for the owner role (haccp_owner when it exists,
    else the migrating role). FORCE makes the owner subject to RLS. Without
    this policy the owner-run security-definer functions, the retention jobs
    and later migrations that touch data would see no rows. haccp_app and
    haccp_auth own nothing, so they cannot use it.
  * forbid_governed_mutation() trigger (ENABLE ALWAYS) on temperature_logs,
    cleaning_records and incidents. SQLSTATE HG001 on refusal, so REST can
    answer HTTP 409. On incidents a governed row may still change status,
    closed_by, closed_at, closure_treatment, has_corrective_action and
    resolved_at.
  * Views temperature_records_effective and cleaning_records_effective (rows
    not superseded by a correction). They filter on the tenant setting
    themselves, because a view runs with its owner's rights, and use
    security_invoker on PostgreSQL 15 and later.
  * Security-definer functions auth_find_user, auth_grant_status and
    metrics_open_incidents, owned by the migrating (owner) role, with a fixed
    search_path and EXECUTE revoked from PUBLIC.

Tables without an organization_id column are outside RLS and protected by
privileges only: configuration, hazard_categories, alembic_version,
rate_limits (haccp_app), oauth_clients, oauth_codes, oauth_refresh_tokens and
auth_attempts (haccp_auth). haccp_app has no privilege on the last four.

Revision ID: 0006_roles_grants_rls
Revises: 0005_audit_idempotency_oauth
Create Date: 2026-01-06
"""
from alembic import op

revision = "0006_roles_grants_rls"
down_revision = "0005_audit_idempotency_oauth"
branch_labels = None
depends_on = None

APP = "haccp_app"
AUTH = "haccp_auth"

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::int"
TENANT_QUOTED = TENANT.replace("'", "''")  # for use inside a SQL string literal
EST_IN = (
    "establishment_id = ANY "
    "(string_to_array(current_setting('app.establishment_ids', true), ',')::int[])"
)

# Tables with organization_id and no establishment_id: tenant policy only.
TENANT_ONLY = [
    "users", "usage_logs", "products", "suppliers", "batch_tracking",
    "cleaning_plans", "room_cleanings", "material_receptions",
    "user_temperature_ranges", "memberships", "establishments",
    "idempotency_keys", "oauth_grants", "export_files",
]
# Establishment-scoped tables (establishment_id NOT NULL).
ESTABLISHMENT_STRICT = [
    "equipment", "equipment_aliases", "temperature_policies", "cleaning_zones",
    "cleaning_policies", "control_schedules", "corrective_actions",
    "record_corrections",
]
# Extended legacy tables: establishment_id may be NULL on legacy rows.
ESTABLISHMENT_OR_NULL = ["temperature_logs", "cleaning_records", "incidents"]
# Handled by hand below: organizations (policy on id), audit_events.
SPECIAL = ["organizations", "audit_events"]

KNOWN_RLS_TABLES = TENANT_ONLY + ESTABLISHMENT_STRICT + ESTABLISHMENT_OR_NULL + SPECIAL

GOVERNED_TRIGGER_TABLES = ["temperature_logs", "cleaning_records", "incidents"]

# Privilege sets.
RO = "SELECT"
RW = "SELECT, INSERT, UPDATE"
APPEND = "SELECT, INSERT"
FULL = "SELECT, INSERT, UPDATE, DELETE"

APP_GRANTS = [
    ("organizations", RW),
    ("users", RW),
    ("usage_logs", APPEND),
    ("products", RW),
    ("suppliers", RW),
    ("batch_tracking", RW),
    ("cleaning_plans", RW),
    ("room_cleanings", RW),
    ("material_receptions", RW),
    ("user_temperature_ranges", RW),
    ("configuration", RW),
    ("hazard_categories", RO),
    ("alembic_version", RO),
    # Extended legacy tables keep UPDATE and DELETE for legacy rows. The
    # forbid_governed_mutation trigger refuses them on governed rows.
    ("temperature_logs", FULL),
    ("cleaning_records", FULL),
    ("incidents", FULL),
    # Configuration tables: updated by the services.
    ("establishments", RW),
    ("memberships", RW),
    ("equipment", RW),
    ("cleaning_zones", RW),
    ("equipment_aliases", APPEND),
    # Append-only record tables: no UPDATE, no DELETE (Req 18.6).
    ("temperature_policies", APPEND),
    ("cleaning_policies", APPEND),
    ("control_schedules", APPEND),
    ("corrective_actions", APPEND),
    ("record_corrections", APPEND),
    ("audit_events", APPEND),
    ("idempotency_keys", APPEND),
    # Export tokens are marked downloaded; counters are upserted.
    ("export_files", RW),
    ("rate_limits", RW),
]

AUTH_GRANTS = [
    ("oauth_clients", APPEND),
    ("oauth_grants", RW),
    ("oauth_codes", RW),
    ("oauth_refresh_tokens", RW),
    ("auth_attempts", RW),
    ("audit_events", APPEND),
    ("memberships", RO),
]


def _policy(table: str, name: str, command: str | None, using: str | None,
            check: str | None, to: str | None = None) -> str:
    parts = [f"CREATE POLICY {name} ON {table}"]
    if command:
        parts.append(f"FOR {command}")
    if to:
        parts.append(f"TO {to}")
    if using:
        parts.append(f"USING ({using})")
    if check:
        parts.append(f"WITH CHECK ({check})")
    create = " ".join(parts)
    return f"""
    IF NOT EXISTS (SELECT 1 FROM pg_policies
                    WHERE schemaname = current_schema()
                      AND tablename = '{table}' AND policyname = '{name}') THEN
        {create};
    END IF;"""


def _do(body: str) -> str:
    return f"DO $do$\nBEGIN{body}\nEND\n$do$;"


def _enable_force(table: str) -> list[str]:
    return [
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
    ]


def _rls_statements() -> list[str]:
    stmts: list[str] = []

    for table in KNOWN_RLS_TABLES:
        stmts += _enable_force(table)

    # organizations: a caller sees only its own tenant row.
    stmts.append(_do(_policy("organizations", "tenant_isolation", None,
                             f"id = {TENANT}", f"id = {TENANT}")))

    for table in TENANT_ONLY:
        stmts.append(_do(_policy(table, "tenant_isolation", None,
                                 f"organization_id = {TENANT}",
                                 f"organization_id = {TENANT}")))

    strict = f"organization_id = {TENANT} AND {EST_IN}"
    for table in ESTABLISHMENT_STRICT:
        stmts.append(_do(_policy(table, "tenant_establishment_isolation", None,
                                 strict, strict)))

    or_null = f"organization_id = {TENANT} AND (establishment_id IS NULL OR {EST_IN})"
    for table in ESTABLISHMENT_OR_NULL:
        stmts.append(_do(_policy(table, "tenant_establishment_isolation", None,
                                 or_null, or_null)))

    # audit_events: read inside the tenant (and permitted establishments, or
    # tenant-level events). Insert is tenant-only so a refusal for an
    # establishment the caller cannot access can still be recorded. Events
    # without a tenant (failed login) may be inserted, never read back.
    stmts.append(_do(
        _policy("audit_events", "audit_read", "SELECT", or_null, None)
        + _policy("audit_events", "audit_insert", "INSERT", None,
                  f"organization_id IS NULL OR organization_id = {TENANT}")
    ))

    # The auth server resolves a grant from a code or refresh token before the
    # tenant is known, so it needs a cross-tenant view of oauth_grants.
    stmts.append(_do(f"""
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{AUTH}') THEN"""
        + _policy("oauth_grants", "auth_service_access", None, "true", "true", AUTH)
        + "\n    END IF;"))

    # Discovery: any other base table with organization_id gets the tenant policy.
    known = ", ".join(f"'{t}'" for t in KNOWN_RLS_TABLES)
    stmts.append(f"""
DO $do$
DECLARE t text;
BEGIN
    FOR t IN
        SELECT c.table_name
          FROM information_schema.columns c
          JOIN information_schema.tables tb
            ON tb.table_schema = c.table_schema AND tb.table_name = c.table_name
         WHERE c.table_schema = current_schema()
           AND c.column_name = 'organization_id'
           AND tb.table_type = 'BASE TABLE'
           AND c.table_name NOT IN ({known})
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        IF NOT EXISTS (SELECT 1 FROM pg_policies
                        WHERE schemaname = current_schema()
                          AND tablename = t AND policyname = 'tenant_isolation') THEN
            EXECUTE format(
                'CREATE POLICY tenant_isolation ON %I USING (organization_id = {TENANT_QUOTED}) '
                'WITH CHECK (organization_id = {TENANT_QUOTED})', t);
        END IF;
    END LOOP;
END
$do$;""")

    # Owner access on every table that has RLS enabled.
    stmts.append("""
DO $do$
DECLARE
    t text;
    owner_role text;
BEGIN
    SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'haccp_owner')
                THEN 'haccp_owner' ELSE current_user END INTO owner_role;
    FOR t IN
        SELECT c.relname
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = current_schema() AND c.relkind = 'r' AND c.relrowsecurity
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_policies
                        WHERE schemaname = current_schema()
                          AND tablename = t AND policyname = 'owner_access') THEN
            EXECUTE format(
                'CREATE POLICY owner_access ON %I FOR ALL TO %I USING (true) WITH CHECK (true)',
                t, owner_role);
        END IF;
    END LOOP;
END
$do$;""")
    return stmts


def _grant_block(role: str, grants: list[tuple[str, str]]) -> str:
    lines = []
    for table, privileges in grants:
        sequence = ""
        if "INSERT" in privileges:
            sequence = f"""
            IF EXISTS (SELECT 1 FROM information_schema.columns
                        WHERE table_schema = current_schema()
                          AND table_name = '{table}' AND column_name = 'id') THEN
                seq := pg_get_serial_sequence('{table}', 'id');
                IF seq IS NOT NULL THEN
                    EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %s TO {role}', seq);
                END IF;
            END IF;"""
        lines.append(f"""
        IF to_regclass('{table}') IS NOT NULL THEN
            REVOKE ALL ON TABLE {table} FROM {role};
            GRANT {privileges} ON TABLE {table} TO {role};{sequence}
        END IF;""")
    body = "".join(lines)
    return f"""
DO $do$
DECLARE seq text;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
        GRANT USAGE ON SCHEMA public TO {role};{body}
    ELSE
        RAISE NOTICE 'role {role} does not exist: grants skipped';
    END IF;
END
$do$;"""


FORBID_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION forbid_governed_mutation() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $fn$
DECLARE
    status_fields text[] := ARRAY['status', 'closed_by', 'closed_at', 'closure_treatment',
                                  'has_corrective_action', 'resolved_at'];
BEGIN
    IF OLD.is_governed IS TRUE THEN
        IF TG_OP = 'UPDATE' AND TG_TABLE_NAME = 'incidents'
           AND (to_jsonb(OLD) - status_fields) = (to_jsonb(NEW) - status_fields) THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'governed record % of % is append-only', OLD.id, TG_TABLE_NAME
            USING ERRCODE = 'HG001';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$fn$;
"""


def _trigger_statements() -> list[str]:
    stmts = [FORBID_FUNCTION_SQL]
    for table in GOVERNED_TRIGGER_TABLES:
        stmts.append(_do(f"""
    IF NOT EXISTS (SELECT 1 FROM pg_trigger
                    WHERE tgname = 'trg_forbid_governed_mutation'
                      AND tgrelid = '{table}'::regclass) THEN
        CREATE TRIGGER trg_forbid_governed_mutation
            BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION forbid_governed_mutation();
    END IF;"""))
        stmts.append(
            f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER trg_forbid_governed_mutation")
    return stmts


def _view_sql(view: str, table: str) -> str:
    return f"""
CREATE OR REPLACE VIEW {view} AS
SELECT t.*
  FROM {table} t
 WHERE t.organization_id = {TENANT}
   AND (t.establishment_id IS NULL
        OR t.establishment_id = ANY
           (string_to_array(current_setting('app.establishment_ids', true), ',')::int[]))
   AND NOT EXISTS (
        SELECT 1 FROM {table} s
         WHERE s.organization_id = t.organization_id AND s.supersedes_id = t.id)
"""


def _security_invoker(view: str) -> str:
    return _do(f"""
    IF current_setting('server_version_num')::int >= 150000 THEN
        EXECUTE 'ALTER VIEW {view} SET (security_invoker = true)';
    END IF;""")


FUNCTIONS_SQL = [
    """
CREATE OR REPLACE FUNCTION auth_find_user(p_username text)
RETURNS TABLE (id integer, email varchar, password_hash varchar, name varchar,
               role varchar, organization_id integer, is_active boolean)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
    SELECT u.id, u.email, u.password_hash, u.name, u.role, u.organization_id, u.is_active
      FROM users u
     WHERE lower(u.email) = lower(p_username)
     LIMIT 1
$fn$;
""",
    """
CREATE OR REPLACE FUNCTION auth_grant_status(p_grant_id bigint)
RETURNS TABLE (active boolean, user_id integer, organization_id integer)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
    SELECT (g.revoked_at IS NULL AND COALESCE(u.is_active, true)) AS active,
           g.user_id, g.organization_id
      FROM oauth_grants g
      JOIN users u ON u.organization_id = g.organization_id AND u.id = g.user_id
     WHERE g.id = p_grant_id
$fn$;
""",
    """
CREATE OR REPLACE FUNCTION metrics_open_incidents()
RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
    SELECT count(*) FROM incidents
     WHERE COALESCE(status, 'open') NOT IN ('closed', 'resolved')
$fn$;
""",
]

# (function signature, roles that may execute it)
FUNCTION_EXECUTE = [
    ("auth_find_user(text)", [AUTH, APP]),
    ("auth_grant_status(bigint)", [APP, AUTH]),
    ("metrics_open_incidents()", [APP]),
]


def _execute_grants() -> list[str]:
    stmts = []
    for signature, roles in FUNCTION_EXECUTE:
        stmts.append(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        for role in roles:
            stmts.append(_do(f"""
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
        GRANT EXECUTE ON FUNCTION {signature} TO {role};
    END IF;"""))
    return stmts


def _view_grants() -> str:
    return _do(f"""
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP}') THEN
        GRANT SELECT ON temperature_records_effective, cleaning_records_effective TO {APP};
    END IF;""")


def upgrade() -> None:
    # 1. Row-level security (policies exist before any grant is given).
    for statement in _rls_statements():
        op.execute(statement)

    # 2. Append-only trigger.
    for statement in _trigger_statements():
        op.execute(statement)

    # 3. Effective views.
    op.execute(_view_sql("temperature_records_effective", "temperature_logs"))
    op.execute(_view_sql("cleaning_records_effective", "cleaning_records"))
    op.execute(_security_invoker("temperature_records_effective"))
    op.execute(_security_invoker("cleaning_records_effective"))

    # 4. Security-definer functions.
    for statement in FUNCTIONS_SQL:
        op.execute(statement)
    for statement in _execute_grants():
        op.execute(statement)

    # 5. Table privileges.
    op.execute(_grant_block(APP, APP_GRANTS))
    op.execute(_grant_block(AUTH, AUTH_GRANTS))
    op.execute(_view_grants())


def downgrade() -> None:
    # Additive migration: policies, grants and triggers are kept, to avoid
    # opening tenant data by accident.
    pass
