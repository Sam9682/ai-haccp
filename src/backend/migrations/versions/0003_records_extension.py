"""Records extension: nullable columns on legacy record tables, policy tables.

Additive only. Every statement is guarded so a second run changes nothing.
  * Adds nullable columns (no defaults, so no table rewrite) to
    temperature_logs, cleaning_records and incidents.
  * Creates temperature_policies, cleaning_zones, cleaning_policies,
    control_schedules, corrective_actions and record_corrections.
  * Adds composite foreign keys that include organization_id, so a child row
    cannot reference a parent of another tenant (Req 1.7). On the columns added
    to legacy tables the keys use MATCH SIMPLE (the default), so rows whose
    establishment_id is NULL stay valid.
  * Adds check constraints and the lookup indexes (Req 1.8).
  * Logs the number of legacy rows with organization_id IS NULL. No owner is
    assigned to them.

Not created here:
  * idempotency_key_id carries no foreign key: idempotency_keys is created by
    0005_audit_idempotency_oauth.
  * source_record_id, record_corrections.original_id/correction_id and
    corrective_actions.verification_record_id point at either the temperature
    or the cleaning table, so they cannot carry a foreign key.

Revision ID: 0003_records_extension
Revises: 0002_tenancy_core
Create Date: 2026-01-01
"""
import logging

from alembic import context, op

revision = "0003_records_extension"
down_revision = "0002_tenancy_core"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

