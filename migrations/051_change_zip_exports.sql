BEGIN;

ALTER TABLE personal_tasks DROP CONSTRAINT IF EXISTS ck_personal_task_kind;
ALTER TABLE personal_tasks ADD CONSTRAINT ck_personal_task_kind
    CHECK (kind IN ('identification', 'binary_change', 'classification_change', 'vector_export', 'binary_repair', 'pdf_report', 'change_zip'));

CREATE TABLE IF NOT EXISTS change_zip_exports (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    task_id INTEGER NOT NULL UNIQUE,
    result_id BIGINT NOT NULL,
    source_key VARCHAR(64) NOT NULL,
    status VARCHAR(16) NOT NULL,
    progress INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ,
    size_bytes BIGINT,
    content_sha256 VARCHAR(64),
    content_mtime_ns BIGINT,
    reason TEXT,
    cleaned_at TIMESTAMPTZ,
    CONSTRAINT ck_change_zip_status CHECK (status IN ('queued', 'running', 'ready', 'failed', 'expired', 'unavailable')),
    CONSTRAINT ck_change_zip_progress CHECK (progress BETWEEN 0 AND 100)
);

CREATE INDEX IF NOT EXISTS ix_change_zip_lookup ON change_zip_exports (user_id, result_id, id);
CREATE INDEX IF NOT EXISTS ix_change_zip_pending ON change_zip_exports (id) WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS ix_change_zip_ready ON change_zip_exports (expires_at) WHERE status = 'ready';
CREATE INDEX IF NOT EXISTS ix_change_zip_cleanup ON change_zip_exports (id)
    WHERE cleaned_at IS NULL AND status IN ('failed', 'expired', 'unavailable');

COMMIT;
