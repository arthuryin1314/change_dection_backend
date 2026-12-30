BEGIN;

DO $rollback$
BEGIN
    IF EXISTS (SELECT FROM vector_exports)
        OR EXISTS (SELECT FROM personal_tasks WHERE kind = 'vector_export')
        OR EXISTS (SELECT FROM notification_operations WHERE operation_type = 'vector_export') THEN
        RAISE EXCEPTION '已有矢量导出任务或通知，回退前须备份数据库并保留导出记录及成果';
    END IF;
END
$rollback$;
ALTER TABLE personal_tasks DROP CONSTRAINT IF EXISTS ck_personal_task_kind;
ALTER TABLE personal_tasks ADD CONSTRAINT ck_personal_task_kind
    CHECK (kind IN ('identification', 'classification_change', 'binary_change'));
DROP TABLE IF EXISTS vector_exports;

COMMIT;
