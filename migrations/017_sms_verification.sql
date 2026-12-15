BEGIN;

CREATE TABLE IF NOT EXISTS sms_send_cooldowns (
    scope_key VARCHAR(64) PRIMARY KEY,
    retry_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS sms_verifications (
    phone_key VARCHAR(64) NOT NULL,
    purpose VARCHAR(20) NOT NULL,
    request_id VARCHAR(32) NOT NULL,
    account_id INTEGER,
    binding_version BIGINT,
    scheme VARCHAR(20) NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    status VARCHAR(10) NOT NULL,
    wrong_attempts INTEGER NOT NULL,
    code_digest VARCHAR(64),
    result_digest VARCHAR(64),
    PRIMARY KEY (phone_key, purpose)
);

COMMIT;
