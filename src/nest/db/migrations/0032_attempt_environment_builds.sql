-- 0032: Record each attempt's environment build as its own step (#288).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- Before the worker is submitted, a call with a Python environment either finds
-- the environment ready on the HPC system (a cache hit) or submits a separate
-- Slurm build job (`env-<job>.out`) and waits for it. One row per attempt says
-- which, so the Console and GetExecution can show a build that is queued,
-- running or failed:
--
--   environment_id  the environment's 64-hex directory name (its cache key)
--   source          'cache_hit' (ready already, no job) or 'build' (a job was
--                   submitted, or its submission began)
--   state           'pending' -> 'running' -> 'succeeded' | 'failed'
--                   (pending may go straight to succeeded or failed when the
--                   Controller never saw the job running). A cache hit is
--                   inserted 'succeeded'. Final states never change.
--   slurm_job_id    the build job; NULL for a cache hit, or while sbatch has not
--                   answered. Set once.
--   queued_at       when the build was submitted (or the cache was checked)
--   started_at      when the Controller first saw the job running; stays NULL
--                   when it never did (it is never filled in after the build
--                   is final, so the recorded duration never changes)
--   finished_at     when it reached a final state
--   failure_reason  why it failed, as the Controller reported it (redacted);
--                   only for 'failed'
--
-- A build whose outcome the Controller lost (the attempt became `unknown`)
-- keeps its last recorded state: unknown is neither success nor failure.
--
-- The rows are written best effort: they describe the build and never decide
-- whether the worker is submitted. Attempts recorded before this migration, or
-- without an environment, have no row.

CREATE TABLE attempt_environment_builds (
    attempt_id      bigint PRIMARY KEY REFERENCES execution_attempts (id) ON DELETE CASCADE,
    environment_id  text NOT NULL CHECK (environment_id ~ '^[0-9a-f]{64}$'),
    source          text NOT NULL CHECK (source IN ('cache_hit', 'build')),
    state           text NOT NULL CHECK (state IN ('pending', 'running', 'succeeded', 'failed')),
    slurm_job_id    bigint CHECK (slurm_job_id > 0),
    queued_at       timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    finished_at     timestamptz,
    failure_reason  text CHECK (length(failure_reason) BETWEEN 1 AND 2000),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT attempt_environment_builds_cache_hit
        CHECK (source = 'build' OR (state = 'succeeded' AND slurm_job_id IS NULL
                                    AND started_at IS NULL)),
    CONSTRAINT attempt_environment_builds_finished
        CHECK ((state IN ('succeeded', 'failed')) = (finished_at IS NOT NULL)),
    CONSTRAINT attempt_environment_builds_started
        CHECK (state <> 'running' OR started_at IS NOT NULL),
    CONSTRAINT attempt_environment_builds_failure
        CHECK (failure_reason IS NULL OR state = 'failed')
);

CREATE FUNCTION nest_attempt_environment_build_transition() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.attempt_id <> OLD.attempt_id OR NEW.environment_id <> OLD.environment_id
       OR NEW.source <> OLD.source OR NEW.queued_at <> OLD.queued_at THEN
        RAISE EXCEPTION 'an environment build''s attempt, environment, source and queue time never change'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'attempt_environment_builds_identity_immutable';
    END IF;
    IF OLD.slurm_job_id IS NOT NULL AND NEW.slurm_job_id IS DISTINCT FROM OLD.slurm_job_id THEN
        RAISE EXCEPTION 'an environment build''s Slurm job ID is set once'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'attempt_environment_builds_job_immutable';
    END IF;
    IF OLD.started_at IS NOT NULL AND NEW.started_at IS DISTINCT FROM OLD.started_at THEN
        RAISE EXCEPTION 'an environment build''s start time is set once'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'attempt_environment_builds_started_immutable';
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state AND NOT (
        (OLD.state = 'pending' AND NEW.state IN ('running', 'succeeded', 'failed'))
        OR (OLD.state = 'running' AND NEW.state IN ('succeeded', 'failed'))
    ) THEN
        RAISE EXCEPTION 'environment build state % cannot become %', OLD.state, NEW.state
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'attempt_environment_builds_transition';
    END IF;
    IF OLD.state IN ('succeeded', 'failed') AND (
        NEW.finished_at IS DISTINCT FROM OLD.finished_at
        OR NEW.started_at IS DISTINCT FROM OLD.started_at
        OR NEW.failure_reason IS DISTINCT FROM OLD.failure_reason
        OR NEW.slurm_job_id IS DISTINCT FROM OLD.slurm_job_id
    ) THEN
        RAISE EXCEPTION 'a finished environment build never changes'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'attempt_environment_builds_final';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER attempt_environment_builds_transition BEFORE UPDATE ON attempt_environment_builds
    FOR EACH ROW EXECUTE FUNCTION nest_attempt_environment_build_transition();
