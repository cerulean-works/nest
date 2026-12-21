-- 0045: Log excerpts and the run archive's index (#392 a, b; #431 Phase 1).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- Only a Controller with NEST_ARCHIVE_BACKEND set writes these tables; with the
-- default (`none`) they stay empty and nothing else changes. Large bytes never go
-- into PostgreSQL: the archive's objects live in the archive store, and these
-- rows only index them.
--
-- run_archive_jobs is the archiver's durable queue, one row per final attempt
-- (succeeded, failed or cancelled, with a Slurm job ID) of an `execution`. The
-- archiver of the attempt's Platform adds rows for final attempts that have
-- none, claims due rows for a lease under a new lease_token, which every write
-- for the row must still match (so a stale archiver writes nothing), and moves
-- each to:
--
--   archived  every stream and the result were read and either archived and
--             verified, or recorded as missing in run_log_streams.
--   failed    it stopped retrying after its last try (last_error says why).
--
-- run_log_excerpts keeps at most 64 KiB of each log stream: the whole file, in
-- `head`, when it is at most 64 KiB, else its first and last 32 KiB, decoded as
-- UTF-8 with replacement, with every secret the Controller registered masked
-- when written. `rank` is NULL for a
-- single-process call and for the worker and build logs.
--
-- run_artifacts indexes every archived object: a log segment (`log`, its bytes
-- from `byte_offset` of its stream), a stream manifest (`manifest`), a result
-- (`result`, output.pkl) or the attempt's source archive (`source`,
-- source.tar.gz). input.pkl is never archived: it may hold user data. verified_at is when the store's size and sha256 were
-- checked against the recorded ones; only a verified object is ever read.
--
-- run_log_streams holds each stream's state: `complete` (every byte archived),
-- `complete_truncated` (the stream was longer than the cap: the bytes from
-- gap_start to gap_end were not archived) or `incomplete` with a reason:
-- `file_missing`, or `provenance_mismatch` for a log named by a Slurm job ID
-- that could not be shown to be the attempt's own (another attempt has the ID,
-- or the file was written outside the job's time), of which nothing is kept.
-- A complete stream names its verified manifest.
--
-- Nothing here expires: the archive is kept forever (maintainer decision 3 on
-- #431), and no cluster file is deleted by this phase.
--
-- Additive: no existing row or column changes. To stop archiving, set
-- NEST_ARCHIVE_BACKEND=none; the tables stay. Running an older Controller means
-- restoring the pre-upgrade backup, as for every migration (see "0045: Run
-- archive" in the database docs).

CREATE TABLE run_archive_jobs (
    attempt_id      bigint PRIMARY KEY REFERENCES execution_attempts (id) ON DELETE CASCADE,
    platform_id     uuid NOT NULL REFERENCES hpc_platforms (id) ON DELETE RESTRICT,
    status          text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'archived', 'failed')),
    tries           integer NOT NULL DEFAULT 0 CHECK (tries >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error      text CHECK (length(last_error) <= 500),
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    archived_at     timestamptz,
    lease_token     uuid,
    CHECK ((status = 'archived') = (archived_at IS NOT NULL)),
    CHECK (status = 'pending' OR lease_token IS NULL)
);

CREATE INDEX run_archive_jobs_due ON run_archive_jobs (platform_id, next_attempt_at)
    WHERE status = 'pending';

CREATE TABLE run_log_excerpts (
    attempt_id  bigint NOT NULL REFERENCES execution_attempts (id) ON DELETE CASCADE,
    stream      text NOT NULL CHECK (stream IN ('output', 'worker', 'build')),
    rank        integer CHECK (rank >= 0 AND (rank IS NULL OR stream = 'output')),
    size        bigint NOT NULL CHECK (size >= 0),
    head        text NOT NULL,
    tail        text NOT NULL,
    tail_offset bigint NOT NULL CHECK (tail_offset >= 0 AND tail_offset <= size),
    created_at  timestamptz NOT NULL DEFAULT now(),
    CHECK (octet_length(head) + octet_length(tail) <= 65536)
);

CREATE UNIQUE INDEX run_log_excerpts_stream
    ON run_log_excerpts (attempt_id, stream, COALESCE(rank, -1));

CREATE TABLE run_artifacts (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    attempt_id  bigint NOT NULL REFERENCES execution_attempts (id) ON DELETE CASCADE,
    class       text NOT NULL CHECK (class IN ('log', 'manifest', 'result', 'source')),
    stream      text CHECK (stream IN ('output', 'worker', 'build')),
    rank        integer CHECK (rank >= 0),
    byte_offset bigint CHECK (byte_offset >= 0),
    size        bigint NOT NULL CHECK (size >= 0),
    sha256      text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    object_key  text NOT NULL CHECK (length(object_key) BETWEEN 1 AND 1024),
    writer      text NOT NULL DEFAULT 'controller' CHECK (writer = 'controller'),
    verified_at timestamptz NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    CHECK ((class IN ('result', 'source')) = (stream IS NULL)),
    CHECK ((class = 'log') = (byte_offset IS NOT NULL)),
    CHECK (rank IS NULL OR stream = 'output')
);

CREATE UNIQUE INDEX run_artifacts_object
    ON run_artifacts (attempt_id, class, COALESCE(stream, ''), COALESCE(rank, -1),
                      COALESCE(byte_offset, -1));

CREATE TABLE run_log_streams (
    attempt_id   bigint NOT NULL REFERENCES execution_attempts (id) ON DELETE CASCADE,
    stream       text NOT NULL CHECK (stream IN ('output', 'worker', 'build')),
    rank         integer CHECK (rank >= 0 AND (rank IS NULL OR stream = 'output')),
    state        text NOT NULL
                 CHECK (state IN ('complete', 'complete_truncated', 'incomplete')),
    reason       text CHECK (reason IN ('file_missing', 'provenance_mismatch')),
    size         bigint CHECK (size >= 0),
    gap_start    bigint CHECK (gap_start >= 0),
    gap_end      bigint CHECK (gap_end >= gap_start),
    sha256       text CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    manifest_key text CHECK (length(manifest_key) BETWEEN 1 AND 1024),
    created_at   timestamptz NOT NULL DEFAULT now(),
    CHECK ((state = 'incomplete') = (reason IS NOT NULL)),
    CHECK ((state = 'incomplete') = (manifest_key IS NULL)),
    CHECK ((state = 'complete_truncated') = (gap_start IS NOT NULL)),
    CHECK ((gap_start IS NULL) = (gap_end IS NULL))
);

CREATE UNIQUE INDEX run_log_streams_stream
    ON run_log_streams (attempt_id, stream, COALESCE(rank, -1));
