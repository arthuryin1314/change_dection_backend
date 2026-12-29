-- 仅退役当前 schema 中空的或只含已过期令牌的旧表。
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '3s';

DO $retire$
DECLARE
    relation text := format('%I.usertoken', current_schema());
    has_tokens_without_confirmed_expiration boolean;
BEGIN
    IF to_regclass(relation) IS NULL THEN
        RETURN;
    END IF;

    -- 等待旧写入完成后锁表，再用同一时刻核对全部记录。
    EXECUTE format('LOCK TABLE %s IN ACCESS EXCLUSIVE MODE', relation);
    IF EXISTS (
        SELECT FROM pg_catalog.pg_attribute WHERE attrelid = to_regclass(relation)
          AND attname = 'expire_at' AND atttypid = 'timestamptz'::regtype AND NOT attisdropped
    ) THEN
        EXECUTE format('SELECT EXISTS (SELECT FROM %s WHERE (expire_at < $1) IS NOT TRUE)', relation)
            INTO has_tokens_without_confirmed_expiration USING clock_timestamp();
    ELSE
        -- 类型或字段与历史定义不符时，只允许退役空表。
        EXECUTE format('SELECT EXISTS (SELECT FROM %s)', relation)
            INTO has_tokens_without_confirmed_expiration;
    END IF;
    IF has_tokens_without_confirmed_expiration THEN
        RAISE EXCEPTION '% 仍有未过期或无法确认已过期的旧令牌，取消退役', relation;
    END IF;

    EXECUTE format('DROP TABLE %s RESTRICT', relation);
END
$retire$;

COMMIT;
