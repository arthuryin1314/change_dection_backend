BEGIN;

-- Back up saved names, account preferences and imported catalogs before rolling back.
DROP TABLE IF EXISTS image_metadata_preferences;
DROP TABLE IF EXISTS administrative_divisions;
ALTER TABLE images DROP COLUMN IF EXISTS region_name;

COMMIT;
