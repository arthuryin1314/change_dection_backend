-- No legacy result identity is rewritten. Jobs retain their immutable version.
CREATE TABLE IF NOT EXISTS inference_jobs (
    id VARCHAR(32) PRIMARY KEY,
    result_id VARCHAR(32) NOT NULL UNIQUE REFERENCES classification_results(id) ON DELETE CASCADE,
    version_id INTEGER NOT NULL REFERENCES system_model_versions(id) ON DELETE RESTRICT,
    image_path TEXT NOT NULL,
    status VARCHAR(16) NOT NULL,
    container_name VARCHAR(80), worker_id VARCHAR(32),
    gpu_devices JSON NOT NULL DEFAULT '[]', failure JSON,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(), started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ,
    CONSTRAINT ck_inference_jobs_status CHECK (status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'TIMEOUT'))
);
CREATE INDEX IF NOT EXISTS ix_inference_jobs_status ON inference_jobs(status);
