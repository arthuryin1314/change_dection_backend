BEGIN;

ALTER TABLE change_requests
    ALTER COLUMN change_result_id DROP NOT NULL,
    ADD COLUMN IF NOT EXISTS unaccepted_inputs_sha256 VARCHAR(64);

-- Before this migration, deleting a successful result could leave only its merged predecessor.
UPDATE change_requests AS request
SET change_result_id = NULL, request_fingerprint = 'deleted', retry_of_request_id = NULL,
    before_source = NULL, after_source = NULL
FROM change_results AS merged
WHERE request.change_result_id = merged.id AND merged.phase = 'MERGED'
  AND NOT EXISTS (
      SELECT 1 FROM change_results AS winner
      WHERE winner.id = (merged.error_data->>'merged_into')::bigint
  );

COMMIT;
