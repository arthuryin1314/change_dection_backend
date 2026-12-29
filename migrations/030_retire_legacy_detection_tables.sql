-- 仅退役当前 schema 中废弃的空检测任务表与分析结果表。
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '3s';

DO $retire$
DECLARE
    target_schema name := current_schema();
    table_name text;
    relation text;
    has_data boolean;
BEGIN
    FOREACH table_name IN ARRAY ARRAY['detection_tasks', 'analysis_results'] LOOP
        relation := format('%I.%I', target_schema, table_name);
        IF to_regclass(relation) IS NULL THEN
            CONTINUE;
        END IF;

        -- 持锁到事务结束，避免核对后有旧进程写入数据。
        EXECUTE format('LOCK TABLE %s IN ACCESS EXCLUSIVE MODE', relation);
        EXECUTE format('SELECT EXISTS (SELECT FROM %s)', relation) INTO has_data;
        IF has_data THEN
            RAISE EXCEPTION '% 仍有旧检测数据，取消退役', relation;
        END IF;
    END LOOP;

    EXECUTE format('DROP TABLE IF EXISTS %I.analysis_results RESTRICT', target_schema);
    EXECUTE format('DROP TABLE IF EXISTS %I.detection_tasks RESTRICT', target_schema);
END
$retire$;

COMMIT;
