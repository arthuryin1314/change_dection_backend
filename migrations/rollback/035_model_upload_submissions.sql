BEGIN;

DO $rollback$
BEGIN
    IF to_regclass('model_upload_submissions') IS NOT NULL THEN
        LOCK TABLE model_upload_submissions IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT FROM model_upload_submissions) THEN
            RAISE EXCEPTION '存在模型包提交记录。请保留这张表及原提交编号，避免回退后重复受理。';
        END IF;
    END IF;
END
$rollback$;

DROP TABLE IF EXISTS model_upload_submissions;

COMMIT;
