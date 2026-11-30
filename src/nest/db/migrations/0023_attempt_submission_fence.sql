-- 0023: Durable sbatch fence and cancellation intent of execution attempts (C03/C04).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- Before this migration a `submitting` attempt that lost its Controller could only
-- become `unknown`: nothing recorded whether `sbatch` had been reached. Each
-- attempt now records that durably, and so does a request to cancel it.
--
-- sbatch_fence:
--   NULL      an attempt recorded before this migration, or by a Controller that
--             does not fence; recovery treats it as before (`unknown`).
--   'armed'   recorded by a fencing Controller: no `sbatch` (environment build or
--             worker) has been issued for it. Recovery may settle it as a known
--             failure, and a cancellation as cancelled, both releasing its
--             reservation, because no Slurm job can exist.
--   'passed'  an `sbatch` for it may have run. sbatch_started_at says when the
--             fence was first passed. Only Slurm or operator evidence settles it.
--
-- The fence is passed by a conditional, row-locked update immediately before
-- every `sbatch`, and only while the attempt is still `submitting` and nobody has
-- asked to cancel it. Recovery and cancellation change the same row under the
-- same lock, so either the fence passes first (and the attempt is then treated as
-- possibly submitted) or they do (and no `sbatch` follows). It never goes back.
--
-- cancel_requested_at / cancel_requested_by: when, and by which Nest User, a
-- cancellation was requested. Set once and never changed. An attempt with a
-- Slurm job keeps its reservation until Slurm reports a final state; the request
-- alone never settles it. cancel_signalled_at: when `scancel` was last sent for the
-- exact recorded job, so a lost reply or a restart re-signals it.

ALTER TABLE execution_attempts
    ADD COLUMN sbatch_fence text CHECK (sbatch_fence IN ('armed', 'passed')),
    ADD COLUMN sbatch_started_at timestamptz,
    ADD COLUMN cancel_requested_at timestamptz,
    ADD COLUMN cancel_requested_by uuid REFERENCES users (id) ON DELETE RESTRICT,
    ADD COLUMN cancel_signalled_at timestamptz,
    ADD CONSTRAINT execution_attempts_sbatch_started
        CHECK ((sbatch_fence = 'passed') = (sbatch_started_at IS NOT NULL)),
    ADD CONSTRAINT execution_attempts_cancel_requested_by
        CHECK (cancel_requested_by IS NULL OR cancel_requested_at IS NOT NULL),
    ADD CONSTRAINT execution_attempts_cancel_signalled
        CHECK (cancel_signalled_at IS NULL OR cancel_requested_at IS NOT NULL);

CREATE INDEX execution_attempts_cancel_pending ON execution_attempts (platform_id, id)
    WHERE cancel_requested_at IS NOT NULL
      AND status IN ('submitting', 'submitted', 'running', 'unknown');

CREATE FUNCTION nest_execution_attempt_fence() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.sbatch_fence = 'passed' OR NEW.sbatch_started_at IS NOT NULL
           OR NEW.cancel_requested_at IS NOT NULL OR NEW.cancel_signalled_at IS NOT NULL THEN
            RAISE EXCEPTION 'a new execution attempt starts with its fence armed and no cancellation'
                USING ERRCODE = 'check_violation',
                      CONSTRAINT = 'execution_attempts_fence_insert';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.sbatch_fence IS DISTINCT FROM OLD.sbatch_fence THEN
        IF NOT (OLD.sbatch_fence = 'armed' AND NEW.sbatch_fence = 'passed') THEN
            RAISE EXCEPTION 'the sbatch fence only moves from armed to passed'
                USING ERRCODE = 'check_violation',
                      CONSTRAINT = 'execution_attempts_fence_transition';
        END IF;
        IF OLD.status <> 'submitting' OR NEW.status <> 'submitting'
           OR OLD.cancel_requested_at IS NOT NULL OR NEW.cancel_requested_at IS NOT NULL THEN
            RAISE EXCEPTION 'the sbatch fence passes only for a submitting attempt nobody cancelled'
                USING ERRCODE = 'check_violation',
                      CONSTRAINT = 'execution_attempts_fence_closed';
        END IF;
    END IF;
    IF NEW.sbatch_started_at IS DISTINCT FROM OLD.sbatch_started_at
       AND OLD.sbatch_started_at IS NOT NULL THEN
        RAISE EXCEPTION 'execution_attempts.sbatch_started_at is immutable once recorded'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'execution_attempts_sbatch_started_immutable';
    END IF;
    IF (NEW.cancel_requested_at IS DISTINCT FROM OLD.cancel_requested_at
        OR NEW.cancel_requested_by IS DISTINCT FROM OLD.cancel_requested_by) THEN
        IF OLD.cancel_requested_at IS NOT NULL THEN
            RAISE EXCEPTION 'a cancellation request is recorded once'
                USING ERRCODE = 'check_violation',
                      CONSTRAINT = 'execution_attempts_cancel_immutable';
        END IF;
        IF OLD.status NOT IN ('submitting', 'submitted', 'running', 'unknown') THEN
            RAISE EXCEPTION 'only a live execution attempt can be asked to cancel'
                USING ERRCODE = 'check_violation',
                      CONSTRAINT = 'execution_attempts_cancel_live';
        END IF;
    END IF;
    -- A submitting attempt is cancelled without Slurm evidence only when its
    -- fence proves no sbatch was issued for it, or (an environment build that
    -- finished) its Controller recorded the reason. A Slurm-reported
    -- cancellation always comes with a job ID.
    IF NEW.status = 'cancelled' AND OLD.status = 'submitting'
       AND NEW.cancel_requested_at IS NULL THEN
        RAISE EXCEPTION 'a submitting attempt is cancelled only on request'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'execution_attempts_cancel_requested';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER execution_attempts_fence BEFORE INSERT OR UPDATE ON execution_attempts
    FOR EACH ROW EXECUTE FUNCTION nest_execution_attempt_fence();