# New tables, in dependency order. Parents of composite keys carry
# UNIQUE (organization_id, id).
CREATE_TABLES_SQL = [
    """
    CREATE TABLE IF NOT EXISTS temperature_policies (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        establishment_id INTEGER NOT NULL,
        equipment_id INTEGER NOT NULL,
        version INTEGER NOT NULL,
        min_c NUMERIC(5,2),
        max_c NUMERIC(5,2),
        unit VARCHAR(10) NOT NULL DEFAULT 'C',
        status VARCHAR(30) NOT NULL,
        source VARCHAR(30) NOT NULL,
        entered_by INTEGER,
        entered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        confirmed_by INTEGER,
        confirmed_at TIMESTAMPTZ,
        CONSTRAINT uq_temperature_policies_org_id UNIQUE (organization_id, id),
        CONSTRAINT uq_temperature_policies_equipment_version UNIQUE (equipment_id, version),
        CONSTRAINT ck_temperature_policies_version CHECK (version >= 1),
        CONSTRAINT ck_temperature_policies_status
            CHECK (status IN ('confirmed', 'unconfirmed_default')),
        CONSTRAINT ck_temperature_policies_source
            CHECK (source IN ('user', 'legacy_confirmed')),
        CONSTRAINT ck_temperature_policies_has_limit
            CHECK (min_c IS NOT NULL OR max_c IS NOT NULL),
        CONSTRAINT ck_temperature_policies_order CHECK (min_c <= max_c),
        CONSTRAINT fk_temperature_policies_establishment
            FOREIGN KEY (organization_id, establishment_id)
            REFERENCES establishments (organization_id, id),
        CONSTRAINT fk_temperature_policies_equipment
            FOREIGN KEY (organization_id, equipment_id)
            REFERENCES equipment (organization_id, id),
        CONSTRAINT fk_temperature_policies_entered_by
            FOREIGN KEY (organization_id, entered_by)
            REFERENCES users (organization_id, id),
        CONSTRAINT fk_temperature_policies_confirmed_by
            FOREIGN KEY (organization_id, confirmed_by)
            REFERENCES users (organization_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cleaning_zones (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        establishment_id INTEGER NOT NULL,
        name VARCHAR(255) NOT NULL,
        description TEXT,
        active BOOLEAN NOT NULL DEFAULT true,
        CONSTRAINT uq_cleaning_zones_org_id UNIQUE (organization_id, id),
        CONSTRAINT uq_cleaning_zones_establishment_name UNIQUE (establishment_id, name),
        CONSTRAINT fk_cleaning_zones_establishment
            FOREIGN KEY (organization_id, establishment_id)
            REFERENCES establishments (organization_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cleaning_policies (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        establishment_id INTEGER NOT NULL,
        zone_id INTEGER NOT NULL,
        version INTEGER NOT NULL,
        frequency_type VARCHAR(50) NOT NULL,
        frequency_params JSONB,
        protocol TEXT,
        entered_by INTEGER,
        entered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_cleaning_policies_org_id UNIQUE (organization_id, id),
        CONSTRAINT uq_cleaning_policies_zone_version UNIQUE (zone_id, version),
        CONSTRAINT ck_cleaning_policies_version CHECK (version >= 1),
        CONSTRAINT fk_cleaning_policies_establishment
            FOREIGN KEY (organization_id, establishment_id)
            REFERENCES establishments (organization_id, id),
        CONSTRAINT fk_cleaning_policies_zone
            FOREIGN KEY (organization_id, zone_id)
            REFERENCES cleaning_zones (organization_id, id),
        CONSTRAINT fk_cleaning_policies_entered_by
            FOREIGN KEY (organization_id, entered_by)
            REFERENCES users (organization_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS control_schedules (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        establishment_id INTEGER NOT NULL,
        version INTEGER NOT NULL,
        working_days SMALLINT[],
        opening_hours JSONB,
        exceptions JSONB,
        temperature_slots JSONB,
        tolerance_minutes INTEGER,
        entered_by INTEGER,
        entered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_control_schedules_establishment_version UNIQUE (establishment_id, version),
        CONSTRAINT ck_control_schedules_version CHECK (version >= 1),
        CONSTRAINT ck_control_schedules_tolerance
            CHECK (tolerance_minutes IS NULL OR tolerance_minutes >= 0),
        CONSTRAINT fk_control_schedules_establishment
            FOREIGN KEY (organization_id, establishment_id)
            REFERENCES establishments (organization_id, id),
        CONSTRAINT fk_control_schedules_entered_by
            FOREIGN KEY (organization_id, entered_by)
            REFERENCES users (organization_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS corrective_actions (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        establishment_id INTEGER NOT NULL,
        incident_id INTEGER NOT NULL,
        description TEXT NOT NULL,
        product_disposition VARCHAR(100),
        verification_record_type VARCHAR(20),
        verification_record_id INTEGER,
        performed_at TIMESTAMPTZ,
        declared_by INTEGER,
        declared_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_corrective_actions_verification_type
            CHECK (verification_record_type IS NULL
                   OR verification_record_type IN ('temperature', 'cleaning')),
        CONSTRAINT ck_corrective_actions_verification_pair
            CHECK ((verification_record_type IS NULL) = (verification_record_id IS NULL)),
        CONSTRAINT fk_corrective_actions_establishment
            FOREIGN KEY (organization_id, establishment_id)
            REFERENCES establishments (organization_id, id),
        CONSTRAINT fk_corrective_actions_incident
            FOREIGN KEY (organization_id, incident_id)
            REFERENCES incidents (organization_id, id),
        CONSTRAINT fk_corrective_actions_declared_by
            FOREIGN KEY (organization_id, declared_by)
            REFERENCES users (organization_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS record_corrections (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        establishment_id INTEGER NOT NULL,
        record_type VARCHAR(20) NOT NULL,
        original_id INTEGER NOT NULL,
        correction_id INTEGER NOT NULL,
        reason TEXT NOT NULL,
        corrected_by INTEGER,
        corrected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_record_corrections_type CHECK (record_type IN ('temperature', 'cleaning')),
        CONSTRAINT ck_record_corrections_distinct CHECK (original_id <> correction_id),
        CONSTRAINT fk_record_corrections_establishment
            FOREIGN KEY (organization_id, establishment_id)
            REFERENCES establishments (organization_id, id),
        CONSTRAINT fk_record_corrections_corrected_by
            FOREIGN KEY (organization_id, corrected_by)
            REFERENCES users (organization_id, id)
    )
    """,
]

