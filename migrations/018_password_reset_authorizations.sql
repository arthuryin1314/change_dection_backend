BEGIN;

CREATE TABLE IF NOT EXISTS password_reset_authorizations (
    token_digest VARCHAR(64) PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    binding_version BIGINT NOT NULL,
    request_id VARCHAR(32) NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_password_reset_authorizations_account_id
    ON password_reset_authorizations (account_id);

COMMIT;
