BEGIN;

ALTER TABLE inference_jobs DROP COLUMN IF EXISTS progress_updated_at;

COMMIT;
