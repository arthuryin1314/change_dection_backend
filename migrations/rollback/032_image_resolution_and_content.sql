BEGIN;

DO $rollback$
BEGIN
    IF EXISTS (SELECT FROM images WHERE resolution_x IS DISTINCT FROM resolution_y) THEN
        RAISE EXCEPTION '存在横纵分辨率不同的影像，回滚前须先保存并核对这部分记录';
    END IF;
    IF EXISTS (
        SELECT FROM images WHERE legacy_layer_name IS NOT NULL
          AND legacy_layer_name IS DISTINCT FROM replace(region_code || '_' || image_name || '_' || id, ' ', '_')
    ) THEN
        RAISE EXCEPTION '存在旧版无法定位的历史图层，回滚前须先保存并核对这部分记录';
    END IF;
END
$rollback$;

UPDATE images SET resolution = resolution_x WHERE resolution_x IS NOT NULL;

ALTER TABLE images
    ALTER COLUMN resolution TYPE NUMERIC(10, 4),
    DROP COLUMN content_mask_identity,
    DROP COLUMN content_mask_sha256,
    DROP COLUMN content_file_identity,
    DROP COLUMN content_version,
    DROP COLUMN legacy_layer_name,
    DROP COLUMN resolution_y,
    DROP COLUMN resolution_x;

COMMIT;
