"""Baseline: legacy tables.

Creates the tables defined by the legacy models only when they are absent, so
that:
  * a fresh database gets the legacy schema, and
  * a database built by scripts/init.sql or create_all() is left untouched and
    simply gets stamped at this revision when `alembic upgrade head` runs.

Nothing is dropped or altered. scripts/init.sql and create_all() keep working.
Column types follow models.py (the shape create_all() produces).

Revision ID: 0001_baseline
Revises:
Create Date: 2026-01-01
"""
from alembic import op

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None

# Order respects foreign keys.
LEGACY_TABLES_SQL = [
    """
    CREATE TABLE IF NOT EXISTS organizations (
        id SERIAL PRIMARY KEY,
        name VARCHAR(255) NOT NULL,
        type VARCHAR(50) NOT NULL,
        created_at TIMESTAMP DEFAULT now(),
        updated_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        id SERIAL PRIMARY KEY,
        email VARCHAR(255) NOT NULL UNIQUE,
        password_hash VARCHAR(255) NOT NULL,
        name VARCHAR(255) NOT NULL,
        role VARCHAR(50) NOT NULL,
        organization_id INTEGER REFERENCES organizations(id),
        is_active BOOLEAN DEFAULT true,
        created_at TIMESTAMP DEFAULT now(),
        updated_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS usage_logs (
        id SERIAL PRIMARY KEY,
        user_id INTEGER REFERENCES users(id),
        organization_id INTEGER REFERENCES organizations(id),
        action_type VARCHAR(100) NOT NULL,
        resource_used NUMERIC(10,6) NOT NULL,
        execution_time NUMERIC(10,6),
        meta_data JSON,
        created_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS products (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER REFERENCES organizations(id),
        name VARCHAR(255) NOT NULL,
        category VARCHAR(100),
        allergens JSON,
        shelf_life_days INTEGER,
        storage_temp_min NUMERIC(5,2),
        storage_temp_max NUMERIC(5,2),
        created_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS suppliers (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER REFERENCES organizations(id),
        name VARCHAR(255) NOT NULL,
        contact_info JSON,
        certification_status VARCHAR(50),
        risk_level INTEGER DEFAULT 1,
        created_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS temperature_logs (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER REFERENCES organizations(id),
        location VARCHAR(255) NOT NULL,
        temperature NUMERIC(5,2) NOT NULL,
        recorded_by INTEGER REFERENCES users(id),
        equipment_id VARCHAR(100),
        is_within_limits BOOLEAN,
        created_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cleaning_records (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER REFERENCES organizations(id),
        area VARCHAR(255) NOT NULL,
        cleaning_type VARCHAR(100),
        products_used JSON,
        performed_by INTEGER REFERENCES users(id),
        verified_by INTEGER REFERENCES users(id),
        notes TEXT,
        created_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS batch_tracking (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER REFERENCES organizations(id),
        batch_number VARCHAR(255) NOT NULL,
        product_id INTEGER REFERENCES products(id),
        supplier_id INTEGER REFERENCES suppliers(id),
        production_date DATE,
        expiry_date DATE,
        location VARCHAR(255),
        status VARCHAR(50),
        created_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS incidents (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER REFERENCES organizations(id),
        title VARCHAR(255) NOT NULL,
        description TEXT,
        severity VARCHAR(50),
        category VARCHAR(100),
        reported_by INTEGER REFERENCES users(id),
        status VARCHAR(50) DEFAULT 'open',
        root_cause TEXT,
        corrective_actions TEXT,
        created_at TIMESTAMP DEFAULT now(),
        resolved_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cleaning_plans (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER REFERENCES organizations(id),
        name VARCHAR(255) NOT NULL,
        description TEXT,
        rooms JSON,
        cleaning_frequency VARCHAR(50) NOT NULL,
        estimated_duration INTEGER,
        created_at TIMESTAMP DEFAULT now(),
        updated_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS room_cleanings (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER REFERENCES organizations(id),
        cleaning_plan_id INTEGER REFERENCES cleaning_plans(id),
        room_name VARCHAR(255) NOT NULL,
        cleaned_by INTEGER REFERENCES users(id),
        notes TEXT,
        cleaned_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS configuration (
        id SERIAL PRIMARY KEY,
        parameter VARCHAR(255) NOT NULL UNIQUE,
        value VARCHAR(1000) NOT NULL,
        parent_parameter VARCHAR(255),
        created_at TIMESTAMP DEFAULT now(),
        updated_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS material_receptions (
        id SERIAL PRIMARY KEY,
        organization_id INTEGER REFERENCES organizations(id),
        supplier_id INTEGER REFERENCES suppliers(id),
        product_name VARCHAR(255) NOT NULL,
        category VARCHAR(100) NOT NULL,
        barcode VARCHAR(255),
        quantity NUMERIC(10,2) NOT NULL,
        unit VARCHAR(50) NOT NULL,
        expiry_date DATE,
        batch_number VARCHAR(255),
        temperature_on_arrival NUMERIC(5,2),
        quality_notes TEXT,
        image_path VARCHAR(500),
        ai_analysis JSON,
        received_by INTEGER REFERENCES users(id),
        received_at TIMESTAMP DEFAULT now()
    )
    """,
    # Limit columns carry no default: no silent thresholds (Req 9.5).
    """
    CREATE TABLE IF NOT EXISTS user_temperature_ranges (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        refrigerated_min NUMERIC(5,2),
        refrigerated_max NUMERIC(5,2),
        frozen_min NUMERIC(5,2),
        frozen_max NUMERIC(5,2),
        ambient_min NUMERIC(5,2),
        ambient_max NUMERIC(5,2),
        created_at TIMESTAMP DEFAULT now(),
        updated_at TIMESTAMP DEFAULT now()
    )
    """,
]


def upgrade() -> None:
    for statement in LEGACY_TABLES_SQL:
        op.execute(statement)


def downgrade() -> None:
    # The baseline never removes legacy tables: that would destroy data.
    pass
