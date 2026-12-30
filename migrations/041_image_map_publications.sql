BEGIN;

CREATE TABLE IF NOT EXISTS image_map_publications (
    id UUID PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    image_id INTEGER NOT NULL,
    content_version VARCHAR(32) NOT NULL,
    source_path TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    sidecars JSON,
    CONSTRAINT uq_image_map_publication_version UNIQUE (image_id, content_version),
    CONSTRAINT ck_image_map_publication_status CHECK (status IN ('pending', 'publishing', 'ready', 'failed', 'cancelled')),
    CONSTRAINT ck_image_map_publication_attempts CHECK (attempts BETWEEN 0 AND 2)
);

CREATE INDEX IF NOT EXISTS ix_image_map_publications_user_status ON image_map_publications (user_id, status);
CREATE INDEX IF NOT EXISTS ix_image_map_publications_active_source ON image_map_publications (source_path)
    WHERE status = 'publishing';

COMMIT;
