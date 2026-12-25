BEGIN;

ALTER TABLE system_model_versions
    ADD COLUMN IF NOT EXISTS offlined_by INTEGER,
    ADD COLUMN IF NOT EXISTS offlined_at TIMESTAMPTZ;

CREATE OR REPLACE FUNCTION enforce_system_model_version_identity() RETURNS trigger AS $$
BEGIN
    IF (to_jsonb(NEW) - ARRAY['status', 'image_digest', 'offlined_by', 'offlined_at']) IS DISTINCT FROM
       (to_jsonb(OLD) - ARRAY['status', 'image_digest', 'offlined_by', 'offlined_at']) THEN
        RAISE EXCEPTION 'model version identity is immutable' USING ERRCODE = '23514';
    END IF;
    IF OLD.image_digest IS NOT NULL AND NEW.image_digest IS DISTINCT FROM OLD.image_digest THEN
        RAISE EXCEPTION 'validated image identity is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

COMMIT;
