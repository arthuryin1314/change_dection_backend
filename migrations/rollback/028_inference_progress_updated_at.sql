BEGIN;

ALTER TABLE inference_jobs DROP COLUMN IF EXISTS progress_updated_at;
ALTER TABLE inference_jobs DROP COLUMN IF EXISTS last_execution_stage;

COMMIT;
