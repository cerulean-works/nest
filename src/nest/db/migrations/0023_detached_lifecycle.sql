-- 0023: Durable detached execution, cancellation and the sbatch fence (C03/C04, #125).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- Cancellation request (executions.cancel_requested_at / cancel_requested_by):
-- recorded once, by the User who asked, before the Controller acts on Slurm, so a
-- lost response, a duplicate request or a Controller restart never loses it. Once
-- set it never changes, and an execution with a recorded request never receives
-- another attempt. The request alone never settles anything: an attempt becomes
-- `cancelled` only when no Slurm job can exist for it (cancelled before its
-- sbatch, see below) or when Slurm itself reports the job CANCELLED.
--
-- The sbatch fence (execution_attempts.sbatch_fenced / sbatch_started_at): every
-- attempt this release records is fenced. Immediately before its first `sbatch`
-- (the environment build's or the worker's), the Controller records
-- sbatch_started_at, in a transaction that locks the attempt and refuses when the
-- attempt is no longer `submitting` or its execution has a cancellation request.
-- So for a fenced attempt without sbatch_started_at, no Slurm job was or will ever
-- be submitted: restart recovery may settle it as a known failure (releasing its
-- reservation) instead of `unknown`, and a cancellation may settle it at once.
-- Attempts recorded before this migration are not fenced (false) and keep the
-- earlier, conservative recovery: `unknown` until reconciled.
--
-- execution_attempts.cancel_sent_at: when the Controller last claimed the right
-- to send `scancel` for the attempt's exact recorded job, so replicas and restarts
-- resend at a bounded rate instead of all at once. Informational for operators.

ALTER TABLE executions
    ADD COLUMN cancel_requested_at timestamptz,
    ADD COLUMN cancel_requested_by uuid REFERENCES users (id) ON DELETE RESTRICT,
    ADD CONSTRAINT executions_cancel_request_complete
        CHECK ((cancel_requested_at IS NULL) = (cancel_requested_by IS NULL));

CREATE FUNCTION nest_execution_cancel_request() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.cancel_requested_at IS NOT NULL AND (
        NEW.cancel_requested_at IS DISTINCT FROM OLD.cancel_requested_at
        OR NEW.cancel_requested_by IS DISTINCT FROM OLD.cancel_requested_by
    ) THEN
        RAISE EXCEPTION 'a recorded cancellation request never changes'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'executions_cancel_request_immutable';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER executions_cancel_request BEFORE UPDATE ON executions
    FOR EACH ROW EXECUTE FUNCTION nest_execution_cancel_request();

ALTER TABLE execution_attempts
    ADD COLUMN sbatch_fenced boolean NOT NULL DEFAULT false,
    ADD COLUMN sbatch_started_at timestamptz,
    ADD COLUMN cancel_sent_at timestamptz,
    ADD CONSTRAINT execution_attempts_sbatch_started_fenced
        CHECK (sbatch_started_at IS NULL OR sbatch_fenced),
    ADD CONSTRAINT execution_attempts_job_after_fence
        CHECK (NOT sbatch_fenced OR slurm_job_id IS NULL OR sbatch_started_at IS NOT NULL);

CREATE FUNCTION nest_execution_attempt_fence() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.sbatch_fenced IS DISTINCT FROM OLD.sbatch_fenced THEN
        RAISE EXCEPTION 'execution_attempts.sbatch_fenced is immutable'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'execution_attempts_sbatch_fence_immutable';
    END IF;
    IF NEW.sbatch_started_at IS DISTINCT FROM OLD.sbatch_started_at AND (
        OLD.sbatch_started_at IS NOT NULL OR OLD.status <> 'submitting'
    ) THEN
        RAISE EXCEPTION 'sbatch_started_at is recorded once, while the attempt is submitting'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'execution_attempts_sbatch_fence_immutable';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER execution_attempts_fence BEFORE UPDATE ON execution_attempts
    FOR EACH ROW EXECUTE FUNCTION nest_execution_attempt_fence();

-- The reconciler's lookups: live attempts of cancelled-requested or detached executions.
CREATE INDEX executions_cancel_requested ON executions (cancel_requested_at)
    WHERE cancel_requested_at IS NOT NULL;
