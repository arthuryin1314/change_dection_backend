BEGIN;

ALTER TABLE change_results
    ADD COLUMN IF NOT EXISTS mapping_attempt_id uuid,
    ADD COLUMN IF NOT EXISTS mapping_operation_id uuid,
    ADD COLUMN IF NOT EXISTS mapping_stop_requested_at timestamptz,
    ADD COLUMN IF NOT EXISTS mapping_message text,
    DROP CONSTRAINT IF EXISTS ck_change_results_mapping_status;

ALTER TABLE change_results
    ADD CONSTRAINT ck_change_results_mapping_status
        CHECK (mapping_status IN ('RUNNING', 'RECOVERY_PENDING', 'STOPPING', 'FAILED', 'STOPPED', 'SUCCEEDED', 'LEGACY_NO_MAP'));

CREATE TABLE IF NOT EXISTS change_mapping_requests (
    user_id bigint NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    request_id uuid NOT NULL,
    result_id bigint REFERENCES change_results(id) ON DELETE SET NULL,
    expected_attempt_id uuid,
    attempt_id uuid,
    PRIMARY KEY (user_id, request_id)
);
CREATE INDEX IF NOT EXISTS ix_change_mapping_requests_result ON change_mapping_requests (result_id);

DROP INDEX IF EXISTS ix_change_results_user_history;
CREATE INDEX ix_change_results_user_history
    ON change_results (user_id,
        (CASE WHEN mapping_status IS NOT NULL
               AND mapping_status IN ('RUNNING', 'RECOVERY_PENDING', 'STOPPING', 'FAILED', 'STOPPED', 'SUCCEEDED')
            THEN calculated_at ELSE completed_at END) DESC NULLS LAST,
        id DESC)
    WHERE status = 'SUCCEEDED' OR (mapping_status IS NOT NULL
      AND mapping_status IN ('RUNNING', 'RECOVERY_PENDING', 'STOPPING', 'FAILED', 'STOPPED', 'SUCCEEDED'));

COMMIT;
