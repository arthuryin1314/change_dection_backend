BEGIN;

DROP TABLE IF EXISTS inference_worker_status;
ALTER TABLE inference_jobs DROP COLUMN IF EXISTS runtime_identity;
ALTER TABLE inference_jobs DROP CONSTRAINT IF EXISTS ck_inference_jobs_execution_stage;
UPDATE inference_jobs SET execution_stage = NULL WHERE execution_stage = 'RECOVERING';
ALTER TABLE inference_jobs ADD CONSTRAINT ck_inference_jobs_execution_stage
    CHECK (execution_stage IN ('PREPARING', 'INFERENCING'));

COMMIT;
