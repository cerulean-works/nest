-- 0048: The verified sweep of archived cluster files (#431 Phase 2, PR B).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- Only a Controller with NEST_ARCHIVE_SWEEP=true writes these columns; the sweep
-- is off by default, and then they stay NULL. With it on, the archiver's thread
-- sweeps an `archived` attempt once NEST_RETENTION_DAYS have passed since it
-- ended and was archived: it deletes the attempt's cluster copy of each file the
-- archive holds whole and verified (a `complete` log stream, the result), and
-- only after the archived bytes and the cluster file have both been re-read and
-- matched the recorded size and sha256. Then it records:
--
--   sweep_status  `swept`: every such file was deleted, or was already gone.
--                 `refused`: a copy did not match (sweep_error says which), so
--                 nothing more of the attempt is deleted, ever.
--   swept_at      when that was recorded.
--   swept_bytes   bytes deleted from the cluster.
--
-- A truncated or missing stream, the source archive and input.pkl are never
-- swept here.
--
-- A sweep of one attempt is fenced like an archive claim: a sweeper claims the
-- row under a new sweep_token until sweep_lease_until, renews it (locking the
-- row and checking token and expiry against clock_timestamp()) before each
-- deletion, and records the outcome only while it still holds the claim. Two
-- Controllers never sweep one attempt at once. Each claim also takes the next
-- sweep_generation, a fencing token the login node keeps beside the attempt's
-- files: every remote step of the sweep runs under a lock there and is refused
-- once a newer generation has fenced the attempt, so a sweeper whose claim ran
-- out while it was paused deletes nothing more, even after its last renewal.
--
-- Additive: existing rows keep NULL (not swept). To stop sweeping, unset
-- NEST_ARCHIVE_SWEEP; the columns stay. Running an older Controller means
-- restoring the pre-upgrade backup, as for every migration.

ALTER TABLE run_archive_jobs
    ADD COLUMN sweep_status text CHECK (sweep_status IN ('swept', 'refused')),
    ADD COLUMN swept_at timestamptz,
    ADD COLUMN swept_bytes bigint CHECK (swept_bytes >= 0),
    ADD COLUMN sweep_error text CHECK (length(sweep_error) <= 500),
    ADD COLUMN sweep_token uuid,
    ADD COLUMN sweep_lease_until timestamptz,
    ADD COLUMN sweep_generation bigint NOT NULL DEFAULT 0 CHECK (sweep_generation >= 0),
    ADD CONSTRAINT run_archive_jobs_sweep_archived
        CHECK (sweep_status IS NULL OR status = 'archived'),
    ADD CONSTRAINT run_archive_jobs_sweep_recorded
        CHECK ((sweep_status IS NULL) = (swept_at IS NULL)),
    ADD CONSTRAINT run_archive_jobs_sweep_error
        CHECK ((sweep_status = 'refused') = (sweep_error IS NOT NULL)),
    ADD CONSTRAINT run_archive_jobs_sweep_claim
        CHECK ((sweep_token IS NULL) = (sweep_lease_until IS NULL)
               AND (sweep_status IS NULL OR sweep_token IS NULL));

CREATE INDEX run_archive_jobs_sweep_due ON run_archive_jobs (platform_id, archived_at)
    WHERE status = 'archived' AND sweep_status IS NULL;
