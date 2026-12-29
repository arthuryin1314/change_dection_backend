BEGIN;

-- Existing codes have no recorded selection. Leave their names unknown.
ALTER TABLE images ADD COLUMN IF NOT EXISTS region_name VARCHAR(256);

CREATE TABLE IF NOT EXISTS administrative_divisions (
    version VARCHAR(32) NOT NULL,
    code VARCHAR(6) NOT NULL,
    name VARCHAR(64) NOT NULL,
    full_name VARCHAR(256) NOT NULL,
    parent_code VARCHAR(6),
    level SMALLINT NOT NULL,
    provider VARCHAR(128) NOT NULL,
    source_url VARCHAR(256) NOT NULL,
    updated_at DATE NOT NULL,
    PRIMARY KEY (version, code),
    CONSTRAINT ck_administrative_division_level CHECK (level BETWEEN 1 AND 3)
);

CREATE TABLE IF NOT EXISTS image_metadata_preferences (
    user_id INTEGER NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    field VARCHAR(16) NOT NULL,
    value VARCHAR(200) NOT NULL,
    is_division BOOLEAN NOT NULL,
    last_used_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, field, value, is_division),
    CONSTRAINT ck_image_metadata_preference_field CHECK (field IN ('satellite', 'imageType', 'regionCode'))
);

COMMIT;
