-- 仅在当前 schema 退役旧个人模型上传结构。有旧记录或引用时，保留原结构和数据。
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '3s';

DO $retire$
DECLARE
    target_schema name := current_schema();
    legacy record;
    relation text;
    has_data boolean;
BEGIN
    FOR legacy IN
        SELECT * FROM (VALUES
            ('model_info', NULL),
            ('model_library', NULL),
            ('classification_results', 'source_model_id'),
            ('change_results', 'source_model_id'),
            ('detection_tasks', 'model_id')
        ) AS targets(table_name, column_name)
    LOOP
        relation := format('%I.%I', target_schema, legacy.table_name);
        IF to_regclass(relation) IS NULL THEN
            CONTINUE;
        END IF;

        -- 锁持有到事务结束，避免核对后有旧进程写入记录或引用。
        EXECUTE format('LOCK TABLE %s IN ACCESS EXCLUSIVE MODE', relation);
        IF legacy.column_name IS NULL THEN
            EXECUTE format('SELECT EXISTS (SELECT FROM %s)', relation) INTO has_data;
            IF has_data THEN
                RAISE EXCEPTION '% 仍有旧模型记录，取消退役', relation;
            END IF;
        ELSIF EXISTS (
            SELECT FROM pg_attribute WHERE attrelid = to_regclass(relation)
              AND attname = legacy.column_name AND NOT attisdropped
        ) THEN
            EXECUTE format('SELECT EXISTS (SELECT FROM %s WHERE %I IS NOT NULL)', relation, legacy.column_name)
                INTO has_data;
            IF has_data THEN
                RAISE EXCEPTION '%.% 仍有旧模型引用，取消退役', relation, legacy.column_name;
            END IF;
        END IF;
    END LOOP;

    -- PostgreSQL 随列或表移除其外键、索引和自有序列，其他依赖会阻止整个事务。
    EXECUTE format('ALTER TABLE IF EXISTS %I.classification_results DROP COLUMN IF EXISTS source_model_id RESTRICT', target_schema);
    EXECUTE format('ALTER TABLE IF EXISTS %I.change_results DROP COLUMN IF EXISTS source_model_id RESTRICT', target_schema);
    EXECUTE format('ALTER TABLE IF EXISTS %I.detection_tasks DROP COLUMN IF EXISTS model_id RESTRICT', target_schema);
    EXECUTE format('DROP TABLE IF EXISTS %1$I.model_info, %1$I.model_library RESTRICT', target_schema);
END
$retire$;

COMMIT;
