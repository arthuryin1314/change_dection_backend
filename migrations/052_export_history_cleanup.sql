BEGIN;

ALTER TABLE vector_exports ADD COLUMN IF NOT EXISTS cleanup_snapshot JSON;
ALTER TABLE pdf_report_exports ADD COLUMN IF NOT EXISTS cleanup_snapshot JSON;
ALTER TABLE change_zip_exports ADD COLUMN IF NOT EXISTS cleanup_snapshot JSON;

COMMIT;
