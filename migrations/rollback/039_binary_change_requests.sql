-- The old application requires one row per owner and input identity.
-- Abort before removing recovery data if that restriction can no longer be restored.
ALTER TABLE binary_change_results
    ADD CONSTRAINT uq_binary_change_results_identity UNIQUE (user_id, identity_sha256);

DROP TABLE binary_change_requests;
DROP INDEX ix_binary_change_results_identity;
ALTER TABLE binary_change_results DROP COLUMN succeeded_at;
