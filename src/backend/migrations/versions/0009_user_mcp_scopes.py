"""Per-user MCP permissions set by an administrator.

Additive. Every statement is guarded, so a second run changes nothing.

  * users.mcp_scopes TEXT NULL: space-separated OAuth scopes the user may grant
    to an MCP client such as ChatGPT. NULL keeps the previous behaviour (every
    supported scope); an empty string means no MCP access.
  * auth_user_mcp_scopes(user_id): security-definer lookup, because the row
    level security of users hides rows before a tenant is set (OAuth login and
    MCP token checks). Fixed search_path, EXECUTE revoked from PUBLIC and given
    to haccp_app and haccp_auth.

Downgrade drops the function and the column.

Revision ID: 0009_user_mcp_scopes
Revises: 0008_seed_sso_demo_user
Create Date: 2027-01-10
"""
from alembic import op

revision = "0009_user_mcp_scopes"
down_revision = "0008_seed_sso_demo_user"
branch_labels = None
depends_on = None

APP = "haccp_app"
AUTH = "haccp_auth"

FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION auth_user_mcp_scopes(p_user_id integer)
RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
    SELECT u.mcp_scopes FROM users u WHERE u.id = p_user_id
$fn$;
"""


def _grants() -> str:
    lines = []
    for role in (APP, AUTH):
        lines.append(f"""
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
        GRANT EXECUTE ON FUNCTION auth_user_mcp_scopes(integer) TO {role};
    END IF;""")
    return ("DO $do$\nBEGIN\n"
            "    REVOKE ALL ON FUNCTION auth_user_mcp_scopes(integer) FROM PUBLIC;"
            + "".join(lines) + "\nEND\n$do$;")


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS mcp_scopes TEXT")
    op.execute(FUNCTION_SQL)
    op.execute(_grants())


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS auth_user_mcp_scopes(integer)")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS mcp_scopes")
