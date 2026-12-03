CREATE TABLE IF NOT EXISTS binary_change_results (
    id VARCHAR(32) PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    identity_sha256 VARCHAR(64) NOT NULL,
    inputs JSON NOT NULL,
    model JSON NOT NULL,
    artifact JSON,
    CONSTRAINT uq_binary_change_results_identity UNIQUE (user_id, identity_sha256)
);

ALTER TABLE inference_jobs
    ALTER COLUMN result_id DROP NOT NULL,
    ALTER COLUMN version_id DROP NOT NULL,
    ADD COLUMN IF NOT EXISTS binary_result_id VARCHAR(32) UNIQUE REFERENCES binary_change_results(id) ON DELETE CASCADE;
ALTER TABLE inference_jobs
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_single_target,
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_pinned_version;
ALTER TABLE inference_jobs
    ADD CONSTRAINT ck_inference_jobs_single_target
        CHECK ((result_id IS NULL) <> (binary_result_id IS NULL)),
    ADD CONSTRAINT ck_inference_jobs_pinned_version
        CHECK (version_id IS NOT NULL OR
            (binary_result_id IS NOT NULL AND status IN ('FAILED', 'TIMEOUT') AND finished_at IS NOT NULL));
