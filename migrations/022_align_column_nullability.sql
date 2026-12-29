BEGIN;

ALTER TABLE images
    ALTER COLUMN user_id SET NOT NULL,
    ALTER COLUMN image_name SET NOT NULL;

ALTER TABLE IF EXISTS boundary_files
    ALTER COLUMN image_id SET NOT NULL;

DO $$ BEGIN
    IF to_regclass(format('%I.model_library', current_schema())) IS NOT NULL THEN
        ALTER TABLE model_library ALTER COLUMN description DROP NOT NULL;
    END IF;
END $$;

COMMIT;
