-- 0041: Record when the worker's own sbatch was started (#352).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- sbatch_started_at (0023) is an attempt's FIRST sbatch, so for a run that built
-- its environment it is the build job's, and Nest kept no time for the worker's
-- own sbatch. worker_sbatch_at is the time the Controller passed the durable fence
-- immediately before the worker's sbatch (never an environment build's): when
-- submission began, not proof that the command ran or that Slurm accepted a job.
-- Set once.
--
-- Additive and nullable. Existing attempts are not backfilled: NULL means "not
-- recorded", and no time is estimated.

ALTER TABLE execution_attempts
    ADD COLUMN worker_sbatch_at timestamptz;
