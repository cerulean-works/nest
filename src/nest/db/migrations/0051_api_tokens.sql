-- 0051: Personal API tokens and the Usage API (#457).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- api_tokens holds each User's personal API tokens, managed in the Console
-- (Account -> API tokens). A token acts for its owner (user_id) and never does
-- more than they can: each call intersects the token's scopes and Project
-- allowlist with the owner's roles read at that call, so a removed role, a
-- revoked platform_admin or a disabled User takes effect on the next call.
--
-- The secret is never stored: only secret_hash, HMAC-SHA256 of the secret keyed
-- by the row's salt. The token presented is `nest_pat_<id>_<secret>`, so the row is
-- found by its id and the secret compared in constant time.
--
--   scopes        usage.read; users.read_identity (emails and display names,
--                 off unless chosen); admin.usage.read (every Project, for a
--                 platform_admin, at most 90 days, needs usage.read).
--   all_projects  "all my Projects", chosen explicitly. Otherwise project_ids
--                 is the allowlist; empty (the default) reads no Project.
--   expires_at    mandatory, at most a year after creation.
--   revoked_*     by the owner (owner), a platform_admin (admin), a rotation
--                 (rotated), or with the owner's sessions: disabled
--                 (user_disabled), deleted (user_deleted) or all sessions
--                 revoked by an operator (sessions_revoked). Final.
--   rotated_from  the token a rotation replaced.
--
-- execution_attempt_accounting.observed_gpu_types maps each typed GRES Slurm
-- allocated to the logical GPU type the inventory maps it to, for allocations of
-- several types (#458 follow-up): {"nvidia_h100": "h100", ...}. A GRES name the
-- inventory does not map is left out and counts under Slurm's own name. Set only
-- with a recorded row; NULL on rows from before this migration.
--
-- The partial indexes serve the GPU-hour reads' time-range predicates (#458
-- follow-up): recorded allocations by end time, and the few attempts those reads
-- cannot count yet.
--
-- Additive: no existing row changes. Running an older Controller means restoring
-- the pre-upgrade backup, as for every migration.

CREATE TABLE api_tokens (
    id                  uuid PRIMARY KEY,
    user_id             uuid NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    name                text NOT NULL
        CHECK (length(name) BETWEEN 1 AND 100 AND name = btrim(name) AND name !~ '[[:cntrl:]]'),
    scopes              text[] NOT NULL
        CHECK (cardinality(scopes) BETWEEN 1 AND 3
               AND scopes <@ ARRAY['usage.read', 'users.read_identity', 'admin.usage.read']
               AND 'usage.read' = ANY (scopes)),
    all_projects        boolean NOT NULL DEFAULT false,
    project_ids         uuid[] NOT NULL DEFAULT '{}' CHECK (cardinality(project_ids) <= 200),
    salt                bytea NOT NULL CHECK (length(salt) = 16),
    secret_hash         bytea NOT NULL CHECK (length(secret_hash) = 32),
    created_at          timestamptz NOT NULL DEFAULT now(),
    expires_at          timestamptz NOT NULL,
    rotated_from        uuid REFERENCES api_tokens (id) ON DELETE RESTRICT,
    last_used_at        timestamptz,
    revoked_at          timestamptz,
    revoked_reason      text CHECK (revoked_reason IN (
        'owner', 'admin', 'rotated', 'user_disabled', 'user_deleted', 'sessions_revoked')),
    revoked_by_user_id  uuid REFERENCES users (id) ON DELETE RESTRICT,
    CHECK (expires_at > created_at AND expires_at <= created_at + interval '366 days'),
    CHECK (NOT 'admin.usage.read' = ANY (scopes)
           OR expires_at <= created_at + interval '90 days'),
    CHECK (NOT (all_projects AND cardinality(project_ids) > 0)),
    CHECK ((revoked_at IS NULL) = (revoked_reason IS NULL))
);

CREATE INDEX api_tokens_user ON api_tokens (user_id, created_at DESC);

ALTER TABLE execution_attempt_accounting
    ADD COLUMN observed_gpu_types jsonb
        CHECK (observed_gpu_types IS NULL OR jsonb_typeof(observed_gpu_types) = 'object'),
    ADD CONSTRAINT execution_attempt_accounting_observed_types_recorded
        CHECK (status = 'recorded' OR observed_gpu_types IS NULL);

CREATE INDEX execution_attempt_accounting_recorded_span
    ON execution_attempt_accounting (end_time, start_time)
    WHERE status = 'recorded';

CREATE INDEX execution_attempt_accounting_unsettled
    ON execution_attempt_accounting (attempt_id)
    WHERE status IN ('pending', 'unavailable');

-- The same predicate as db.gpu_usage's _INCOMPLETE, so the planner can use it.
CREATE INDEX execution_attempt_accounting_incomplete
    ON execution_attempt_accounting (attempt_id)
    WHERE status = 'recorded'
      AND (alloc_tres IS NULL OR start_time IS NULL OR end_time IS NULL
           OR end_time < start_time
           OR (alloc_gpus IS NULL AND alloc_tres LIKE '%gres/gpu%'));
