-- 0039: Stamp finished_at on failed executions (#323).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- Until now an execution's finished_at was set only when it succeeded or was
-- cancelled (0014): a 'failed' execution, which a retry may still resume, kept it
-- NULL even though its attempt had finished. From this migration on every
-- execution whose latest attempt is final carries the time it finished:
--
--   finished_at  set when the execution becomes 'succeeded', 'failed' or
--                'cancelled'; cleared when a retry moves a 'failed' execution
--                back to 'active'. NULL while 'pending' or 'active'.
--
-- Existing failed executions are backfilled from their latest attempt, which the
-- 0014 lifecycle trigger guarantees is the 'failed' attempt and whose own
-- finished_at the 0014 check guarantees is set, so the value is the exact time
-- that attempt finished, not an estimate. updated_at is left as it is, and no row
-- is inserted or deleted.
--
-- The 0014 lifecycle trigger is deferred until the transaction ends; here it
-- runs as each row is updated instead, so the new check can be added in the same
-- transaction.

ALTER TABLE executions DROP CONSTRAINT executions_check;

SET CONSTRAINTS executions_status_follows_attempts IMMEDIATE;

UPDATE executions e
SET finished_at = a.finished_at
FROM (
    SELECT DISTINCT ON (execution_id) execution_id, finished_at
    FROM execution_attempts
    ORDER BY execution_id, attempt_number DESC
) a
WHERE a.execution_id = e.execution_id
  AND e.status = 'failed'
  AND e.finished_at IS NULL;

ALTER TABLE executions ADD CONSTRAINT executions_finished_at
    CHECK ((status IN ('succeeded', 'failed', 'cancelled')) = (finished_at IS NOT NULL));
