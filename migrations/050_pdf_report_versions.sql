BEGIN;

ALTER TABLE pdf_report_exports
    ADD COLUMN IF NOT EXISTS operation VARCHAR(8) NOT NULL DEFAULT 'initial',
    ADD COLUMN IF NOT EXISTS base_export_id BIGINT,
    ADD COLUMN IF NOT EXISTS version_key VARCHAR(64);

ALTER TABLE pdf_report_exports DROP CONSTRAINT IF EXISTS ck_pdf_report_operation;
ALTER TABLE pdf_report_exports ADD CONSTRAINT ck_pdf_report_operation
    CHECK (operation IN ('initial', 'update', 'rebuild', 'retry', 'reexport'));

CREATE INDEX IF NOT EXISTS ix_pdf_report_version
    ON pdf_report_exports (user_id, source, result_id, unit, version_key, id)
    WHERE version_key IS NOT NULL;

COMMIT;
