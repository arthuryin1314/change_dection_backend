BEGIN;

DROP INDEX IF EXISTS ix_images_report_thumbnail_published;
DROP INDEX IF EXISTS ix_classification_report_thumbnail_published;
DROP INDEX IF EXISTS ix_binary_report_thumbnail_published;

COMMIT;
