BEGIN;

LOCK TABLE personal_tasks, change_zip_exports IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM change_zip_exports) OR EXISTS (SELECT 1 FROM personal_tasks WHERE kind = 'change_zip') THEN
        RAISE EXCEPTION '无法回退已有受理记录的分类对比 ZIP 迁移';
    END IF;
END $$;

DROP TABLE change_zip_exports;

ALTER TABLE personal_tasks DROP CONSTRAINT IF EXISTS ck_personal_task_kind;
ALTER TABLE personal_tasks ADD CONSTRAINT ck_personal_task_kind
    CHECK (kind IN ('identification', 'binary_change', 'classification_change', 'vector_export', 'binary_repair', 'pdf_report'));

COMMIT;
