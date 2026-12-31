BEGIN;

CREATE INDEX IF NOT EXISTS ix_images_report_thumbnail_published ON images (upload_time, id)
    WHERE img_path IS NOT NULL AND content_sha256 IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_classification_report_thumbnail_published
    ON classification_results (completed_at, id) WHERE status = 'SUCCEEDED' AND completed_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_binary_report_thumbnail_published
    ON binary_change_results (succeeded_at, id) WHERE succeeded_at IS NOT NULL;

COMMIT;
