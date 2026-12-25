BEGIN;

ALTER TABLE images
    ALTER COLUMN user_id SET NOT NULL,
    ALTER COLUMN image_name SET NOT NULL;

ALTER TABLE boundary_files
    ALTER COLUMN image_id SET NOT NULL;

ALTER TABLE model_library
    ALTER COLUMN description DROP NOT NULL;

COMMIT;
