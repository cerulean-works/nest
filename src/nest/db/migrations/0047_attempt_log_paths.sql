-- 0047: Attempt-specific worker and build log paths (#431 Phase 2, gate 3).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A worker or environment build job's Slurm output used to be written to
-- `<worker_workdir>/worker-<job>.out` (`env-<job>.out`), named by its Slurm job ID
-- alone. Slurm can hand an ID out again, so such a file cannot be shown to belong
-- to one attempt. A Controller of this release passes `sbatch --output` into the
-- attempt's own directory instead, and records that it did when it passes the
-- attempt's sbatch fence, immediately before that sbatch:
--
--   worker_log_in_attempt  the worker job's output is `<attempt dir>/worker-<job>.out`
--   build_log_in_attempt   the environment build's is `<attempt dir>/env-<job>.out`
--
-- Both are set once, by the fence that precedes that sbatch, and never change.
-- The run archive copies a worker or build log only when its flag is set; every
-- other log (an attempt submitted before this release, or by an older
-- Controller) is refused as `provenance_mismatch` and nothing of it is kept.
--
-- Additive: existing attempts keep `false`, which reads their logs where they
-- were written. No row is rewritten.

ALTER TABLE execution_attempts
    ADD COLUMN worker_log_in_attempt boolean NOT NULL DEFAULT false,
    ADD COLUMN build_log_in_attempt boolean NOT NULL DEFAULT false;
