BEGIN;

CREATE TABLE IF NOT EXISTS image_upload_receipts (
    user_id BIGINT NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    upload_id VARCHAR(32) NOT NULL,
    storage_id VARCHAR(32) NOT NULL UNIQUE,
    file_name VARCHAR(128) NOT NULL,
    file_hash VARCHAR(64) NOT NULL,
    hash_algorithm VARCHAR(20) NOT NULL,
    file_size BIGINT NOT NULL,
    chunk_size BIGINT NOT NULL,
    total_chunks INTEGER NOT NULL,
    purpose VARCHAR(8) NOT NULL,
    target_image_id INTEGER,
    status VARCHAR(12) NOT NULL DEFAULT 'open',
    result_image_id INTEGER,
    result_content_version VARCHAR(32),
    save_fingerprint VARCHAR(64),
    PRIMARY KEY (user_id, upload_id),
    CONSTRAINT ck_image_upload_receipt_purpose CHECK (
        (purpose = 'create' AND target_image_id IS NULL) OR
        (purpose = 'replace' AND target_image_id IS NOT NULL)
    ),
    CONSTRAINT ck_image_upload_receipt_result CHECK (
        (status = 'saved' AND result_image_id IS NOT NULL AND result_content_version IS NOT NULL
            AND save_fingerprint IS NOT NULL) OR
        (status IN ('open', 'cancelled', 'expired') AND result_image_id IS NULL
            AND result_content_version IS NULL AND save_fingerprint IS NULL)
    )
);

COMMIT;
