BEGIN;

LOCK TABLE pdf_report_exports IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pdf_report_exports WHERE operation <> 'initial') THEN
        RAISE EXCEPTION 'PDF report version operations exist; refusing to discard version relationships';
    END IF;
END $$;

DROP INDEX IF EXISTS ix_pdf_report_version;
ALTER TABLE pdf_report_exports
    DROP CONSTRAINT IF EXISTS ck_pdf_report_operation,
    DROP COLUMN IF EXISTS version_key,
    DROP COLUMN IF EXISTS base_export_id,
    DROP COLUMN IF EXISTS operation;

COMMIT;
