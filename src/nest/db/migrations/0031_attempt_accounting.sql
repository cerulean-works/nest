-- 0031: Slurm accounting (sacct) per attempt, collected in batches (#263).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- When an attempt with a Slurm job ID becomes final (succeeded, failed or
-- cancelled), the transaction that records it also queues the job here
-- (attempt_accounting_queue), so a Controller restart loses nothing. Each
-- Controller's collector reads its Platform's due jobs in batches, with at most
-- one sacct call per interval, and stores what Slurm recorded in
-- attempt_accounting. A job Slurm accounting does not report as final yet
-- (slurmdbd lag, or a cancellation Slurm has not applied) stays queued and is
-- retried with backoff until a deadline; then it is stored as 'unavailable'.
-- Nothing is ever filled in: a field Slurm left empty stays NULL.
--
-- Additive: attempts that finished before the upgrade are not queued, and show
-- no accounting.

CREATE TABLE attempt_accounting_queue (
    attempt_id    bigint PRIMARY KEY REFERENCES execution_attempts (id),
    platform_id   uuid NOT NULL REFERENCES hpc_platforms (id) ON DELETE RESTRICT,
    slurm_job_id  bigint NOT NULL CHECK (slurm_job_id > 0),
    enqueued_at   timestamptz NOT NULL DEFAULT now(),
    -- Queries that answered without a final record for the job.
    tries         integer NOT NULL DEFAULT 0 CHECK (tries >= 0),
    -- When a collector may read it next. Claiming moves it forward (a lease), so
    -- a collector that stops mid-query leaves it to be read again later.
    next_try_at   timestamptz NOT NULL DEFAULT now(),
    -- Why the last read stored nothing: an error kind or a Slurm state, never a
    -- command's output.
    last_error    text CHECK (length(last_error) BETWEEN 1 AND 100)
);

CREATE INDEX attempt_accounting_queue_due
    ON attempt_accounting_queue (platform_id, next_try_at, attempt_id);

CREATE TABLE attempt_accounting (
    attempt_id          bigint PRIMARY KEY REFERENCES execution_attempts (id),
    slurm_job_id        bigint NOT NULL CHECK (slurm_job_id > 0),
    -- available: Slurm accounting reported a final record. unavailable: it did
    -- not before the deadline, or the Controller may not query the attempt.
    status              text NOT NULL CHECK (status IN ('available', 'unavailable')),
    reason              text CHECK (reason IN ('deadline', 'user_session_required',
                                               'other_platform', 'attempt_missing')),
    state               text CHECK (length(state) BETWEEN 1 AND 100),
    exit_status         integer CHECK (exit_status BETWEEN 0 AND 255),
    exit_signal         integer CHECK (exit_signal BETWEEN 0 AND 255),
    submit_time         timestamptz,
    start_time          timestamptz,
    end_time            timestamptz,
    queue_wait_seconds  bigint CHECK (queue_wait_seconds >= 0),
    elapsed_seconds     bigint CHECK (elapsed_seconds >= 0),
    alloc_tres          text CHECK (length(alloc_tres) BETWEEN 1 AND 2000),
    alloc_cpus          integer CHECK (alloc_cpus >= 0),
    alloc_gpus          integer CHECK (alloc_gpus >= 0),
    gpu_type            text CHECK (length(gpu_type) BETWEEN 1 AND 100),
    alloc_memory_bytes  bigint CHECK (alloc_memory_bytes >= 0),
    alloc_nodes         integer CHECK (alloc_nodes >= 0),
    node_list           text CHECK (length(node_list) BETWEEN 1 AND 4000),
    total_cpu_seconds   double precision CHECK (total_cpu_seconds >= 0),
    max_rss_bytes       bigint CHECK (max_rss_bytes >= 0),
    -- Operator-only: never sent to a browser or an RPC client.
    slurm_account       text CHECK (length(slurm_account) BETWEEN 1 AND 100),
    slurm_user          text CHECK (length(slurm_user) BETWEEN 1 AND 100),
    raw                 text CHECK (length(raw) BETWEEN 1 AND 16000),
    recorded_at         timestamptz NOT NULL DEFAULT now(),
    CHECK ((status = 'available') = (reason IS NULL)),
    CHECK (status = 'available' OR (
        state IS NULL AND exit_status IS NULL AND exit_signal IS NULL
        AND submit_time IS NULL AND start_time IS NULL AND end_time IS NULL
        AND queue_wait_seconds IS NULL AND elapsed_seconds IS NULL
        AND alloc_tres IS NULL AND alloc_cpus IS NULL AND alloc_gpus IS NULL
        AND gpu_type IS NULL AND alloc_memory_bytes IS NULL AND alloc_nodes IS NULL
        AND node_list IS NULL AND total_cpu_seconds IS NULL AND max_rss_bytes IS NULL
        AND slurm_account IS NULL AND slurm_user IS NULL)),
    CHECK (status = 'unavailable' OR state IS NOT NULL),
    CHECK ((exit_status IS NULL) = (exit_signal IS NULL))
);

-- A stored record is evidence: it is never changed or removed.
CREATE TRIGGER attempt_accounting_append_only
    BEFORE UPDATE OR DELETE ON attempt_accounting
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_change();
CREATE TRIGGER attempt_accounting_no_truncate BEFORE TRUNCATE ON attempt_accounting
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();
