BEGIN;

ALTER TABLE inference_jobs ADD COLUMN IF NOT EXISTS progress_updated_at timestamptz;
ALTER TABLE inference_jobs ADD COLUMN IF NOT EXISTS last_execution_stage varchar(16);
ALTER TABLE inference_jobs DROP CONSTRAINT IF EXISTS ck_inference_jobs_last_stage;
ALTER TABLE inference_jobs ADD CONSTRAINT ck_inference_jobs_last_stage
    CHECK (last_execution_stage IN ('PREPARING', 'INFERENCING'));

UPDATE inference_jobs
SET progress_updated_at = coalesce(finished_at, started_at, created_at)
WHERE progress_updated_at IS NULL;

UPDATE inference_jobs SET last_execution_stage = execution_stage
WHERE last_execution_stage IS NULL AND execution_stage IN ('PREPARING', 'INFERENCING');

ALTER TABLE inference_jobs ALTER COLUMN progress_updated_at SET DEFAULT now();
ALTER TABLE inference_jobs ALTER COLUMN progress_updated_at SET NOT NULL;

COMMIT;
