BEGIN;
ALTER TABLE system_model_versions ADD COLUMN IF NOT EXISTS package_sha256 VARCHAR(64);
ALTER TABLE system_model_versions ADD COLUMN IF NOT EXISTS manifest_sha256 VARCHAR(64);
ALTER TABLE system_model_versions ADD COLUMN IF NOT EXISTS dependency_sha256 VARCHAR(64);
ALTER TABLE system_model_versions ADD COLUMN IF NOT EXISTS manifest JSON;
ALTER TABLE system_model_versions ADD COLUMN IF NOT EXISTS storage_key VARCHAR(32);
ALTER TABLE system_model_versions ADD COLUMN IF NOT EXISTS asset_index JSON NOT NULL DEFAULT '[]';

CREATE OR REPLACE FUNCTION enforce_system_model_version_identity() RETURNS trigger AS $$
BEGIN
    IF (to_jsonb(NEW) - ARRAY['status', 'image_digest']) IS DISTINCT FROM
       (to_jsonb(OLD) - ARRAY['status', 'image_digest']) THEN
        RAISE EXCEPTION 'model version identity is immutable' USING ERRCODE = '23514';
    END IF;
    IF OLD.image_digest IS NOT NULL AND NEW.image_digest IS DISTINCT FROM OLD.image_digest THEN
        RAISE EXCEPTION 'validated image identity is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS system_model_version_identity_immutable ON system_model_versions;
CREATE TRIGGER system_model_version_identity_immutable
BEFORE UPDATE ON system_model_versions FOR EACH ROW
EXECUTE FUNCTION enforce_system_model_version_identity();
COMMIT;
