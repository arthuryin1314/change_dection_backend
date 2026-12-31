BEGIN;

LOCK TABLE personal_tasks, binary_change_repairs IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM binary_change_repairs) OR EXISTS (SELECT 1 FROM personal_tasks WHERE kind = 'binary_repair') THEN
        RAISE EXCEPTION '无法回退已有受理记录的二值成果修复迁移';
    END IF;
END $$;

ALTER TABLE inference_jobs
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_single_target,
    DROP CONSTRAINT IF EXISTS ck_inference_jobs_pinned_version,
    DROP COLUMN IF EXISTS binary_repair_id;
ALTER TABLE inference_jobs
    ADD CONSTRAINT ck_inference_jobs_single_target CHECK ((result_id IS NULL) <> (binary_result_id IS NULL)),
    ADD CONSTRAINT ck_inference_jobs_pinned_version CHECK (
        (version_id IS NOT NULL OR (status IN ('FAILED', 'TIMEOUT', 'CANCELLED', 'STOPPED') AND finished_at IS NOT NULL))
        AND (status <> 'CANCELLED' OR (version_id IS NULL AND finished_at IS NOT NULL AND started_at IS NULL))
    );

DROP TABLE IF EXISTS binary_change_repair_requests;
DROP TABLE IF EXISTS binary_change_repairs;

ALTER TABLE personal_tasks DROP CONSTRAINT IF EXISTS ck_personal_task_kind;
ALTER TABLE personal_tasks ADD CONSTRAINT ck_personal_task_kind
    CHECK (kind IN ('identification', 'binary_change', 'classification_change', 'vector_export'));

COMMIT;
