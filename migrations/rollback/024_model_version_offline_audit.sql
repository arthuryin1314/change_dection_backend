BEGIN;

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

ALTER TABLE system_model_versions
    DROP COLUMN IF EXISTS offlined_by,
    DROP COLUMN IF EXISTS offlined_at;

COMMIT;
