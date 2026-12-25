BEGIN;

CREATE TABLE IF NOT EXISTS notification_operations (
    operation_type VARCHAR(64) NOT NULL,
    operation_id UUID NOT NULL,
    initiator_id INTEGER NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    outcome VARCHAR(16),
    PRIMARY KEY (operation_type, operation_id),
    CONSTRAINT ck_notification_operation_outcome
        CHECK (outcome IN ('success', 'failed', 'partial', 'cancelled', 'stopped'))
);
CREATE INDEX IF NOT EXISTS ix_notification_operations_initiator_id ON notification_operations (initiator_id);

CREATE TABLE IF NOT EXISTS operation_notifications (
    id BIGSERIAL PRIMARY KEY,
    operation_type VARCHAR(64) NOT NULL,
    operation_id UUID NOT NULL,
    recipient_id INTEGER NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    outcome VARCHAR(16) NOT NULL,
    title TEXT NOT NULL,
    reason TEXT,
    target_id INTEGER,
    target_expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    read_at TIMESTAMPTZ,
    CONSTRAINT fk_operation_notification_registration
        FOREIGN KEY (operation_type, operation_id)
        REFERENCES notification_operations(operation_type, operation_id) ON DELETE CASCADE,
    CONSTRAINT uq_operation_notification UNIQUE (operation_type, operation_id)
);
CREATE INDEX IF NOT EXISTS ix_operation_notifications_inbox ON operation_notifications (recipient_id, id);
CREATE INDEX IF NOT EXISTS ix_operation_notifications_unread ON operation_notifications (recipient_id) WHERE read_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_operation_notifications_read_expiry ON operation_notifications (read_at) WHERE read_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_operation_notifications_target ON operation_notifications (operation_type, target_id);

CREATE TABLE IF NOT EXISTS notification_reminder_progress (
    user_id INTEGER PRIMARY KEY REFERENCES user_info(id) ON DELETE CASCADE,
    cursor BIGINT NOT NULL
);

-- Existing queued versions and attempts have no known initiating account.
CREATE TABLE IF NOT EXISTS model_validation_operations (
    operation_id UUID PRIMARY KEY,
    version_id INTEGER NOT NULL REFERENCES system_model_versions(id) ON DELETE CASCADE,
    initiator_id INTEGER REFERENCES user_info(id) ON DELETE SET NULL,
    attempt_id INTEGER UNIQUE REFERENCES model_build_attempts(id) ON DELETE CASCADE,
    model_name VARCHAR(255) NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_model_validation_operations_version_id ON model_validation_operations (version_id);
CREATE INDEX IF NOT EXISTS ix_model_validation_operations_initiator_id ON model_validation_operations (initiator_id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_model_validation_operations_pending_version
    ON model_validation_operations (version_id) WHERE attempt_id IS NULL;

COMMIT;
