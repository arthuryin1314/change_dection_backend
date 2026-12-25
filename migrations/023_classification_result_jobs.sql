BEGIN;

ALTER TABLE inference_jobs ADD COLUMN IF NOT EXISTS classification_repair json;

ALTER TABLE classification_results
    ADD COLUMN IF NOT EXISTS inference_job_id varchar(32);

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'classification_results'::regclass
            AND conname = 'fk_classification_results_inference_job'
    ) THEN
        ALTER TABLE classification_results
            ADD CONSTRAINT fk_classification_results_inference_job
            FOREIGN KEY (inference_job_id) REFERENCES inference_jobs (id) ON DELETE SET NULL;
    END IF;
END $$;

UPDATE classification_results AS result
SET inference_job_id = job.id
FROM inference_jobs AS job
WHERE result.inference_job_id IS NULL AND job.result_id = result.id;

ALTER TABLE classification_results DROP CONSTRAINT IF EXISTS uq_classification_results_user_identity;
DROP INDEX IF EXISTS uq_classification_results_user_identity;
CREATE INDEX IF NOT EXISTS ix_classification_results_user_identity
    ON classification_results (user_id, identity_sha256);
CREATE INDEX IF NOT EXISTS ix_classification_results_inference_job_id
    ON classification_results (inference_job_id);

COMMIT;
