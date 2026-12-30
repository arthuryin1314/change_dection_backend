BEGIN;

ALTER TABLE personal_tasks DROP CONSTRAINT IF EXISTS ck_personal_task_kind;
ALTER TABLE personal_tasks ADD CONSTRAINT ck_personal_task_kind
    CHECK (kind IN ('identification', 'classification_change', 'binary_change', 'vector_export'));

CREATE TABLE IF NOT EXISTS vector_exports (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    task_id INTEGER NOT NULL UNIQUE,
    source VARCHAR(32) NOT NULL,
    source_name TEXT,
    source_key VARCHAR(64) NOT NULL,
    result_id VARCHAR(32) NOT NULL,
    format VARCHAR(4) NOT NULL,
    status VARCHAR(16) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ,
    size_bytes BIGINT,
    content_sha256 VARCHAR(64),
    content_mtime_ns BIGINT,
    reason TEXT,
    cleaned_at TIMESTAMPTZ,
    CONSTRAINT ck_export_source CHECK (source IN ('identification', 'classification_change', 'binary_change')),
    CONSTRAINT ck_export_format CHECK (format IN ('gpkg', 'shp')),
    CONSTRAINT ck_export_status CHECK (status IN ('queued', 'running', 'ready', 'failed', 'expired', 'unavailable'))
);

CREATE INDEX IF NOT EXISTS ix_vector_export_lookup ON vector_exports (user_id, source, result_id, format, id);
CREATE INDEX IF NOT EXISTS ix_vector_export_pending ON vector_exports (id) WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS ix_vector_export_ready ON vector_exports (expires_at) WHERE status = 'ready';
CREATE INDEX IF NOT EXISTS ix_vector_export_cleanup ON vector_exports (id)
    WHERE cleaned_at IS NULL AND status IN ('failed', 'expired', 'unavailable');

COMMIT;
