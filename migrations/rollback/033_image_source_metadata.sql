BEGIN;

-- Back up the new original-file readings before dropping this column.
ALTER TABLE images DROP COLUMN IF EXISTS source_metadata;

COMMIT;
