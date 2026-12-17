-- Migration to add user-specific temperature ranges

-- Create user_temperature_ranges table
CREATE TABLE user_temperature_ranges (
    id SERIAL PRIMARY KEY,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    organization_id INTEGER REFERENCES organizations(id) ON DELETE CASCADE,
    -- No silent default limits: NULL means "not configured / not confirmed".
    -- Confirmation columns (*_unconfirmed, confirmed_by, confirmed_at) are added by Alembic 0004.
    refrigerated_min DECIMAL(5,2) DEFAULT NULL,
    refrigerated_max DECIMAL(5,2) DEFAULT NULL,
    frozen_min DECIMAL(5,2) DEFAULT NULL,
    frozen_max DECIMAL(5,2) DEFAULT NULL,
    ambient_min DECIMAL(5,2) DEFAULT NULL,
    ambient_max DECIMAL(5,2) DEFAULT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id)
);

-- Create index for performance
CREATE INDEX idx_user_temp_ranges_user ON user_temperature_ranges(user_id);
CREATE INDEX idx_user_temp_ranges_org ON user_temperature_ranges(organization_id);

-- Create one row per existing user with NULL limits (each user must set and confirm their own limits)
INSERT INTO user_temperature_ranges (user_id, organization_id)
SELECT id, organization_id FROM users WHERE is_active = true;