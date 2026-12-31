BEGIN;

ALTER TABLE change_results ADD COLUMN IF NOT EXISTS mapping_status VARCHAR(20);

-- Migration 004 labelled the original matrix-only format. Missing metadata
-- on newer formats does not establish whether a map was intended.
UPDATE change_results
SET mapping_status = 'LEGACY_NO_MAP'
WHERE status = 'SUCCEEDED' AND mapping_status IS NULL
  AND calculation_version = 'transition-matrix-v1' AND grid_policy_version = 'same-grid-v0'
  AND (artifact_metadata IS NULL OR json_typeof(artifact_metadata) = 'null');

ALTER TABLE change_results
    DROP CONSTRAINT IF EXISTS ck_change_results_mapping_status,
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
