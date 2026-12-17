"""Tenancy core: establishments, memberships, equipment, equipment_aliases.

Additive only. Every statement is guarded so a second run changes nothing.
  * Creates establishments, memberships, equipment, equipment_aliases.
  * Adds UNIQUE (organization_id, id) on parent tables (users, and the legacy
    record tables that later revisions reference with composite foreign keys),
    as unique indexes, so child rows cannot point at another tenant's parent.
  * Backfills one tenant-wide membership (establishment_id NULL) per active
    user that has an organization, using migrations/role_mapping.py.

Revision ID: 0002_tenancy_core
Revises: 0001_baseline
Create Date: 2026-01-02
"""
import importlib.util
import os

from alembic import op

revision = "0002_tenancy_core"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def _role_mapping():
    # Loaded by path: the migrations directory is not an importable package.
    path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "role_mapping.py")
    spec = importlib.util.spec_from_file_location("haccp_role_mapping", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Parents of composite (organization_id, id) foreign keys.
PARENT_UNIQUE_INDEXES = [
    ("users", "uq_users_org_id"),
    ("temperature_logs", "uq_temperature_logs_org_id"),
    ("cleaning_records", "uq_cleaning_records_org_id"),
    ("incidents", "uq_incidents_org_id"),
]

CREATE_TABLES_SQL = [
    """
    CREATE TABLE IF NOT EXISTS establishments (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        name VARCHAR(255) NOT NULL,
        timezone VARCHAR(64) NOT NULL DEFAULT 'Europe/Paris',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_establishments_org_id UNIQUE (organization_id, id)
    )
    """,
    # establishment_id NULL means a tenant-wide membership.
    """
    CREATE TABLE IF NOT EXISTS memberships (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        user_id INTEGER NOT NULL,
        establishment_id INTEGER,
        role VARCHAR(20) NOT NULL,
        can_export BOOLEAN NOT NULL DEFAULT false,
        active BOOLEAN NOT NULL DEFAULT true,
        created_by INTEGER REFERENCES users(id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_memberships_role CHECK (role IN ('client_admin', 'manager', 'operator')),
        CONSTRAINT fk_memberships_user FOREIGN KEY (organization_id, user_id)
            REFERENCES users (organization_id, id),
        CONSTRAINT fk_memberships_establishment FOREIGN KEY (organization_id, establishment_id)
            REFERENCES establishments (organization_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS equipment (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        establishment_id INTEGER NOT NULL,
        name VARCHAR(255) NOT NULL,
        name_norm VARCHAR(255) NOT NULL,
        type VARCHAR(50),
        active BOOLEAN NOT NULL DEFAULT true,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_equipment_establishment_name UNIQUE (establishment_id, name_norm),
        CONSTRAINT uq_equipment_org_id UNIQUE (organization_id, id),
        CONSTRAINT fk_equipment_establishment FOREIGN KEY (organization_id, establishment_id)
            REFERENCES establishments (organization_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS equipment_aliases (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        establishment_id INTEGER NOT NULL,
        equipment_id INTEGER NOT NULL,
        alias VARCHAR(255) NOT NULL,
        alias_norm VARCHAR(255) NOT NULL,
        CONSTRAINT uq_equipment_aliases_alias UNIQUE (establishment_id, alias_norm),
        CONSTRAINT fk_equipment_aliases_establishment FOREIGN KEY (organization_id, establishment_id)
            REFERENCES establishments (organization_id, id),
        CONSTRAINT fk_equipment_aliases_equipment FOREIGN KEY (organization_id, equipment_id)
            REFERENCES equipment (organization_id, id)
    )
    """,
]

INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS ix_establishments_org ON establishments (organization_id)",
    # One tenant-wide membership per user, one membership per user and establishment.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_memberships_user_tenant_wide "
    "ON memberships (user_id) WHERE establishment_id IS NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_memberships_user_establishment "
    "ON memberships (user_id, establishment_id) WHERE establishment_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_memberships_org_user ON memberships (organization_id, user_id)",
    "CREATE INDEX IF NOT EXISTS ix_equipment_org_establishment "
    "ON equipment (organization_id, establishment_id)",
    "CREATE INDEX IF NOT EXISTS ix_equipment_aliases_equipment ON equipment_aliases (equipment_id)",
]


def upgrade() -> None:
    for table, index in PARENT_UNIQUE_INDEXES:
        op.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON {table} (organization_id, id)")

    for statement in CREATE_TABLES_SQL:
        op.execute(statement)
    for statement in INDEX_SQL:
        op.execute(statement)

    # Backfill: one tenant-wide membership per active user with an organization.
    # Users without an organization are skipped (no tenant to attach to).
    # Re-running inserts nothing: users that already have one are excluded.
    role_expr = _role_mapping().role_case_sql("u.role")
    op.execute(
        f"""
        INSERT INTO memberships (organization_id, user_id, establishment_id, role)
        SELECT u.organization_id, u.id, NULL, {role_expr}
        FROM users u
        WHERE u.organization_id IS NOT NULL
          AND coalesce(u.is_active, true)
          AND NOT EXISTS (
              SELECT 1 FROM memberships m
              WHERE m.user_id = u.id AND m.establishment_id IS NULL
          )
        """
    )


def downgrade() -> None:
    # Additive migration: nothing is removed, to avoid destroying data.
    pass
