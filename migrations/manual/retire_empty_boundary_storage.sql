-- 前端 #76 后续。仅在核对过备份、旧附件和清理日志的开发库手动执行。
-- 有旧数据时停止，按 docs/ticket-76-acceptance.md 在隔离副本核对归档。
BEGIN;
SET LOCAL lock_timeout = '3s';

DO $cleanup$
DECLARE
    boundary_number smallint;
BEGIN
    -- 先锁定影像和旧关联，防止检查后又写入附件或几何。
    LOCK TABLE public.images IN ACCESS EXCLUSIVE MODE NOWAIT;
    IF to_regclass('public.boundary_files') IS NOT NULL THEN
        LOCK TABLE public.boundary_files IN ACCESS EXCLUSIVE MODE NOWAIT;
        IF EXISTS (SELECT FROM public.boundary_files) THEN
            RAISE EXCEPTION 'boundary_files 仍有附件记录，取消清理';
        END IF;
    END IF;

    SELECT attnum INTO boundary_number
    FROM pg_attribute
    WHERE attrelid = 'public.images'::regclass AND attname = 'boundary' AND NOT attisdropped;

    IF boundary_number IS NOT NULL THEN
        IF EXISTS (SELECT FROM public.images WHERE boundary IS NOT NULL) THEN
            RAISE EXCEPTION 'images.boundary 仍有空间数据，取消清理';
        END IF;

        -- DROP COLUMN 也会自动删除依赖该列的复合索引和约束，只允许已核实的空间索引。
        IF EXISTS (
            SELECT FROM pg_depend
            WHERE refclassid = 'pg_class'::regclass
              AND refobjid = 'public.images'::regclass AND refobjsubid = boundary_number
              AND (classid <> 'pg_class'::regclass
                   OR objid IS DISTINCT FROM to_regclass('public.images_boundary_idx')
                   OR pg_get_indexdef(objid) IS DISTINCT FROM
                      'CREATE INDEX images_boundary_idx ON public.images USING gist (boundary)')
        ) THEN
            RAISE EXCEPTION 'images.boundary 存在未核实的依赖，取消清理';
        END IF;
    END IF;

    -- 随表释放其主键、外键和自有序列，随列释放空间索引。禁止级联删除其他对象。
    DROP TABLE IF EXISTS public.boundary_files RESTRICT;
    ALTER TABLE public.images DROP COLUMN IF EXISTS boundary RESTRICT;
END
$cleanup$;

COMMIT;
