"""Threshold confirmation flags on user_temperature_ranges.

Adds per-category "unconfirmed" flags plus confirmed_by / confirmed_at.
A category is marked unconfirmed when both its limits equal the former
defaults (refrigerated 0.0/4.0, frozen -25.0/-18.0, ambient 15.0/25.0).
Limit values are never changed (Req 9.7). Marking is per category.

Any SQL-level DEFAULT on the six limit columns (present on databases built by
scripts/user_temperature_ranges_migration.sql) is removed so new rows carry
NULL limits (Req 9.5, 9.6). Columns without a default are not touched.

All operations are additive and guarded, so a second run changes nothing.

Revision ID: 0004_threshold_confirmation
Revises: 0003_records_extension
Create Date: 2026-01-01
"""
import logging

from alembic import context, op

revision = "0004_threshold_confirmation"
down_revision = "0003_records_extension"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

TABLE = "user_temperature_ranges"

LIMIT_COLUMNS = (
    "refrigerated_min",
    "refrigerated_max",
    "frozen_min",
    "frozen_max",
    "ambient_min",
    "ambient_max",
)

# category -> (min, max) of the former defaults
FORMER_DEFAULTS = {
    "refrigerated": ("0.0", "4.0"),
    "frozen": ("-25.0", "-18.0"),
    "ambient": ("15.0", "25.0"),
}


def upgrade() -> None:
    op.execute(
        f"""
        ALTER TABLE {TABLE}
            ADD COLUMN IF NOT EXISTS refrigerated_unconfirmed BOOLEAN NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS frozen_unconfirmed BOOLEAN NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS ambient_unconfirmed BOOLEAN NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS confirmed_by INTEGER REFERENCES users(id),
            ADD COLUMN IF NOT EXISTS confirmed_at TIMESTAMP
        """
    )

    # Rows already confirmed (confirmed_at set) are never re-marked.
    for category, (low, high) in FORMER_DEFAULTS.items():
        op.execute(
            f"""
            UPDATE {TABLE}
               SET {category}_unconfirmed = true
             WHERE {category}_min = {low}
               AND {category}_max = {high}
               AND confirmed_at IS NULL
               AND {category}_unconfirmed = false
            """
        )

    # Drop SQL-level defaults on the limit columns, only where one exists.
    columns = ", ".join(f"'{c}'" for c in LIMIT_COLUMNS)
    op.execute(
        f"""
        DO $$
        DECLARE col text;
        BEGIN
            FOR col IN
                SELECT column_name
                  FROM information_schema.columns
                 WHERE table_schema = current_schema()
                   AND table_name = '{TABLE}'
                   AND column_name IN ({columns})
                   AND column_default IS NOT NULL
            LOOP
                EXECUTE format(
                    'ALTER TABLE {TABLE} ALTER COLUMN %I SET DEFAULT NULL', col
                );
            END LOOP;
        END
        $$;
        """
    )

    if context.is_offline_mode():
        log.info("0004: offline mode, unconfirmed row count not computed")
        return
    count = op.get_bind().exec_driver_sql(
        f"""
        SELECT count(*) FROM {TABLE}
         WHERE refrigerated_unconfirmed OR frozen_unconfirmed OR ambient_unconfirmed
        """
    ).scalar()
    log.info("0004: %s user_temperature_ranges row(s) have unconfirmed categories", count)


def downgrade() -> None:
    # Limit values and removed defaults are not restored. Only the columns
    # added by this revision are dropped.
    op.execute(
        f"""
        ALTER TABLE {TABLE}
            DROP COLUMN IF EXISTS confirmed_at,
            DROP COLUMN IF EXISTS confirmed_by,
            DROP COLUMN IF EXISTS ambient_unconfirmed,
            DROP COLUMN IF EXISTS frozen_unconfirmed,
            DROP COLUMN IF EXISTS refrigerated_unconfirmed
        """
    )
