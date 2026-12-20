BEGIN;

ALTER TABLE change_requests
    DROP COLUMN IF EXISTS before_source,
    DROP COLUMN IF EXISTS after_source;

COMMIT;
