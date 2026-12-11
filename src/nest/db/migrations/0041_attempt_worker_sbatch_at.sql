-- 0041: Record when the worker's own sbatch ran (#352).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- sbatch_started_at (0023) is an attempt's FIRST sbatch, so for a run that built
-- its environment it is the build job's, and Nest kept no time for the worker's
-- own sbatch. worker_sbatch_at is that time: set once, when the Controller passes
-- the sbatch fence for the worker's job (never for an environment build).
--
-- Additive and nullable. Existing attempts are not backfilled: NULL means "not
-- recorded", and no time is estimated.

ALTER TABLE execution_attempts
    ADD COLUMN worker_sbatch_at timestamptz;
