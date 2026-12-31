BEGIN;

LOCK TABLE change_results IN SHARE ROW EXCLUSIVE MODE;
DO $$
BEGIN
    LOCK TABLE change_mapping_requests IN SHARE ROW EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM change_mapping_requests)
       OR EXISTS (SELECT 1 FROM change_results WHERE mapping_operation_id IS NOT NULL OR mapping_status = 'STOPPING') THEN
        RAISE EXCEPTION '存在补图操作或正在停止的制图，无法回退迁移 045';
    END IF;
END $$;

DROP TABLE IF EXISTS change_mapping_requests;
ALTER TABLE change_results
    DROP COLUMN IF EXISTS mapping_attempt_id,
    DROP COLUMN IF EXISTS mapping_operation_id,
    DROP COLUMN IF EXISTS mapping_stop_requested_at,
    DROP COLUMN IF EXISTS mapping_message,
    DROP CONSTRAINT IF EXISTS ck_change_results_mapping_status;

ALTER TABLE change_results
    ADD CONSTRAINT ck_change_results_mapping_status
        CHECK (mapping_status IN ('RUNNING', 'RECOVERY_PENDING', 'FAILED', 'STOPPED', 'SUCCEEDED', 'LEGACY_NO_MAP'));

DROP INDEX IF EXISTS ix_change_results_user_history;
CREATE INDEX ix_change_results_user_history
    ON change_results (user_id,
        (CASE WHEN mapping_status IS NOT NULL
               AND mapping_status IN ('RUNNING', 'RECOVERY_PENDING', 'FAILED', 'STOPPED', 'SUCCEEDED')
            THEN calculated_at ELSE completed_at END) DESC NULLS LAST,
        id DESC)
    WHERE status = 'SUCCEEDED' OR (mapping_status IS NOT NULL
      AND mapping_status IN ('RUNNING', 'RECOVERY_PENDING', 'FAILED', 'STOPPED', 'SUCCEEDED'));

COMMIT;
