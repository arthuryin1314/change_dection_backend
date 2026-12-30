BEGIN;

CREATE TABLE IF NOT EXISTS model_upload_submissions (
    initiator_id INTEGER NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    submission_id UUID NOT NULL,
    request_fingerprint VARCHAR(64),
    version_id INTEGER UNIQUE REFERENCES system_model_versions(id) ON DELETE SET NULL,
    PRIMARY KEY (initiator_id, submission_id),
    CONSTRAINT ck_model_upload_submission_has_identity CHECK (request_fingerprint IS NOT NULL OR version_id IS NULL)
);

COMMIT;
