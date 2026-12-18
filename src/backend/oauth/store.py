"""SQLAlchemy Core definitions of the OAuth tables (migration 0005).

These mirror the DDL in ``migrations/versions/0005_audit_idempotency_oauth.py``.
They exist so the OAuth service can build portable statements. The migration
stays the source of truth for the production schema.
"""
import sqlalchemy as sa

metadata = sa.MetaData()

_BigId = sa.BigInteger().with_variant(sa.Integer, "sqlite")
_Ts = sa.DateTime(timezone=True)

oauth_clients = sa.Table(
    "oauth_clients", metadata,
    sa.Column("client_id", sa.String(255), primary_key=True),
    sa.Column("client_name", sa.String(255), nullable=False),
    sa.Column("redirect_uris", sa.JSON, nullable=False),
    sa.Column("scopes", sa.Text, nullable=False, server_default=""),
    sa.Column("token_endpoint_auth_method", sa.String(20), nullable=False, server_default="none"),
    sa.Column("registration", sa.String(20), nullable=False, server_default="preregistered"),
    sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column("created_at", _Ts, nullable=False, server_default=sa.func.now()),
)

oauth_grants = sa.Table(
    "oauth_grants", metadata,
    sa.Column("id", _BigId, primary_key=True, autoincrement=True),
    sa.Column("organization_id", sa.Integer, nullable=False),
    sa.Column("user_id", sa.Integer, nullable=False),
    sa.Column("client_id", sa.String(255), nullable=False),
    sa.Column("scopes", sa.Text, nullable=False),
    sa.Column("created_at", _Ts, nullable=False, server_default=sa.func.now()),
    sa.Column("revoked_at", _Ts),
    sa.Column("revoke_reason", sa.String(100)),
)

# Subset of audit_events (migration 0005) that the auth server writes. Used for
# tenant-less events and for the SQLite test database. On PostgreSQL, events of a
# known tenant go through services.audit.write_event (hash chain).
audit_events = sa.Table(
    "audit_events", metadata,
    sa.Column("id", _BigId, primary_key=True, autoincrement=True),
    sa.Column("organization_id", sa.Integer),
    sa.Column("establishment_id", sa.Integer),
    sa.Column("seq", sa.BigInteger().with_variant(sa.Integer, "sqlite"), nullable=False,
              server_default="0"),
    sa.Column("actor_user_id", sa.Integer),
    sa.Column("client_id", sa.String(255)),
    sa.Column("action", sa.String(100), nullable=False),
    sa.Column("resource_type", sa.String(100)),
    sa.Column("resource_id", sa.String(255)),
    sa.Column("request_id", sa.String(64)),
    sa.Column("result", sa.String(20), nullable=False),
    sa.Column("details", sa.JSON, nullable=False),
    sa.Column("occurred_at", _Ts, nullable=False),
    sa.Column("prev_hash", sa.String(64)),
    sa.Column("hash", sa.String(64)),
    # No RETURNING: the insert policy of haccp_auth hides the row it just wrote.
    implicit_returning=False,
)

oauth_codes = sa.Table(
    "oauth_codes", metadata,
    sa.Column("code_hash", sa.String(64), primary_key=True),
    sa.Column("grant_id", _BigId, nullable=False),
    sa.Column("client_id", sa.String(255), nullable=False),
    sa.Column("redirect_uri", sa.Text, nullable=False),
    sa.Column("code_challenge", sa.String(128), nullable=False),
    sa.Column("code_challenge_method", sa.String(10), nullable=False, server_default="S256"),
    sa.Column("resource", sa.Text),
    sa.Column("expires_at", _Ts, nullable=False),
    sa.Column("used_at", _Ts),
    sa.Column("created_at", _Ts, nullable=False, server_default=sa.func.now()),
)

oauth_refresh_tokens = sa.Table(
    "oauth_refresh_tokens", metadata,
    sa.Column("token_hash", sa.String(64), primary_key=True),
    sa.Column("grant_id", _BigId, nullable=False),
    sa.Column("family_id", sa.String(36), nullable=False),
    sa.Column("expires_at", _Ts, nullable=False),
    sa.Column("used_at", _Ts),
    sa.Column("revoked_at", _Ts),
    sa.Column("replaced_by_hash", sa.String(64)),
    sa.Column("created_at", _Ts, nullable=False, server_default=sa.func.now()),
)

# SSO tables (migration 0007). users(id) is not part of this metadata, so the
# foreign key to users is left to the migration.
sso_identities = sa.Table(
    "sso_identities", metadata,
    sa.Column("id", _BigId, primary_key=True, autoincrement=True),
    sa.Column("provider", sa.Text, nullable=False, server_default="agentic-ai"),
    sa.Column("subject", sa.Text, nullable=False),
    sa.Column("user_id", sa.Integer, nullable=False),
    sa.Column("created_by", sa.Integer),
    sa.Column("created_at", _Ts, nullable=False, server_default=sa.func.now()),
    sa.UniqueConstraint("provider", "subject", name="uq_sso_identities_provider_subject"),
    sa.UniqueConstraint("provider", "user_id", name="uq_sso_identities_provider_user"),
)
sso_state_used = sa.Table(
    "sso_state_used", metadata,
    sa.Column("nonce_hash", sa.Text, primary_key=True),
    sa.Column("expires_at", _Ts, nullable=False),
)
