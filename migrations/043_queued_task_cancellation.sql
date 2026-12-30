BEGIN;

ALTER TABLE inference_jobs
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_status,
    ADD CONSTRAINT ck_inference_jobs_status
        CHECK (status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'TIMEOUT', 'CANCELLED')),
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_pinned_version,
    ADD CONSTRAINT ck_inference_jobs_pinned_version
        CHECK ((version_id IS NOT NULL OR (status IN ('FAILED', 'TIMEOUT', 'CANCELLED') AND finished_at IS NOT NULL))
            AND (status <> 'CANCELLED' OR (version_id IS NULL AND finished_at IS NOT NULL AND started_at IS NULL)));

ALTER TABLE classification_results
    DROP CONSTRAINT IF EXISTS ck_classification_results_status,
    ADD CONSTRAINT ck_classification_results_status
        CHECK (status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'CANCELLED'));

ALTER TABLE change_results
    DROP CONSTRAINT IF EXISTS ck_change_results_status,
    ADD CONSTRAINT ck_change_results_status
        CHECK (status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'CANCELLED'));

ALTER TABLE personal_task_attempts
    DROP CONSTRAINT IF EXISTS ck_personal_attempt_status,
    ADD CONSTRAINT ck_personal_attempt_status
        CHECK (status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'TIMEOUT', 'CANCELLED'));

COMMIT;
