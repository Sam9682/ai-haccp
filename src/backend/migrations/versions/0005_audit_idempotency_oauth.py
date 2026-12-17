"""Audit events, idempotency keys, OAuth tables, rate limits, exports.

Additive only. Every statement is guarded, so a second run changes nothing.
  * audit_events: append-only log with a per-tenant hash chain
    (seq, prev_hash, hash). organization_id is NULL for events with no tenant
    (for example a failed login). No foreign key to users, so an audit row
    survives the deletion of a legacy user.
  * idempotency_keys: UNIQUE (organization_id, operation, key) binds a key to
    tenant and operation. The content fingerprint is stored for conflict checks.
  * oauth_clients, oauth_grants, oauth_codes, oauth_refresh_tokens: authorization
    codes and refresh tokens are stored only as SHA-256 hex digests (checked by
    a CHECK constraint), never as clear values (Req 4.10).
  * rate_limits and auth_attempts: counters per window (Req 23.5, 23.6).
  * export_files: one-time download content keyed by the SHA-256 of its token.

Grants, row-level security and append-only enforcement come in 0006.

Revision ID: 0005_audit_idempotency_oauth
Revises: 0004_threshold_confirmation
Create Date: 2026-01-05
"""
from alembic import op

revision = "0005_audit_idempotency_oauth"
down_revision = "0004_threshold_confirmation"
branch_labels = None
depends_on = None

# Lower-case hex SHA-256 digest.
HASH_RE = "'^[0-9a-f]{64}$'"

CREATE_TABLES_SQL = [
    f"""
    CREATE TABLE IF NOT EXISTS audit_events (
        id BIGSERIAL PRIMARY KEY,
        organization_id INTEGER REFERENCES organizations(id),
        establishment_id INTEGER,
        seq BIGINT NOT NULL,
        actor_user_id INTEGER,
        client_id VARCHAR(255),
        action VARCHAR(100) NOT NULL,
        resource_type VARCHAR(100),
        resource_id VARCHAR(100),
        request_id VARCHAR(100),
        result VARCHAR(50) NOT NULL,
        details JSONB NOT NULL DEFAULT '{{}}'::jsonb,
        occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        prev_hash CHAR(64),
        hash CHAR(64),
        CONSTRAINT ck_audit_events_prev_hash CHECK (prev_hash IS NULL OR prev_hash ~ {HASH_RE}),
        CONSTRAINT ck_audit_events_hash CHECK (hash IS NULL OR hash ~ {HASH_RE}),
        CONSTRAINT fk_audit_events_establishment FOREIGN KEY (organization_id, establishment_id)
            REFERENCES establishments (organization_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS idempotency_keys (
        id BIGSERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        operation VARCHAR(100) NOT NULL,
        "key" VARCHAR(255) NOT NULL,
        fingerprint CHAR(64) NOT NULL,
        response JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_idempotency_keys_org_op_key UNIQUE (organization_id, operation, "key")
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_clients (
        client_id VARCHAR(255) PRIMARY KEY,
        client_name VARCHAR(255) NOT NULL,
        redirect_uris JSONB NOT NULL,
        scopes TEXT NOT NULL DEFAULT '',
        token_endpoint_auth_method VARCHAR(20) NOT NULL DEFAULT 'none',
        registration VARCHAR(20) NOT NULL DEFAULT 'preregistered',
        active BOOLEAN NOT NULL DEFAULT true,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_oauth_clients_auth_method CHECK (token_endpoint_auth_method = 'none'),
        CONSTRAINT ck_oauth_clients_registration CHECK (registration IN ('preregistered', 'dynamic'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_grants (
        id BIGSERIAL PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        user_id INTEGER NOT NULL,
        client_id VARCHAR(255) NOT NULL REFERENCES oauth_clients(client_id),
        scopes TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        revoked_at TIMESTAMPTZ,
        revoke_reason VARCHAR(100),
        CONSTRAINT fk_oauth_grants_user FOREIGN KEY (organization_id, user_id)
            REFERENCES users (organization_id, id)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS oauth_codes (
        code_hash CHAR(64) PRIMARY KEY,
        grant_id BIGINT NOT NULL REFERENCES oauth_grants(id),
        client_id VARCHAR(255) NOT NULL REFERENCES oauth_clients(client_id),
        redirect_uri TEXT NOT NULL,
        code_challenge VARCHAR(128) NOT NULL,
        code_challenge_method VARCHAR(10) NOT NULL DEFAULT 'S256',
        resource TEXT,
        expires_at TIMESTAMPTZ NOT NULL,
        used_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_oauth_codes_hash CHECK (code_hash ~ {HASH_RE}),
        CONSTRAINT ck_oauth_codes_method CHECK (code_challenge_method = 'S256')
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
        token_hash CHAR(64) PRIMARY KEY,
        grant_id BIGINT NOT NULL REFERENCES oauth_grants(id),
        family_id UUID NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        used_at TIMESTAMPTZ,
        revoked_at TIMESTAMPTZ,
        replaced_by_hash CHAR(64),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_oauth_refresh_tokens_hash CHECK (token_hash ~ {HASH_RE}),
        CONSTRAINT ck_oauth_refresh_tokens_replaced CHECK (
            replaced_by_hash IS NULL OR replaced_by_hash ~ {HASH_RE})
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rate_limits (
        user_id INTEGER NOT NULL,
        window_start TIMESTAMPTZ NOT NULL,
        count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, window_start)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_attempts (
        subject_type VARCHAR(20) NOT NULL,
        subject VARCHAR(255) NOT NULL,
        window_start TIMESTAMPTZ NOT NULL,
        count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (subject_type, subject, window_start),
        CONSTRAINT ck_auth_attempts_subject_type CHECK (subject_type IN ('account', 'ip'))
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS export_files (
        token_hash CHAR(64) PRIMARY KEY,
        organization_id INTEGER NOT NULL REFERENCES organizations(id),
        user_id INTEGER NOT NULL,
        content BYTEA NOT NULL,
        media_type VARCHAR(100) NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        downloaded_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_export_files_hash CHECK (token_hash ~ {HASH_RE}),
        CONSTRAINT fk_export_files_user FOREIGN KEY (organization_id, user_id)
            REFERENCES users (organization_id, id)
    )
    """,
]

