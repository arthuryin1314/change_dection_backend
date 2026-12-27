BEGIN;

ALTER TABLE inference_jobs ADD COLUMN IF NOT EXISTS runtime_identity JSONB;
ALTER TABLE inference_jobs DROP CONSTRAINT IF EXISTS ck_inference_jobs_execution_stage;
ALTER TABLE inference_jobs ADD CONSTRAINT ck_inference_jobs_execution_stage
    CHECK (execution_stage IN ('PREPARING', 'INFERENCING', 'RECOVERING'));

CREATE TABLE IF NOT EXISTS inference_worker_status (
    worker_id VARCHAR(32) PRIMARY KEY,
    heartbeat_at TIMESTAMPTZ NOT NULL,
    stopped BOOLEAN NOT NULL
);

COMMIT;
