BEGIN;

LOCK TABLE change_results IN SHARE ROW EXCLUSIVE MODE;
DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM change_results WHERE mapping_status IN ('RUNNING', 'RECOVERY_PENDING', 'FAILED', 'STOPPED')
    ) THEN
        RAISE EXCEPTION '无法回退 044：有已保存矩阵且制图尚未完成的分类对比历史';
    END IF;
END $$;

DROP INDEX IF EXISTS ix_change_results_user_history;
CREATE INDEX ix_change_results_user_history
    ON change_results (user_id, completed_at DESC, id DESC)
    WHERE status = 'SUCCEEDED';

ALTER TABLE change_results DROP COLUMN IF EXISTS mapping_status;

COMMIT;