INDEX_SQL = [
    # Per-tenant chain position. Events without a tenant are not chained.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_audit_events_org_seq "
    "ON audit_events (organization_id, seq) WHERE organization_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_audit_events_org_est_occurred "
    "ON audit_events (organization_id, establishment_id, occurred_at)",
    "CREATE INDEX IF NOT EXISTS ix_audit_events_org_resource "
    "ON audit_events (organization_id, resource_type, resource_id)",
    "CREATE INDEX IF NOT EXISTS ix_idempotency_keys_created ON idempotency_keys (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_oauth_grants_user ON oauth_grants (organization_id, user_id)",
    "CREATE INDEX IF NOT EXISTS ix_oauth_grants_client ON oauth_grants (client_id)",
    "CREATE INDEX IF NOT EXISTS ix_oauth_codes_grant ON oauth_codes (grant_id)",
    "CREATE INDEX IF NOT EXISTS ix_oauth_codes_expires ON oauth_codes (expires_at)",
    "CREATE INDEX IF NOT EXISTS ix_oauth_refresh_tokens_grant ON oauth_refresh_tokens (grant_id)",
    "CREATE INDEX IF NOT EXISTS ix_oauth_refresh_tokens_family ON oauth_refresh_tokens (family_id)",
    "CREATE INDEX IF NOT EXISTS ix_rate_limits_window ON rate_limits (window_start)",
    "CREATE INDEX IF NOT EXISTS ix_auth_attempts_window ON auth_attempts (window_start)",
    "CREATE INDEX IF NOT EXISTS ix_export_files_expires ON export_files (expires_at)",
]


def upgrade() -> None:
    for statement in CREATE_TABLES_SQL:
        op.execute(statement)
    for statement in INDEX_SQL:
        op.execute(statement)


def downgrade() -> None:
    # Additive migration: nothing is removed, to avoid destroying audit and
    # OAuth data.
    pass
