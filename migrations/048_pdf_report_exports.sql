BEGIN;

ALTER TABLE personal_tasks DROP CONSTRAINT IF EXISTS ck_personal_task_kind;
ALTER TABLE personal_tasks ADD CONSTRAINT ck_personal_task_kind
    CHECK (kind IN ('identification', 'binary_change', 'classification_change', 'vector_export', 'binary_repair', 'pdf_report'));

CREATE TABLE IF NOT EXISTS pdf_report_exports (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    task_id INTEGER NOT NULL UNIQUE,
    source VARCHAR(32) NOT NULL,
    source_name TEXT,
    source_key VARCHAR(64) NOT NULL,
    result_id VARCHAR(32) NOT NULL,
    unit VARCHAR(3) NOT NULL,
    status VARCHAR(16) NOT NULL,
    phase VARCHAR(32) NOT NULL,
    progress INTEGER NOT NULL,
    snapshot JSON,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    generated_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    size_bytes BIGINT,
    content_sha256 VARCHAR(64),
    content_mtime_ns BIGINT,
    reason TEXT,
    cleaned_at TIMESTAMPTZ,
    CONSTRAINT ck_pdf_report_source CHECK (source IN ('classification_change', 'binary_change')),
    CONSTRAINT ck_pdf_report_unit CHECK (unit IN ('ha', 'm2', 'km2')),
    CONSTRAINT ck_pdf_report_status CHECK (status IN ('queued', 'running', 'ready', 'failed', 'expired', 'unavailable')),
    CONSTRAINT ck_pdf_report_progress CHECK (progress BETWEEN 0 AND 100)
);

CREATE INDEX IF NOT EXISTS ix_pdf_report_lookup
    ON pdf_report_exports (user_id, source, result_id, unit, source_key, id);
CREATE INDEX IF NOT EXISTS ix_pdf_report_pending ON pdf_report_exports (id) WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS ix_pdf_report_ready ON pdf_report_exports (expires_at) WHERE status = 'ready';
CREATE INDEX IF NOT EXISTS ix_pdf_report_cleanup ON pdf_report_exports (id)
    WHERE cleaned_at IS NULL AND status IN ('failed', 'expired', 'unavailable');

COMMIT;
