BEGIN;

ALTER TABLE inference_jobs ADD COLUMN IF NOT EXISTS progress_updated_at timestamptz;

UPDATE inference_jobs
SET progress_updated_at = coalesce(finished_at, started_at, created_at)
WHERE progress_updated_at IS NULL;

ALTER TABLE inference_jobs ALTER COLUMN progress_updated_at SET DEFAULT now();
ALTER TABLE inference_jobs ALTER COLUMN progress_updated_at SET NOT NULL;

COMMIT;