# Columns added to legacy tables. All nullable, no default.
NEW_COLUMNS = {
    "temperature_logs": [
        ("establishment_id", "INTEGER"),
        ("equipment_ref_id", "INTEGER"),
        ("policy_id", "INTEGER"),
        ("policy_version", "INTEGER"),
        ("measured_date", "DATE"),
        ("measured_time", "TIME"),
        ("measured_at", "TIMESTAMPTZ"),
        ("recorded_at", "TIMESTAMPTZ"),
        ("source", "VARCHAR(20)"),
        ("compliant", "BOOLEAN"),
        ("threshold_min", "NUMERIC(5,2)"),
        ("threshold_max", "NUMERIC(5,2)"),
        ("deviation", "NUMERIC(5,2)"),
        ("supersedes_id", "INTEGER"),
        ("is_governed", "BOOLEAN"),
        ("idempotency_key_id", "INTEGER"),
    ],
    "cleaning_records": [
        ("establishment_id", "INTEGER"),
        ("zone_id", "INTEGER"),
        ("policy_id", "INTEGER"),
        ("policy_version", "INTEGER"),
        ("measured_date", "DATE"),
        ("measured_time", "TIME"),
        ("measured_at", "TIMESTAMPTZ"),
        ("recorded_at", "TIMESTAMPTZ"),
        ("result", "VARCHAR(20)"),
        ("observations", "TEXT"),
        ("source", "VARCHAR(20)"),
        ("supersedes_id", "INTEGER"),
        ("is_governed", "BOOLEAN"),
        ("idempotency_key_id", "INTEGER"),
    ],
    "incidents": [
        ("establishment_id", "INTEGER"),
        ("source_record_type", "VARCHAR(20)"),
        ("source_record_id", "INTEGER"),
        ("deviation", "NUMERIC(5,2)"),
        ("closed_by", "INTEGER"),
        ("closed_at", "TIMESTAMPTZ"),
        ("closure_treatment", "TEXT"),
        ("has_corrective_action", "BOOLEAN"),
        ("is_governed", "BOOLEAN"),
    ],
}

# (table, constraint name, definition). Added only when the name is absent.
# Composite foreign keys use MATCH SIMPLE: a NULL column skips the check.
CONSTRAINTS = [
    ("temperature_logs", "fk_temperature_logs_establishment",
     "FOREIGN KEY (organization_id, establishment_id) REFERENCES establishments (organization_id, id)"),
    ("temperature_logs", "fk_temperature_logs_equipment",
     "FOREIGN KEY (organization_id, equipment_ref_id) REFERENCES equipment (organization_id, id)"),
    ("temperature_logs", "fk_temperature_logs_policy",
     "FOREIGN KEY (organization_id, policy_id) REFERENCES temperature_policies (organization_id, id)"),
    ("temperature_logs", "fk_temperature_logs_supersedes",
     "FOREIGN KEY (organization_id, supersedes_id) REFERENCES temperature_logs (organization_id, id)"),
    ("temperature_logs", "ck_temperature_logs_source",
     "CHECK (source IN ('mcp', 'rest', 'legacy'))"),
    ("cleaning_records", "fk_cleaning_records_establishment",
     "FOREIGN KEY (organization_id, establishment_id) REFERENCES establishments (organization_id, id)"),
    ("cleaning_records", "fk_cleaning_records_zone",
     "FOREIGN KEY (organization_id, zone_id) REFERENCES cleaning_zones (organization_id, id)"),
    ("cleaning_records", "fk_cleaning_records_policy",
     "FOREIGN KEY (organization_id, policy_id) REFERENCES cleaning_policies (organization_id, id)"),
    ("cleaning_records", "fk_cleaning_records_supersedes",
     "FOREIGN KEY (organization_id, supersedes_id) REFERENCES cleaning_records (organization_id, id)"),
    ("cleaning_records", "ck_cleaning_records_source",
     "CHECK (source IN ('mcp', 'rest', 'legacy'))"),
    ("cleaning_records", "ck_cleaning_records_result",
     "CHECK (result IN ('compliant', 'non_compliant'))"),
    ("incidents", "fk_incidents_establishment",
     "FOREIGN KEY (organization_id, establishment_id) REFERENCES establishments (organization_id, id)"),
    ("incidents", "fk_incidents_closed_by",
     "FOREIGN KEY (organization_id, closed_by) REFERENCES users (organization_id, id)"),
    ("incidents", "ck_incidents_source_record_type",
     "CHECK (source_record_type IN ('temperature', 'cleaning'))"),
]

