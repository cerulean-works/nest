-- 0042: Settle executions whose admission never completed (#349).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- An execution is registered 'pending' before its first attempt is recorded.
-- When admission stops in between (the call was refused, the client went away,
-- the Controller restarted), the execution has no attempt and, until now, stayed
-- 'pending' for good. The Controller's recovery sweep now settles such an
-- execution once it is older than a grace period:
--
--   error_kind   'admission_abandoned' while the execution is 'failed' with no
--                attempt; NULL otherwise. Cleared by this migration's transition
--                trigger when a retry moves the execution back to 'active'.
--
-- The execution becomes 'failed' (terminal, finished_at set), so a later retry
-- with the same idempotency key may still start its first attempt, as for any
-- failed execution. Only 'pending' -> 'failed' with this error kind is added to
-- the allowed transitions, and the lifecycle check accepts a 'failed' execution
-- without an attempt only with it. No existing row changes, and none is deleted.

ALTER TABLE executions ADD COLUMN error_kind text;

ALTER TABLE executions ADD CONSTRAINT executions_error_kind
    CHECK (error_kind IS NULL OR (error_kind = 'admission_abandoned' AND status = 'failed'));

-- The recovery sweep finds stale 'pending' executions by age.
CREATE INDEX executions_pending ON executions (updated_at) WHERE status = 'pending';

CREATE OR REPLACE FUNCTION nest_execution_transition() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
        (OLD.status = 'pending' AND NEW.status = 'active')
        OR (OLD.status = 'pending' AND NEW.status = 'failed'
            AND NEW.error_kind = 'admission_abandoned')
        OR (OLD.status = 'active' AND NEW.status IN ('succeeded', 'failed', 'cancelled'))
        OR (OLD.status = 'failed' AND NEW.status = 'active')
    ) THEN
        RAISE EXCEPTION 'execution cannot move from % to %', OLD.status, NEW.status
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'executions_status_transition';
    END IF;
    IF OLD.status IN ('succeeded', 'cancelled')
       AND NEW.finished_at IS DISTINCT FROM OLD.finished_at THEN
        RAISE EXCEPTION 'a finished execution keeps its finished_at'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'executions_status_transition';
    END IF;
    -- A retry of an abandoned execution starts its first attempt: the kind no
    -- longer describes it.
    IF OLD.status = 'failed' AND NEW.status = 'active' THEN
        NEW.error_kind := NULL;
    END IF;
    RETURN NEW;
END;
$$;

-- As in 0014, except that a 'failed' execution without an attempt is one whose
-- admission was abandoned; any other execution with that error kind is refused.
CREATE OR REPLACE FUNCTION nest_check_execution_lifecycle() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    eid text := NEW.execution_id;
    current text;
    abandoned boolean;
    latest text;
    expected text;
BEGIN
    SELECT status, error_kind IS NOT DISTINCT FROM 'admission_abandoned'
        INTO current, abandoned FROM executions WHERE execution_id = eid;
    SELECT status INTO latest FROM execution_attempts
        WHERE execution_id = eid ORDER BY attempt_number DESC LIMIT 1;
    expected := CASE
        WHEN abandoned AND latest IS NULL THEN 'failed'
        WHEN abandoned THEN NULL
        WHEN latest IS NULL THEN 'pending'
        WHEN latest IN ('submitting', 'submitted', 'running', 'unknown') THEN 'active'
        ELSE latest
    END;
    IF current IS DISTINCT FROM expected THEN
        RAISE EXCEPTION 'execution % is % but its attempts say %', eid, current, expected
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'executions_status_follows_attempts';
    END IF;
    RETURN NULL;
END;
$$;

-- A settled execution that a retry (or an admission that lost the race with the
-- sweep) moves back to 'active' is recorded in the security audit log as
-- 'execution.revived', in the same transaction, whoever writes it. Its
-- finished_at is cleared by the writer (executions_finished_at requires it) and
-- its error_kind by nest_execution_transition above.
CREATE FUNCTION nest_security_audit_execution_revived() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM nest_security_audit(
        'execution.revived', p_project => NEW.project_id,
        p_resource_type => 'execution', p_resource_id => NEW.execution_id,
        p_reason => 'admission_abandoned',
        p_details => jsonb_build_object('kind', NEW.kind, 'settled_at', OLD.finished_at));
    RETURN NULL;
END;
$$;

CREATE TRIGGER executions_audit_revived AFTER UPDATE OF status ON executions
    FOR EACH ROW
    WHEN (OLD.error_kind = 'admission_abandoned' AND NEW.status = 'active')
    EXECUTE FUNCTION nest_security_audit_execution_revived();

-- The settlement itself is recorded as 'execution.settled' in the same
-- transaction, so a crash or failed audit write can never leave a settled
-- execution without its record. The sweep passes the grace period it applied in
-- the transaction-local setting nest.abandon_grace_seconds.
CREATE FUNCTION nest_security_audit_execution_settled() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM nest_security_audit(
        'execution.settled', p_project => NEW.project_id,
        p_resource_type => 'execution', p_resource_id => NEW.execution_id,
        p_reason => 'admission_abandoned',
        p_details => jsonb_build_object(
            'kind', NEW.kind, 'created_at', NEW.created_at,
            'last_updated_at', OLD.updated_at,
            'grace_seconds',
            NULLIF(current_setting('nest.abandon_grace_seconds', true), '')::bigint));
    RETURN NULL;
END;
$$;

CREATE TRIGGER executions_audit_settled AFTER UPDATE OF status ON executions
    FOR EACH ROW
    WHEN (OLD.status = 'pending' AND NEW.status = 'failed')
    EXECUTE FUNCTION nest_security_audit_execution_settled();
