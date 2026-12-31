BEGIN;

ALTER TABLE personal_tasks DROP CONSTRAINT IF EXISTS ck_personal_task_kind;
ALTER TABLE personal_tasks ADD CONSTRAINT ck_personal_task_kind
    CHECK (kind IN ('identification', 'binary_change', 'classification_change', 'vector_export', 'binary_repair'));

CREATE TABLE IF NOT EXISTS binary_change_repairs (
    id VARCHAR(32) PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    result_id VARCHAR(32) NOT NULL,
    personal_task_id INTEGER NOT NULL UNIQUE REFERENCES personal_tasks(id) ON DELETE CASCADE,
    primary_request_id UUID NOT NULL,
    comparison JSON
);
CREATE INDEX IF NOT EXISTS ix_binary_change_repairs_owner_result ON binary_change_repairs (user_id, result_id);

CREATE TABLE IF NOT EXISTS binary_change_repair_requests (
    user_id BIGINT NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    request_id UUID NOT NULL,
    repair_id VARCHAR(32) NOT NULL REFERENCES binary_change_repairs(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, request_id)
);
CREATE INDEX IF NOT EXISTS ix_binary_change_repair_requests_repair_id ON binary_change_repair_requests (repair_id);

ALTER TABLE inference_jobs
    ADD COLUMN IF NOT EXISTS binary_repair_id VARCHAR(32) UNIQUE REFERENCES binary_change_repairs(id) ON DELETE CASCADE,
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_single_target,
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_pinned_version;
ALTER TABLE inference_jobs
    ADD CONSTRAINT ck_inference_jobs_single_target CHECK (
        (CASE WHEN result_id IS NULL THEN 0 ELSE 1 END) +
        (CASE WHEN binary_result_id IS NULL THEN 0 ELSE 1 END) +
        (CASE WHEN binary_repair_id IS NULL THEN 0 ELSE 1 END) = 1
    ),
    ADD CONSTRAINT ck_inference_jobs_pinned_version CHECK (
        (version_id IS NOT NULL OR (finished_at IS NOT NULL AND
            (status IN ('FAILED', 'TIMEOUT', 'CANCELLED', 'STOPPED') OR
                (status = 'SUCCEEDED' AND binary_repair_id IS NOT NULL))))
        AND (status <> 'CANCELLED' OR (version_id IS NULL AND finished_at IS NOT NULL AND started_at IS NULL))
    );

COMMIT;
