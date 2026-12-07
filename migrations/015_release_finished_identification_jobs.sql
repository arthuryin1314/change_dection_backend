BEGIN;

ALTER TABLE inference_jobs
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_pinned_version,
    ADD CONSTRAINT ck_inference_jobs_pinned_version
        CHECK (version_id IS NOT NULL OR
            (status IN ('FAILED', 'TIMEOUT') AND finished_at IS NOT NULL));

-- Older identification jobs kept the version even after Worker cleanup.
UPDATE inference_jobs
SET version_id = NULL
WHERE result_id IS NOT NULL
    AND status IN ('FAILED', 'TIMEOUT')
    AND finished_at IS NOT NULL
    AND version_id IS NOT NULL;

COMMIT;
