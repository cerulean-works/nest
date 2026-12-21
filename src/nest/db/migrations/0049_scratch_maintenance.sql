-- 0049: Scratch maintenance: input.pkl deletion and disk reports (#431 Phase 2, PR C).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- attempt_input_deletions records, once per final attempt, what became of its
-- input.pkl (maintainer decision 6 on #431: it may hold user data and is never
-- archived). Only a Controller with NEST_INPUT_DELETE_AT_TERMINAL=true writes it;
-- that is off by default, and the table then stays empty. A row is written only
-- for an attempt that is final (succeeded, failed or cancelled) and has its own
-- attempt directory, and only after the login node answered:
--
--   deleted  input.pkl was a regular file in the attempt's own directory and
--            was removed.
--   missing  there was no input.pkl (any more).
--   refused  something other than a regular file had the name, or the
--            directory was not the attempt's own (detail says which); nothing
--            was removed, and it is never tried again.
--
-- A try the login node did not answer writes nothing, so the attempt stays due.
--
-- platform_disk_reports keeps each Platform's latest disk check (NEST_DISK_CHECK,
-- off by default): the fullest of its work file systems, as a level and a
-- percentage. It holds no path, host or file system name.
--
-- Environment GC (NEST_ENV_GC_DAYS) needs no table: what it may remove is
-- decided from executions.requested_options and the login node's own marker.
--
-- Additive: no existing row or column changes. To stop, unset the settings; the
-- tables stay. Running an older Controller means restoring the pre-upgrade
-- backup, as for every migration.

CREATE TABLE attempt_input_deletions (
    attempt_id  bigint PRIMARY KEY REFERENCES execution_attempts (id) ON DELETE CASCADE,
    platform_id uuid NOT NULL REFERENCES hpc_platforms (id) ON DELETE RESTRICT,
    outcome     text NOT NULL CHECK (outcome IN ('deleted', 'missing', 'refused')),
    detail      text CHECK (length(detail) BETWEEN 1 AND 200),
    recorded_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((outcome = 'refused') = (detail IS NOT NULL))
);

CREATE INDEX attempt_input_deletions_platform ON attempt_input_deletions (platform_id, outcome);

CREATE TABLE platform_disk_reports (
    platform_id  uuid PRIMARY KEY REFERENCES hpc_platforms (id) ON DELETE CASCADE,
    level        text NOT NULL CHECK (level IN ('ok', 'high', 'critical', 'unknown')),
    used_percent smallint CHECK (used_percent BETWEEN 0 AND 100),
    checked_at   timestamptz NOT NULL DEFAULT now(),
    CHECK ((level = 'unknown') = (used_percent IS NULL))
);
