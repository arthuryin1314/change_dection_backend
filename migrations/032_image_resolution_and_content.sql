BEGIN;

ALTER TABLE images
    ALTER COLUMN resolution TYPE NUMERIC,
    ADD COLUMN IF NOT EXISTS resolution_x NUMERIC,
    ADD COLUMN IF NOT EXISTS resolution_y NUMERIC,
    ADD COLUMN IF NOT EXISTS legacy_layer_name TEXT,
    ADD COLUMN IF NOT EXISTS content_version VARCHAR(32),
    ADD COLUMN IF NOT EXISTS content_file_identity JSON,
    ADD COLUMN IF NOT EXISTS content_mask_sha256 VARCHAR(64),
    ADD COLUMN IF NOT EXISTS content_mask_identity JSON;

UPDATE images SET resolution_x = resolution, resolution_y = resolution
WHERE resolution IS NOT NULL AND resolution_x IS NULL AND resolution_y IS NULL;

-- Preserve the old preview lookup independently from the managed layers used by cleanup.
UPDATE images SET legacy_layer_name = replace(region_code || '_' || image_name || '_' || id, ' ', '_')
WHERE coalesce(layer_name, '') = '' AND coalesce(wms_url, '') = ''
  AND legacy_layer_name IS NULL
  AND btrim(region_code) <> '' AND btrim(image_name) <> '';

-- A legacy digest without verified file identity cannot attest to the current source.
-- Verify original files and optional masks through the image content service before setting versions.

COMMIT;
