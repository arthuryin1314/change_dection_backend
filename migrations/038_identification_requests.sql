CREATE TABLE IF NOT EXISTS identification_requests (
    user_id BIGINT NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    request_id UUID NOT NULL,
    fingerprint VARCHAR(64),
    result_id VARCHAR(32),
    task_id INTEGER,
    attempt_no INTEGER,
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    selection JSON,
    rejection JSON,
    PRIMARY KEY (user_id, request_id)
);

CREATE INDEX IF NOT EXISTS ix_identification_requests_result ON identification_requests (user_id, result_id);
CREATE INDEX IF NOT EXISTS ix_identification_requests_task ON identification_requests (user_id, task_id, attempt_no);
CREATE UNIQUE INDEX IF NOT EXISTS uq_identification_requests_attempt_receipt
    ON identification_requests (task_id, attempt_no) WHERE is_primary;
