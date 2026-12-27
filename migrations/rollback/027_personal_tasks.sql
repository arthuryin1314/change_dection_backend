BEGIN;

-- Drop only this feature's task catalogue. Existing business data and the
-- durable notifications retain their original outcomes. A later upgrade may
-- assign different task IDs, so the old messages must release their targets.
UPDATE operation_notifications SET target_id = NULL
WHERE operation_type IN ('identification', 'binary_change', 'classification_change');
DROP TABLE IF EXISTS personal_task_attempts;
DROP TABLE IF EXISTS personal_tasks;

COMMIT;
