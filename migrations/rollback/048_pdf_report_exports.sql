BEGIN;

LOCK TABLE personal_tasks, pdf_report_exports IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pdf_report_exports) OR EXISTS (SELECT 1 FROM personal_tasks WHERE kind = 'pdf_report') THEN
        RAISE EXCEPTION '无法回退已有受理记录的 PDF 报告迁移';
    END IF;
END $$;

DROP TABLE IF EXISTS pdf_report_exports;

ALTER TABLE personal_tasks DROP CONSTRAINT IF EXISTS ck_personal_task_kind;
ALTER TABLE personal_tasks ADD CONSTRAINT ck_personal_task_kind
    CHECK (kind IN ('identification', 'binary_change', 'classification_change', 'vector_export', 'binary_repair'));

COMMIT;
