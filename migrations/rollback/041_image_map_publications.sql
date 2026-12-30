BEGIN;

DO $rollback$
BEGIN
    IF EXISTS (SELECT FROM image_map_publications)
        OR EXISTS (SELECT FROM notification_operations WHERE operation_type = 'image_map_publication') THEN
        RAISE EXCEPTION '已有地图发布批次或通知，回退前须备份数据库并保留发布记录及派生文件';
    END IF;
END
$rollback$;

DROP TABLE IF EXISTS image_map_publications;

COMMIT;
