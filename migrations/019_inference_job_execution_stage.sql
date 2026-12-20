BEGIN;

ALTER TABLE inference_jobs ADD COLUMN IF NOT EXISTS execution_stage VARCHAR(16)
    CONSTRAINT ck_inference_jobs_execution_stage CHECK (execution_stage IN ('PREPARING', 'INFERENCING'));

COMMIT;