INDEX_SQL = [
    # Legacy record tables.
    "CREATE INDEX IF NOT EXISTS ix_temperature_logs_org_est_date "
    "ON temperature_logs (organization_id, establishment_id, measured_date)",
    "CREATE INDEX IF NOT EXISTS ix_temperature_logs_equipment_date "
    "ON temperature_logs (equipment_ref_id, measured_date)",
    "CREATE INDEX IF NOT EXISTS ix_temperature_logs_supersedes ON temperature_logs (supersedes_id)",
    "CREATE INDEX IF NOT EXISTS ix_cleaning_records_org_est_date "
    "ON cleaning_records (organization_id, establishment_id, measured_date)",
    "CREATE INDEX IF NOT EXISTS ix_cleaning_records_zone_date "
    "ON cleaning_records (zone_id, measured_date)",
    "CREATE INDEX IF NOT EXISTS ix_cleaning_records_supersedes ON cleaning_records (supersedes_id)",
    "CREATE INDEX IF NOT EXISTS ix_incidents_est_status ON incidents (establishment_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_incidents_source_record "
    "ON incidents (source_record_type, source_record_id)",
    # New tables.
    "CREATE INDEX IF NOT EXISTS ix_temperature_policies_org_est "
    "ON temperature_policies (organization_id, establishment_id)",
    "CREATE INDEX IF NOT EXISTS ix_cleaning_zones_org_est "
    "ON cleaning_zones (organization_id, establishment_id)",
    "CREATE INDEX IF NOT EXISTS ix_cleaning_policies_org_est "
    "ON cleaning_policies (organization_id, establishment_id)",
    "CREATE INDEX IF NOT EXISTS ix_control_schedules_org_est "
    "ON control_schedules (organization_id, establishment_id)",
    "CREATE INDEX IF NOT EXISTS ix_corrective_actions_incident "
    "ON corrective_actions (organization_id, incident_id)",
    "CREATE INDEX IF NOT EXISTS ix_corrective_actions_org_est "
    "ON corrective_actions (organization_id, establishment_id)",
    "CREATE INDEX IF NOT EXISTS ix_record_corrections_original "
    "ON record_corrections (record_type, original_id)",
    "CREATE INDEX IF NOT EXISTS ix_record_corrections_correction "
    "ON record_corrections (record_type, correction_id)",
    "CREATE INDEX IF NOT EXISTS ix_record_corrections_org_est "
    "ON record_corrections (organization_id, establishment_id)",
]

# Legacy tables that have an organization_id column.
LEGACY_TENANT_TABLES = (
    "users",
    "usage_logs",
    "products",
    "suppliers",
    "temperature_logs",
    "cleaning_records",
    "batch_tracking",
    "incidents",
    "cleaning_plans",
    "room_cleanings",
    "material_receptions",
)


def _add_constraint_sql(table: str, name: str, definition: str) -> str:
    return f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                 WHERE conname = '{name}'
                   AND conrelid = '{table}'::regclass
            ) THEN
                ALTER TABLE {table} ADD CONSTRAINT {name} {definition};
            END IF;
        END
        $$;
        """


def upgrade() -> None:
    for statement in CREATE_TABLES_SQL:
        op.execute(statement)

    for table, columns in NEW_COLUMNS.items():
        clauses = ", ".join(f"ADD COLUMN IF NOT EXISTS {name} {sql_type}" for name, sql_type in columns)
        op.execute(f"ALTER TABLE {table} {clauses}")

    for table, name, definition in CONSTRAINTS:
        op.execute(_add_constraint_sql(table, name, definition))

    for statement in INDEX_SQL:
        op.execute(statement)

    # Report legacy rows without a tenant. They are left as they are.
    if context.is_offline_mode():
        log.info("0003: offline mode, orphan row count not computed")
        return
    bind = op.get_bind()
    for table in LEGACY_TENANT_TABLES:
        count = bind.exec_driver_sql(
            f"SELECT count(*) FROM {table} WHERE organization_id IS NULL"
        ).scalar()
        log.info("0003: %s legacy row(s) in %s have organization_id IS NULL", count, table)


def downgrade() -> None:
    # Additive migration: nothing is removed, to avoid destroying data.
    pass
