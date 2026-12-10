-- 0031: Slurm accounting per execution attempt, collected in batches (#263).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- execution_attempt_accounting is both the collector's durable queue and the
-- stored record. The transaction that makes an attempt with a Slurm job ID final
-- (succeeded, failed or cancelled) inserts its row as 'pending', so a Controller
-- restart never loses one. Only an attempt the Controller may query with its own
-- credentials is queued: Mode A, no HPC binding, not user_owned. The collector
-- of the attempt's Platform asks Slurm (`sacct`) for due rows in batches and
-- moves each to:
--
--   recorded     Slurm reported a final record; the fields below hold what it
--                reported. A field Slurm left empty stays NULL, never zero.
--                slurm_state is the base state only ("CANCELLED", never
--                "CANCELLED by <uid>").
--   unavailable  no final record arrived by the deadline (slurmdbd lag, purged
--                accounting, or a job Slurm never recorded), as a query Slurm
--                answered showed; a failed query never gives a row up.
--
-- A pending row is retried with backoff: next_attempt_at is when it is next due
-- (the collector also leases claimed rows by moving it forward), tries counts the
-- queries that did not settle it, and last_error says why, without any record.
--
-- slurm_account and unix_user stay on execution_attempts (0014). raw_record
-- holds the job's `sacct` lines exactly as Slurm printed them, for operators
-- only: it names the account and the HPC user, so it never reaches a browser or
-- a GetExecution reply.
--
-- accounting_collectors holds one row per Platform: when its collector last
-- queried Slurm. A collector claims a batch only when that was at least its
-- interval ago, updated in the claiming transaction, so replicas of one Platform
-- together make at most one `sacct` call per interval.
--
-- Additive: no existing row changes. Attempts that ended before it are not
-- queued and show no accounting.

CREATE TABLE execution_attempt_accounting (
    attempt_id          bigint PRIMARY KEY REFERENCES execution_attempts (id) ON DELETE CASCADE,
    platform_id         uuid NOT NULL REFERENCES hpc_platforms (id) ON DELETE RESTRICT,
    slurm_job_id        bigint NOT NULL CHECK (slurm_job_id > 0),
    status              text NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'recorded', 'unavailable')),
    enqueued_at         timestamptz NOT NULL DEFAULT now(),
    next_attempt_at     timestamptz NOT NULL DEFAULT now(),
    tries               integer NOT NULL DEFAULT 0 CHECK (tries >= 0),
    last_error          text CHECK (length(last_error) <= 500),
    settled_at          timestamptz,
    -- What Slurm reported, once 'recorded'.
    slurm_state         text CHECK (length(slurm_state) BETWEEN 1 AND 100),
    exit_code           text CHECK (exit_code ~ '^[0-9]{1,3}:[0-9]{1,3}$'),
    submit_time         timestamptz,
    start_time          timestamptz,
    end_time            timestamptz,
    elapsed_seconds     bigint CHECK (elapsed_seconds >= 0),
    alloc_tres          text CHECK (length(alloc_tres) <= 2000),
    alloc_cpus          integer CHECK (alloc_cpus >= 0),
    alloc_memory_mb     bigint CHECK (alloc_memory_mb >= 0),
    alloc_gpus          integer CHECK (alloc_gpus >= 0),
    gpu_type            text CHECK (gpu_type ~ '^[A-Za-z0-9_.-]{1,64}$'),
    node_list           text CHECK (length(node_list) <= 2000),
    total_cpu_seconds   double precision CHECK (total_cpu_seconds >= 0),
    max_rss_bytes       bigint CHECK (max_rss_bytes >= 0),
    raw_record          text CHECK (length(raw_record) <= 16384),
    CHECK ((status = 'pending') = (settled_at IS NULL)),
    CHECK (status = 'recorded' OR (slurm_state IS NULL AND raw_record IS NULL))
);

CREATE INDEX execution_attempt_accounting_due
    ON execution_attempt_accounting (platform_id, next_attempt_at)
    WHERE status = 'pending';

CREATE TABLE accounting_collectors (
    platform_id         uuid PRIMARY KEY REFERENCES hpc_platforms (id) ON DELETE CASCADE,
    last_query_at       timestamptz NOT NULL
);
