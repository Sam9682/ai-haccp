from sqlalchemy import Column, Integer, BigInteger, SmallInteger, String, DateTime, Boolean, Text, DECIMAL, Date, Time, ForeignKey, JSON, LargeBinary, CHAR, PrimaryKeyConstraint, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, ARRAY, UUID
from sqlalchemy.orm import declarative_base
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func, false
from database import Base

class Organization(Base):
    __tablename__ = "organizations"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    type = Column(String(50), nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    name = Column(String(255), nullable=False)
    role = Column(String(50), nullable=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    is_active = Column(Boolean, default=True)
    # MCP (ChatGPT) scopes the user may grant; NULL = all, "" = none (migration 0009)
    mcp_scopes = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    
    organization = relationship("Organization")

class UsageLog(Base):
    __tablename__ = "usage_logs"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    action_type = Column(String(100), nullable=False)
    resource_used = Column(DECIMAL(10,6), nullable=False)
    execution_time = Column(DECIMAL(10,6))
    meta_data = Column(JSON)
    created_at = Column(DateTime, server_default=func.now())

class Product(Base):
    __tablename__ = "products"
    
    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    name = Column(String(255), nullable=False)
    category = Column(String(100))
    allergens = Column(JSON)
    shelf_life_days = Column(Integer)
    storage_temp_min = Column(DECIMAL(5,2))
    storage_temp_max = Column(DECIMAL(5,2))
    created_at = Column(DateTime, server_default=func.now())

class Supplier(Base):
    __tablename__ = "suppliers"
    
    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    name = Column(String(255), nullable=False)
    contact_info = Column(JSON)
    certification_status = Column(String(50))
    risk_level = Column(Integer, default=1)
    created_at = Column(DateTime, server_default=func.now())

class TemperatureLog(Base):
    __tablename__ = "temperature_logs"
    
    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    location = Column(String(255), nullable=False)
    temperature = Column(DECIMAL(5,2), nullable=False)
    recorded_by = Column(Integer, ForeignKey("users.id"))
    equipment_id = Column(String(100))
    is_within_limits = Column(Boolean)
    created_at = Column(DateTime, server_default=func.now())
    # Columns added by migration 0003. Nullable, no default. The composite
    # foreign keys live in the migration, not here, so create_all stays valid.
    establishment_id = Column(Integer)
    equipment_ref_id = Column(Integer)
    policy_id = Column(Integer)
    policy_version = Column(Integer)
    measured_date = Column(Date)
    measured_time = Column(Time)
    measured_at = Column(DateTime(timezone=True))
    recorded_at = Column(DateTime(timezone=True))
    source = Column(String(20))
    compliant = Column(Boolean)
    threshold_min = Column(DECIMAL(5,2))
    threshold_max = Column(DECIMAL(5,2))
    deviation = Column(DECIMAL(5,2))
    supersedes_id = Column(Integer)
    is_governed = Column(Boolean)
    idempotency_key_id = Column(Integer)

class CleaningRecord(Base):
    __tablename__ = "cleaning_records"
    
    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    area = Column(String(255), nullable=False)
    cleaning_type = Column(String(100))
    products_used = Column(JSON)
    performed_by = Column(Integer, ForeignKey("users.id"))
    verified_by = Column(Integer, ForeignKey("users.id"))
    notes = Column(Text)
    created_at = Column(DateTime, server_default=func.now())
    # Columns added by migration 0003 (nullable, no default).
    establishment_id = Column(Integer)
    zone_id = Column(Integer)
    policy_id = Column(Integer)
    policy_version = Column(Integer)
    measured_date = Column(Date)
    measured_time = Column(Time)
    measured_at = Column(DateTime(timezone=True))
    recorded_at = Column(DateTime(timezone=True))
    result = Column(String(20))
    observations = Column(Text)
    source = Column(String(20))
    supersedes_id = Column(Integer)
    is_governed = Column(Boolean)
    idempotency_key_id = Column(Integer)
    
    performer = relationship("User", foreign_keys=[performed_by])
    verifier = relationship("User", foreign_keys=[verified_by])

class BatchTracking(Base):
    __tablename__ = "batch_tracking"
    
    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    batch_number = Column(String(255), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"))
    supplier_id = Column(Integer, ForeignKey("suppliers.id"))
    production_date = Column(Date)
    expiry_date = Column(Date)
    location = Column(String(255))
    status = Column(String(50))
    created_at = Column(DateTime, server_default=func.now())

class Incident(Base):
    __tablename__ = "incidents"
    
    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    title = Column(String(255), nullable=False)
    description = Column(Text)
    severity = Column(String(50))
    category = Column(String(100))
    reported_by = Column(Integer, ForeignKey("users.id"))
    status = Column(String(50), default="open")
    root_cause = Column(Text)
    corrective_actions = Column(Text)
    created_at = Column(DateTime, server_default=func.now())
    resolved_at = Column(DateTime)
    # Columns added by migration 0003 (nullable, no default).
    establishment_id = Column(Integer)
    source_record_type = Column(String(20))
    source_record_id = Column(Integer)
    deviation = Column(DECIMAL(5,2))
    closed_by = Column(Integer)
    closed_at = Column(DateTime(timezone=True))
    closure_treatment = Column(Text)
    has_corrective_action = Column(Boolean)
    is_governed = Column(Boolean)

class CleaningPlan(Base):
    __tablename__ = "cleaning_plans"
    
    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    name = Column(String(255), nullable=False)
    description = Column(Text)
    rooms = Column(JSON)
    cleaning_frequency = Column(String(50), nullable=False)
    estimated_duration = Column(Integer)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

class RoomCleaning(Base):
    __tablename__ = "room_cleanings"
    
    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    cleaning_plan_id = Column(Integer, ForeignKey("cleaning_plans.id"))
    room_name = Column(String(255), nullable=False)
    cleaned_by = Column(Integer, ForeignKey("users.id"))
    notes = Column(Text)
    cleaned_at = Column(DateTime, server_default=func.now())
    
    cleaning_plan = relationship("CleaningPlan")
    user = relationship("User")

class Configuration(Base):
    __tablename__ = "configuration"
    
    id = Column(Integer, primary_key=True, index=True)
    parameter = Column(String(255), nullable=False, unique=True)
    value = Column(String(1000), nullable=False)
    parent_parameter = Column(String(255))
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

class MaterialReception(Base):
    __tablename__ = "material_receptions"
    
    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    supplier_id = Column(Integer, ForeignKey("suppliers.id"))
    product_name = Column(String(255), nullable=False)
    category = Column(String(100), nullable=False)
    barcode = Column(String(255))
    quantity = Column(DECIMAL(10,2), nullable=False)
    unit = Column(String(50), nullable=False)
    expiry_date = Column(Date)
    batch_number = Column(String(255))
    temperature_on_arrival = Column(DECIMAL(5,2))
    quality_notes = Column(Text)
    image_path = Column(String(500))
    ai_analysis = Column(JSON)
    received_by = Column(Integer, ForeignKey("users.id"))
    received_at = Column(DateTime, server_default=func.now())
    
    supplier = relationship("Supplier")
    user = relationship("User")

class UserTemperatureRange(Base):
    __tablename__ = "user_temperature_ranges"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), unique=True, nullable=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    refrigerated_min = Column(DECIMAL(5,2), nullable=True)
    refrigerated_max = Column(DECIMAL(5,2), nullable=True)
    frozen_min = Column(DECIMAL(5,2), nullable=True)
    frozen_max = Column(DECIMAL(5,2), nullable=True)
    ambient_min = Column(DECIMAL(5,2), nullable=True)
    ambient_max = Column(DECIMAL(5,2), nullable=True)
    # Added by migration 0004. A category is unconfirmed while its limits are
    # the former defaults and nobody has confirmed them.
    refrigerated_unconfirmed = Column(Boolean, nullable=False, default=False, server_default='0')
    frozen_unconfirmed = Column(Boolean, nullable=False, default=False, server_default='0')
    ambient_unconfirmed = Column(Boolean, nullable=False, default=False, server_default='0')
    confirmed_by = Column(Integer, ForeignKey("users.id"))
    confirmed_at = Column(DateTime)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    
    user = relationship("User", foreign_keys=[user_id])
    organization = relationship("Organization")


# ---------------------------------------------------------------------------
# Tables created by Alembic revisions 0002, 0003 and 0005.
#
# They use their own declarative base, so Base.metadata.create_all (the legacy
# path in database.init_database) never creates them. Schema for these tables
# comes only from the migrations, which also hold the composite foreign keys
# and row-level security. The mappings below describe the columns for the
# service layer and carry no ForeignKey objects.
# ---------------------------------------------------------------------------
MigratedBase = declarative_base()

_JSON = JSON().with_variant(JSONB(), "postgresql")
_TS = DateTime(timezone=True)


class Establishment(MigratedBase):
    __tablename__ = "establishments"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    name = Column(String(255), nullable=False)
    timezone = Column(String(64), nullable=False, server_default="Europe/Paris")
    created_at = Column(_TS, nullable=False, server_default=func.now())
    updated_at = Column(_TS, nullable=False, server_default=func.now())


class Membership(MigratedBase):
    __tablename__ = "memberships"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    user_id = Column(Integer, nullable=False)
    establishment_id = Column(Integer)  # NULL: tenant-wide membership
    role = Column(String(20), nullable=False)  # client_admin | manager | operator
    can_export = Column(Boolean, nullable=False, server_default=false())
    active = Column(Boolean, nullable=False, server_default="true")
    created_by = Column(Integer)
    created_at = Column(_TS, nullable=False, server_default=func.now())


class Equipment(MigratedBase):
    __tablename__ = "equipment"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    establishment_id = Column(Integer, nullable=False)
    name = Column(String(255), nullable=False)
    name_norm = Column(String(255), nullable=False)
    type = Column(String(50))
    active = Column(Boolean, nullable=False, server_default="true")
    created_at = Column(_TS, nullable=False, server_default=func.now())


class EquipmentAlias(MigratedBase):
    __tablename__ = "equipment_aliases"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    establishment_id = Column(Integer, nullable=False)
    equipment_id = Column(Integer, nullable=False)
    alias = Column(String(255), nullable=False)
    alias_norm = Column(String(255), nullable=False)


class TemperaturePolicy(MigratedBase):
    """Versioned thresholds. Rows are inserted, never updated."""
    __tablename__ = "temperature_policies"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    establishment_id = Column(Integer, nullable=False)
    equipment_id = Column(Integer, nullable=False)
    version = Column(Integer, nullable=False)
    min_c = Column(DECIMAL(5, 2))
    max_c = Column(DECIMAL(5, 2))
    unit = Column(String(10), nullable=False, server_default="C")
    status = Column(String(30), nullable=False)  # confirmed | unconfirmed_default
    source = Column(String(30), nullable=False)  # user | legacy_confirmed
    entered_by = Column(Integer)
    entered_at = Column(_TS, nullable=False, server_default=func.now())
    confirmed_by = Column(Integer)
    confirmed_at = Column(_TS)


class CleaningZone(MigratedBase):
    __tablename__ = "cleaning_zones"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    establishment_id = Column(Integer, nullable=False)
    name = Column(String(255), nullable=False)
    description = Column(Text)
    active = Column(Boolean, nullable=False, server_default="true")


class CleaningPolicy(MigratedBase):
    __tablename__ = "cleaning_policies"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    establishment_id = Column(Integer, nullable=False)
    zone_id = Column(Integer, nullable=False)
    version = Column(Integer, nullable=False)
    frequency_type = Column(String(50), nullable=False)
    frequency_params = Column(_JSON)
    protocol = Column(Text)
    entered_by = Column(Integer)
    entered_at = Column(_TS, nullable=False, server_default=func.now())


class ControlSchedule(MigratedBase):
    __tablename__ = "control_schedules"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    establishment_id = Column(Integer, nullable=False)
    version = Column(Integer, nullable=False)
    working_days = Column(ARRAY(SmallInteger).with_variant(JSON(), "sqlite"))
    opening_hours = Column(_JSON)
    exceptions = Column(_JSON)
    temperature_slots = Column(_JSON)
    tolerance_minutes = Column(Integer)
    entered_by = Column(Integer)
    entered_at = Column(_TS, nullable=False, server_default=func.now())


class CorrectiveAction(MigratedBase):
    __tablename__ = "corrective_actions"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    establishment_id = Column(Integer, nullable=False)
    incident_id = Column(Integer, nullable=False)
    description = Column(Text, nullable=False)
    product_disposition = Column(String(100))
    verification_record_type = Column(String(20))  # temperature | cleaning
    verification_record_id = Column(Integer)
    performed_at = Column(_TS)
    declared_by = Column(Integer)
    declared_at = Column(_TS, nullable=False, server_default=func.now())


class RecordCorrection(MigratedBase):
    __tablename__ = "record_corrections"

    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, nullable=False)
    establishment_id = Column(Integer, nullable=False)
    record_type = Column(String(20), nullable=False)  # temperature | cleaning
    original_id = Column(Integer, nullable=False)
    correction_id = Column(Integer, nullable=False)
    reason = Column(Text, nullable=False)
    corrected_by = Column(Integer)
    corrected_at = Column(_TS, nullable=False, server_default=func.now())


class AuditEvent(MigratedBase):
    __tablename__ = "audit_events"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    organization_id = Column(Integer)
    establishment_id = Column(Integer)
    seq = Column(BigInteger, nullable=False)
    actor_user_id = Column(Integer)
    client_id = Column(String(255))
    action = Column(String(100), nullable=False)
    resource_type = Column(String(100))
    resource_id = Column(String(100))
    request_id = Column(String(100))
    result = Column(String(50), nullable=False)
    details = Column(_JSON, nullable=False, server_default="{}")
    occurred_at = Column(_TS, nullable=False, server_default=func.now())
    prev_hash = Column(CHAR(64))
    hash = Column(CHAR(64))


class IdempotencyKey(MigratedBase):
    __tablename__ = "idempotency_keys"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    organization_id = Column(Integer, nullable=False)
    operation = Column(String(100), nullable=False)
    key = Column(String(255), nullable=False)
    fingerprint = Column(CHAR(64), nullable=False)
    response = Column(_JSON)
    created_at = Column(_TS, nullable=False, server_default=func.now())

    __table_args__ = (UniqueConstraint("organization_id", "operation", "key"),)


class OAuthClient(MigratedBase):
    __tablename__ = "oauth_clients"

    client_id = Column(String(255), primary_key=True)
    client_name = Column(String(255), nullable=False)
    redirect_uris = Column(_JSON, nullable=False)
    scopes = Column(Text, nullable=False, server_default="")
    token_endpoint_auth_method = Column(String(20), nullable=False, server_default="none")
    registration = Column(String(20), nullable=False, server_default="preregistered")
    active = Column(Boolean, nullable=False, server_default="true")
    created_at = Column(_TS, nullable=False, server_default=func.now())


class OAuthGrant(MigratedBase):
    __tablename__ = "oauth_grants"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    organization_id = Column(Integer, nullable=False)
    user_id = Column(Integer, nullable=False)
    client_id = Column(String(255), nullable=False)
    scopes = Column(Text, nullable=False)
    created_at = Column(_TS, nullable=False, server_default=func.now())
    revoked_at = Column(_TS)
    revoke_reason = Column(String(100))


class OAuthCode(MigratedBase):
    """Authorization code, stored only as a SHA-256 hex digest."""
    __tablename__ = "oauth_codes"

    code_hash = Column(CHAR(64), primary_key=True)
    grant_id = Column(BigInteger, nullable=False)
    client_id = Column(String(255), nullable=False)
    redirect_uri = Column(Text, nullable=False)
    code_challenge = Column(String(128), nullable=False)
    code_challenge_method = Column(String(10), nullable=False, server_default="S256")
    resource = Column(Text)
    expires_at = Column(_TS, nullable=False)
    used_at = Column(_TS)
    created_at = Column(_TS, nullable=False, server_default=func.now())


class OAuthRefreshToken(MigratedBase):
    """Refresh token, stored only as a SHA-256 hex digest."""
    __tablename__ = "oauth_refresh_tokens"

    token_hash = Column(CHAR(64), primary_key=True)
    grant_id = Column(BigInteger, nullable=False)
    family_id = Column(UUID(as_uuid=False).with_variant(String(36), "sqlite"), nullable=False)
    expires_at = Column(_TS, nullable=False)
    used_at = Column(_TS)
    revoked_at = Column(_TS)
    replaced_by_hash = Column(CHAR(64))
    created_at = Column(_TS, nullable=False, server_default=func.now())


class RateLimit(MigratedBase):
    __tablename__ = "rate_limits"

    user_id = Column(Integer, nullable=False)
    window_start = Column(_TS, nullable=False)
    count = Column(Integer, nullable=False, server_default="0")

    __table_args__ = (PrimaryKeyConstraint("user_id", "window_start"),)


class AuthAttempt(MigratedBase):
    __tablename__ = "auth_attempts"

    subject_type = Column(String(20), nullable=False)  # account | ip
    subject = Column(String(255), nullable=False)
    window_start = Column(_TS, nullable=False)
    count = Column(Integer, nullable=False, server_default="0")

    __table_args__ = (PrimaryKeyConstraint("subject_type", "subject", "window_start"),)


class ExportFile(MigratedBase):
    __tablename__ = "export_files"

    token_hash = Column(CHAR(64), primary_key=True)
    organization_id = Column(Integer, nullable=False)
    user_id = Column(Integer, nullable=False)
    content = Column(LargeBinary, nullable=False)
    media_type = Column(String(100), nullable=False)
    expires_at = Column(_TS, nullable=False)
    downloaded_at = Column(_TS)
    created_at = Column(_TS, nullable=False, server_default=func.now())
