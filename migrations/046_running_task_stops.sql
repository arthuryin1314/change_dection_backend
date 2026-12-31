BEGIN;

ALTER TABLE inference_jobs
    ALTER COLUMN created_at SET DEFAULT clock_timestamp(),
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_status,
    ADD CONSTRAINT ck_inference_jobs_status
        CHECK (status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'TIMEOUT', 'CANCELLED', 'STOPPING', 'STOPPED')),
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_pinned_version,
    ADD CONSTRAINT ck_inference_jobs_pinned_version
        CHECK ((version_id IS NOT NULL OR (status IN ('FAILED', 'TIMEOUT', 'CANCELLED', 'STOPPED') AND finished_at IS NOT NULL))
            AND (status <> 'CANCELLED' OR (version_id IS NULL AND finished_at IS NOT NULL AND started_at IS NULL)));

ALTER TABLE classification_results
    DROP CONSTRAINT IF EXISTS ck_classification_results_status,
    ADD CONSTRAINT ck_classification_results_status
        CHECK (status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'CANCELLED', 'STOPPING', 'STOPPED'));

ALTER TABLE change_results
    DROP CONSTRAINT IF EXISTS ck_change_results_status,
    ADD CONSTRAINT ck_change_results_status
        CHECK (status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'CANCELLED', 'STOPPING', 'STOPPED'));

ALTER TABLE personal_task_attempts
    ADD COLUMN IF NOT EXISTS stop_requested_at timestamptz,
    ADD COLUMN IF NOT EXISTS stop_preserves_shared_work boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS stop_pending_job_ids json,
    ADD COLUMN IF NOT EXISTS stop_waits_for_orchestration boolean NOT NULL DEFAULT false,
    DROP CONSTRAINT IF EXISTS ck_personal_attempt_status,
    ADD CONSTRAINT ck_personal_attempt_status
        CHECK (status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'TIMEOUT', 'CANCELLED', 'STOPPING', 'STOPPED'));

ALTER TABLE model_validation_operations ADD COLUMN IF NOT EXISTS accepted_at timestamptz;
UPDATE model_validation_operations AS operation
SET accepted_at = COALESCE(
    (SELECT attempt.started_at FROM model_build_attempts AS attempt WHERE attempt.id = operation.attempt_id),
    version.created_at)
FROM system_model_versions AS version
WHERE operation.version_id = version.id AND operation.accepted_at IS NULL;
ALTER TABLE model_validation_operations
    ALTER COLUMN accepted_at SET DEFAULT clock_timestamp(),
    ALTER COLUMN accepted_at SET NOT NULL;

ALTER TABLE inference_worker_status
    ADD COLUMN IF NOT EXISTS worker_kind varchar(16) NOT NULL DEFAULT 'inference',
    ADD COLUMN IF NOT EXISTS gpu_profiles json;

COMMIT;
