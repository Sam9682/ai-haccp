"""MCP permissions an administrator allows a user to grant to an OAuth client (ChatGPT).

``users.mcp_scopes`` holds a space-separated list of scopes. NULL means the user is
not restricted and may grant every supported scope (the behaviour before the column
existed). An empty string means no MCP access at all.

On PostgreSQL the value is read through the ``auth_user_mcp_scopes`` security-definer
function, because the row level security of ``users`` hides rows before a tenant is
set. Other dialects (the SQLite test databases) read the column directly, and a
database without the column is treated as unrestricted.
"""
from typing import Optional

import sqlalchemy as sa

from .settings import SUPPORTED_SCOPES


def parse_scopes(value: Optional[str]) -> Optional[frozenset]:
    if value is None:
        return None
    return frozenset(s for s in value.split() if s in SUPPORTED_SCOPES)


def fetch_allowed_scopes(conn, user_id: int) -> Optional[frozenset]:
    """Scopes ``user_id`` may grant, or None when unrestricted."""
    if conn.dialect.name == "postgresql":
        value = conn.execute(sa.text("SELECT auth_user_mcp_scopes(:u)"), {"u": user_id}).scalar()
        return parse_scopes(value)
    try:
        row = conn.execute(sa.text("SELECT mcp_scopes FROM users WHERE id = :u"),
                           {"u": user_id}).first()
    except sa.exc.OperationalError:  # test schema without the column
        return None
    return None if row is None else parse_scopes(row.mcp_scopes)
