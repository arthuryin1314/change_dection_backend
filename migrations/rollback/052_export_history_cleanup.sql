BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM vector_exports WHERE cleaned_at IS NULL AND cleanup_snapshot IS NOT NULL)
       OR EXISTS (SELECT 1 FROM pdf_report_exports WHERE cleaned_at IS NULL AND cleanup_snapshot IS NOT NULL)
       OR EXISTS (SELECT 1 FROM change_zip_exports WHERE cleaned_at IS NULL AND cleanup_snapshot IS NOT NULL) THEN
        RAISE EXCEPTION '导出文件仍有待处理的历史删除清理记录，完成清理后再回退迁移 052';
    END IF;
END $$;

ALTER TABLE vector_exports DROP COLUMN IF EXISTS cleanup_snapshot;
ALTER TABLE pdf_report_exports DROP COLUMN IF EXISTS cleanup_snapshot;
ALTER TABLE change_zip_exports DROP COLUMN IF EXISTS cleanup_snapshot;

COMMIT;
