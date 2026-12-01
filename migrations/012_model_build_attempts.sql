-- Operational records deliberately do not modify immutable version assets.
CREATE TABLE IF NOT EXISTS model_build_attempts (
    id SERIAL PRIMARY KEY,
    version_id INTEGER NOT NULL REFERENCES system_model_versions(id) ON DELETE RESTRICT,
    stage VARCHAR(32) NOT NULL,
    container_name VARCHAR(100) NOT NULL UNIQUE,
    image_digest TEXT,
    logs TEXT NOT NULL DEFAULT '',
    failure JSON,
    result JSON,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_model_build_attempts_version_id ON model_build_attempts(version_id);
