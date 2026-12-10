-- 0037: Keep the end of a failed environment build's log (#234).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- The build log (`env-<job>.out`) belongs to the Platform's service user, so a
-- Project member cannot read why their call's build failed. When Slurm reports a
-- build failed, the Controller reads the end of its log once and keeps a short
-- excerpt with the build:
--
--   log_tail  its last lines (at most 40 lines and 2,000 characters as the
--             Controller writes it; 4,000 allowed), with the Platform's work
--             directories, home directories, Slurm accounts and HPC user hidden
--             and URL credentials, tokens and known secrets masked. Only for
--             'failed'; NULL when the log could not be read, and for every build
--             before this migration (they are not backfilled).
--
-- It is written in the same update that makes the build final and never changes
-- afterwards. GetExecution and the Console show it only to callers who may read
-- the execution's output.

ALTER TABLE attempt_environment_builds
    ADD COLUMN log_tail text CHECK (length(log_tail) BETWEEN 1 AND 4000),
    ADD CONSTRAINT attempt_environment_builds_log_tail
        CHECK (log_tail IS NULL OR state = 'failed');

CREATE OR REPLACE FUNCTION nest_attempt_environment_build_transition() RETURNS trigger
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
        OR NEW.log_tail IS DISTINCT FROM OLD.log_tail
        OR NEW.slurm_job_id IS DISTINCT FROM OLD.slurm_job_id
    ) THEN
        RAISE EXCEPTION 'a finished environment build never changes'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'attempt_environment_builds_final';
    END IF;
    RETURN NEW;
END;
$$;
