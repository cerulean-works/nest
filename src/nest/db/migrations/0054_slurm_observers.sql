-- 0054: the batched observation of live attempts' Slurm states (#462).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- slurm_observers holds one row per Platform: when a Controller last asked Slurm
-- for the state of the Platform's live attempts (NEST_OBSERVE_INTERVAL, off by
-- default), and which pass is running. A Controller claims that pass only when
-- that was at least its interval ago and no pass is running, in one transaction
-- that moves the time and writes a token of its own, so every replica of one
-- Platform together make at most one squeue and one sacct call per interval. The
-- pass renews pass_heartbeat_at before each Slurm command; a pass whose heartbeat
-- stopped (its Controller stopped) is taken over after that time. It is the lease
-- the accounting collector takes in accounting_collectors, for the other Slurm
-- query of the Platform; the two are not shared, so neither pass can delay the
-- other.
--
-- Additive: no existing row changes. Nothing is written while the setting is off.

CREATE TABLE slurm_observers (
    platform_id         uuid PRIMARY KEY REFERENCES hpc_platforms (id) ON DELETE CASCADE,
    last_query_at       timestamptz NOT NULL,
    -- NULL when no pass is running; otherwise a token only the pass's Controller
    -- holds, so it alone renews and releases its pass.
    pass_token          uuid,
    pass_heartbeat_at  timestamptz
);
