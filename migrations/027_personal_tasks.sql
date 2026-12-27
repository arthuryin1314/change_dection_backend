BEGIN;

CREATE TABLE IF NOT EXISTS personal_tasks (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES user_info(id) ON DELETE CASCADE,
    kind VARCHAR(32) NOT NULL,
    current_attempt_no INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    legacy_unverified BOOLEAN NOT NULL DEFAULT FALSE,
    CONSTRAINT ck_personal_task_kind CHECK (kind IN ('identification', 'binary_change', 'classification_change'))
);
CREATE INDEX IF NOT EXISTS ix_personal_tasks_owner_created ON personal_tasks (user_id, created_at, id);

CREATE TABLE IF NOT EXISTS personal_task_attempts (
    task_id INTEGER NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,
    attempt_no INTEGER NOT NULL,
    business_id VARCHAR(36) NOT NULL,
    inference_job_id VARCHAR(32),
    operation_id UUID,
    status VARCHAR(16) NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    failure JSON,
    PRIMARY KEY (task_id, attempt_no),
    CONSTRAINT ck_personal_attempt_status CHECK (status IN ('PROCESSING', 'SUCCEEDED', 'FAILED', 'TIMEOUT'))
);
CREATE INDEX IF NOT EXISTS ix_personal_attempt_business ON personal_task_attempts (business_id);
CREATE INDEX IF NOT EXISTS ix_personal_attempt_active_job
    ON personal_task_attempts (inference_job_id) WHERE status = 'PROCESSING';

