BEGIN;

-- Leave existing images unknown. This migration does not read TIFFs or copy confirmed form values.
ALTER TABLE images ADD COLUMN IF NOT EXISTS source_metadata JSON;

COMMIT;
