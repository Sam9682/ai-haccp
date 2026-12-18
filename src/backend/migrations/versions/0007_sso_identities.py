"""SSO identity links and single-use SSO state.

Additive. Every statement is guarded, so a second run changes nothing.

  * sso_identities: links the Identity_Provider `sub` to one AI-HACCP user.
    UNIQUE (provider, subject) gives one user per `sub`; UNIQUE (provider,
    user_id) gives at most one link per user and provider (Req 6.6).
    Deleting a user removes its link (ON DELETE CASCADE).
  * sso_state_used: nonce hashes of accepted SSO_States, kept until they
    expire, so a state is consumed once.
  * Both tables are reachable only by haccp_auth (Req 11.6 keeps existing
    users and grants unchanged; nothing existing is altered). haccp_app gets
    nothing. Neither table has an organization_id column, so they sit outside
    row-level security and are protected by privileges, like oauth_codes.
  * auth_find_user_by_sso(sub): security-definer lookup of the linked user,
    same shape as auth_find_user, owned by the migrating role, fixed
    search_path, EXECUTE revoked from PUBLIC and given to haccp_auth only.

Downgrade drops only the function and these two tables (Req 11.7).

Revision ID: 0007_sso_identities
Revises: 0006_roles_grants_rls
Create Date: 2026-01-07
"""
from alembic import op

revision = "0007_sso_identities"
down_revision = "0006_roles_grants_rls"
branch_labels = None
depends_on = None

AUTH = "haccp_auth"
APP = "haccp_app"

CREATE_TABLES_SQL = [
    """
    CREATE TABLE IF NOT EXISTS sso_identities (
        id BIGSERIAL PRIMARY KEY,
        provider TEXT NOT NULL DEFAULT 'agentic-ai',
        subject TEXT NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_by INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_sso_identities_provider_subject UNIQUE (provider, subject),
        CONSTRAINT uq_sso_identities_provider_user UNIQUE (provider, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sso_state_used (
        nonce_hash TEXT PRIMARY KEY,
        expires_at TIMESTAMPTZ NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_sso_state_used_expires_at ON sso_state_used (expires_at)",
]

FIND_BY_SSO_SQL = """
CREATE OR REPLACE FUNCTION auth_find_user_by_sso(p_sub text)
RETURNS TABLE (id integer, email varchar, password_hash varchar, name varchar,
               role varchar, organization_id integer, is_active boolean)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
    SELECT u.id, u.email, u.password_hash, u.name, u.role, u.organization_id, u.is_active
      FROM sso_identities s
      JOIN users u ON u.id = s.user_id
     WHERE s.provider = 'agentic-ai' AND s.subject = p_sub
     LIMIT 1
$fn$;
"""

# (table, privileges) for haccp_auth. DELETE: unlink and purge of expired rows.
AUTH_GRANTS = [
    ("sso_identities", "SELECT, INSERT, UPDATE, DELETE"),
    ("sso_state_used", "SELECT, INSERT, DELETE"),
]


def _grants() -> str:
    lines = []
    for table, privileges in AUTH_GRANTS:
        sequence = ""
        if table == "sso_identities":
            sequence = f"""
            seq := pg_get_serial_sequence('{table}', 'id');
            IF seq IS NOT NULL THEN
                EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %s TO {AUTH}', seq);
            END IF;"""
        lines.append(f"""
        REVOKE ALL ON TABLE {table} FROM {AUTH};
        GRANT {privileges} ON TABLE {table} TO {AUTH};{sequence}""")
    body = "".join(lines)
    return f"""
DO $do$
DECLARE seq text;
BEGIN
    REVOKE ALL ON TABLE sso_identities, sso_state_used FROM PUBLIC;
    REVOKE ALL ON FUNCTION auth_find_user_by_sso(text) FROM PUBLIC;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP}') THEN
        REVOKE ALL ON TABLE sso_identities, sso_state_used FROM {APP};
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{AUTH}') THEN
        GRANT USAGE ON SCHEMA public TO {AUTH};{body}
        GRANT EXECUTE ON FUNCTION auth_find_user_by_sso(text) TO {AUTH};
    ELSE
        RAISE NOTICE 'role {AUTH} does not exist: grants skipped';
    END IF;
END
$do$;"""


def upgrade() -> None:
    for statement in CREATE_TABLES_SQL:
        op.execute(statement)
    op.execute(FIND_BY_SSO_SQL)
    op.execute(_grants())


def downgrade() -> None:
    # Only what this revision created; users, grants and other tables stay.
    op.execute("DROP FUNCTION IF EXISTS auth_find_user_by_sso(text)")
    op.execute("DROP TABLE IF EXISTS sso_state_used")
    op.execute("DROP TABLE IF EXISTS sso_identities")
