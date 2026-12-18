"""Seed the organization and user used by the legacy REST endpoint POST /auth/sso.

The endpoint runs as haccp_app under forced row-level security. That role cannot
insert into organizations or users (no tenant context exists yet at login), so
the old find-or-create code failed with "new row violates row-level security
policy for table organizations". The rows are created here by the owner role
instead, and the endpoint only looks the user up through auth_find_user().

Idempotent: each insert is guarded, so a second run changes nothing. The user is
created only when its email is absent. The downgrade removes nothing, because
the rows may have been used.

Revision ID: 0008_seed_sso_demo_user
Revises: 0007_sso_identities
Create Date: 2026-12-18
"""
from alembic import op

revision = "0008_seed_sso_demo_user"
down_revision = "0007_sso_identities"
branch_labels = None
depends_on = None

SSO_ORG_SQL = """
INSERT INTO organizations (name, type)
SELECT 'SSO Users', 'restaurant'
 WHERE NOT EXISTS (SELECT 1 FROM organizations WHERE name = 'SSO Users')
"""

# password_hash is not a valid bcrypt or sha256 value, so password login cannot succeed.
SSO_USER_SQL = """
INSERT INTO users (email, password_hash, name, role, organization_id)
SELECT 'sso_user@demo.com', 'sso_user', 'SSO User', 'user',
       (SELECT id FROM organizations WHERE name = 'SSO Users' ORDER BY id LIMIT 1)
 WHERE NOT EXISTS (SELECT 1 FROM users WHERE lower(email) = 'sso_user@demo.com')
"""


def upgrade() -> None:
    op.execute(SSO_ORG_SQL)
    op.execute(SSO_USER_SQL)


def downgrade() -> None:
    pass
