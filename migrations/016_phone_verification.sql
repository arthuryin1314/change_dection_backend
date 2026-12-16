BEGIN;

ALTER TABLE user_info
    ADD COLUMN IF NOT EXISTS phone_verified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS phone_binding_version BIGINT NOT NULL DEFAULT 1;

CREATE OR REPLACE FUNCTION refresh_user_phone_binding() RETURNS trigger AS $$
BEGIN
    NEW.phone_binding_version := OLD.phone_binding_version + 1;
    IF NEW.phone_verified_at IS NOT DISTINCT FROM OLD.phone_verified_at THEN
        NEW.phone_verified_at := NULL;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS user_phone_binding_changed ON user_info;
CREATE TRIGGER user_phone_binding_changed
BEFORE UPDATE ON user_info FOR EACH ROW
WHEN (NEW.phone IS DISTINCT FROM OLD.phone)
EXECUTE FUNCTION refresh_user_phone_binding();

COMMIT;
