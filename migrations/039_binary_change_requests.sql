ALTER TABLE binary_change_results
    DROP CONSTRAINT IF EXISTS uq_binary_change_results_identity,
    ADD COLUMN IF NOT EXISTS succeeded_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS ix_binary_change_results_identity
    ON binary_change_results (user_id, identity_sha256);

UPDATE binary_change_results AS result
SET succeeded_at = COALESCE(job.finished_at, job.started_at, job.created_at)
FROM inference_jobs AS job
WHERE job.binary_result_id = result.id AND job.status = 'SUCCEEDED' AND result.succeeded_at IS NULL;

CREATE TABLE IF NOT EXISTS binary_change_requests (
    user_id BIGINT NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    request_id UUID NOT NULL,
    fingerprint VARCHAR(64),
    result_id VARCHAR(32),
    personal_task_id INTEGER,
    attempt_no INTEGER,
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    selection JSON,
    rejection JSON,
    PRIMARY KEY (user_id, request_id)
);

CREATE INDEX IF NOT EXISTS ix_binary_change_requests_result ON binary_change_requests (user_id, result_id);
CREATE INDEX IF NOT EXISTS ix_binary_change_requests_task
    ON binary_change_requests (user_id, personal_task_id, attempt_no);
CREATE UNIQUE INDEX IF NOT EXISTS uq_binary_change_requests_attempt_receipt
    ON binary_change_requests (personal_task_id, attempt_no) WHERE is_primary;