-- Startup can create empty tables before an existing database is upgraded.
-- The table comment records completion independently of how it was created.
LOCK TABLE personal_tasks IN SHARE ROW EXCLUSIVE MODE;
DO $backfill$
BEGIN
IF obj_description('personal_tasks'::regclass, 'pg_class') IS DISTINCT FROM 'Legacy personal task backfill complete (027)' THEN
-- A surviving result reference can come from reuse of an independent submission.
-- Only the originating request's CREATED disposition proves internal creation.
WITH RECURSIVE internal_classifications AS (
    SELECT DISTINCT comparison.user_id, period.result_id
    FROM change_results comparison
    JOIN change_requests request ON request.user_id = comparison.user_id AND request.request_id = comparison.request_id
    CROSS JOIN LATERAL (VALUES
        (comparison.submitted_inputs->'before'->>'result_id', request.before_source),
        (comparison.submitted_inputs->'after'->>'result_id', request.after_source)
    ) period(result_id, disposition)
    WHERE period.disposition = 'CREATED' AND period.result_id IS NOT NULL
), comparison_edges AS (
    SELECT comparison.id, comparison.user_id, parent.id AS previous_id
    FROM change_results comparison
    LEFT JOIN change_requests request
        ON request.user_id = comparison.user_id AND request.request_id = comparison.request_id
    LEFT JOIN change_requests previous
        ON previous.user_id = comparison.user_id AND previous.request_id = request.retry_of_request_id
    LEFT JOIN change_results parent ON parent.id = previous.change_result_id AND parent.user_id = comparison.user_id
        AND parent.phase <> 'MERGED' AND (parent.created_at, parent.id) < (comparison.created_at, comparison.id)
    WHERE comparison.phase <> 'MERGED'
), comparison_chains AS (
    SELECT id, user_id, id AS first_id FROM comparison_edges WHERE previous_id IS NULL
    UNION ALL
    SELECT child.id, child.user_id, parent.first_id
    FROM comparison_edges child JOIN comparison_chains parent
        ON child.user_id = parent.user_id AND child.previous_id = parent.id
), legacy_attempts AS (
    SELECT result.user_id, 'identification' AS kind, result.id AS chain_key, result.id AS business_id,
           job.id AS inference_job_id,
           CASE WHEN result.status = 'FAILED' AND job.status = 'TIMEOUT' THEN 'TIMEOUT' ELSE result.status END AS status,
           result.created_at AS started_at, COALESCE(result.completed_at, job.finished_at) AS finished_at,
           CASE WHEN result.status = 'FAILED' THEN json_build_object('code', COALESCE(
               job.failure->>'code', substring(result.failure_detail FROM '^([A-Z][A-Z0-9_]{0,63}): '),
               'IDENTIFICATION_FAILED'
           )) END AS failure,
           TRUE AS legacy_unverified
    FROM classification_results result
    LEFT JOIN (inference_jobs job JOIN classification_results target ON target.id = job.result_id)
        ON target.user_id = result.user_id AND target.identity_sha256 = result.identity_sha256
        AND (job.id = result.inference_job_id OR (result.inference_job_id IS NULL AND job.result_id = result.id))
    WHERE NOT EXISTS (SELECT 1 FROM internal_classifications internal
                      WHERE internal.user_id = result.user_id AND internal.result_id = result.id)
    UNION ALL
    SELECT result.user_id, 'binary_change', result.id, result.id, job.id,
           CASE WHEN job.status IN ('QUEUED', 'RUNNING') THEN 'PROCESSING' ELSE job.status END,
           job.created_at, job.finished_at,
           CASE WHEN job.status IN ('FAILED', 'TIMEOUT') THEN json_build_object('code', job.failure->>'code') END,
           FALSE
    FROM binary_change_results result JOIN inference_jobs job ON job.binary_result_id = result.id
    UNION ALL
    SELECT result.user_id, 'classification_change', chain.first_id::TEXT, result.id::TEXT, NULL,
           result.status, result.created_at, result.completed_at,
           CASE WHEN result.status = 'FAILED'
                THEN json_build_object('code', result.error_code, 'message', result.error_message,
                                       'periods', COALESCE(period_failures.details, '{}'::JSON)) END,
           FALSE
    FROM change_results result JOIN comparison_chains chain ON chain.id = result.id
    LEFT JOIN LATERAL (
        SELECT json_object_agg(period.name, json_build_object('code', reason.code)) AS details
        FROM (VALUES ('before'), ('after')) period(name)
        CROSS JOIN LATERAL (VALUES (COALESCE(
            substring(result.error_data->'period_progress'->period.name->'failure'->>'code' FROM '^([A-Z][A-Z0-9_]{0,63})$'),
            substring(result.error_data->'periods'->period.name->>'code' FROM '^([A-Z][A-Z0-9_]{0,63})$'),
            -- The old reason stored "CODE: diagnostic". Copy only the code.
            substring(result.error_data->'periods'->period.name->>'reason' FROM '^([A-Z][A-Z0-9_]{0,63})($|: )')
        ))) reason(code)
        WHERE reason.code IS NOT NULL
    ) period_failures ON result.status = 'FAILED'
), untracked_chains AS (
    SELECT legacy.user_id, legacy.kind, legacy.chain_key,
           COUNT(*)::INTEGER AS attempt_count, MIN(legacy.started_at) AS created_at,
           BOOL_OR(legacy.legacy_unverified) AS legacy_unverified
    FROM legacy_attempts legacy
    LEFT JOIN personal_task_attempts existing_attempt ON existing_attempt.business_id = legacy.business_id
    LEFT JOIN personal_tasks existing_task ON existing_task.id = existing_attempt.task_id
        AND existing_task.user_id = legacy.user_id AND existing_task.kind = legacy.kind
    GROUP BY legacy.user_id, legacy.kind, legacy.chain_key
    HAVING COUNT(existing_task.id) = 0
), assigned_ids AS MATERIALIZED (
    SELECT nextval(pg_get_serial_sequence('personal_tasks', 'id')) AS task_id, chain.* FROM untracked_chains chain
), inserted AS (
    INSERT INTO personal_tasks (id, user_id, kind, current_attempt_no, created_at, legacy_unverified)
    SELECT task_id, user_id, kind, attempt_count, created_at, legacy_unverified FROM assigned_ids
    RETURNING id
)
INSERT INTO personal_task_attempts (task_id, attempt_no, business_id, inference_job_id, status, started_at, finished_at, failure)
SELECT inserted.id, ROW_NUMBER() OVER (PARTITION BY inserted.id ORDER BY legacy.started_at,
       CASE WHEN legacy.kind = 'classification_change' THEN legacy.business_id::BIGINT END, legacy.business_id),
       legacy.business_id, legacy.inference_job_id, legacy.status, legacy.started_at, legacy.finished_at, legacy.failure
FROM inserted JOIN assigned_ids assigned ON assigned.task_id = inserted.id
JOIN legacy_attempts legacy USING (user_id, kind, chain_key);

COMMENT ON TABLE personal_tasks IS 'Legacy personal task backfill complete (027)';
END IF;
END
$backfill$;

COMMIT;
