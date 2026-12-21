BEGIN;

ALTER TABLE inference_jobs DROP COLUMN IF EXISTS execution_stage;

COMMIT;
