-- 0053: Packages for Platforms whose compute nodes have no network (#435).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- On a Platform with a wheel store, the Controller chooses the wheels of a call's
-- uv.lock, the login node downloads them into the store, and the build job installs
-- from there. These tables stay empty on every other Platform.
--
-- wheel_lists: the wheels of one lock on one Platform. list_sha256 is the hash of the
-- list file that the build reads (hashes and file names); wheels has the hashes only,
-- each once. A row is written before the first byte is downloaded and never changes.
-- Cleanup of the store finds the files of unfinished runs through it.
--
-- attempt_package_downloads: one row per attempt that waits for packages. Runs that
-- need the same environment share one download, and each has its own row.
--
--   environment_id  the environment's 64-hex directory name
--   phase           'waiting' (for a download slot, or its turn), 'downloading',
--                   'checking' (hashing a finished file), then 'ready' or 'failed',
--                   which are final. The first three may follow each other in any
--                   order: a damaged file is downloaded again.
--   list_sha256     its wheel list, once the wheels are chosen. No row can be
--                   downloading, checking or ready without it.
--   files, bytes    how many files the list has and their total size; bytes is NULL
--                   when the lock doesn't give every size
--   files_done, bytes_done  how much of that is in the store, or on its way
--   reason          a fixed code, only for 'failed'; never text from a command
--
-- An attempt that is cancelled or interrupted keeps its row's last phase: the
-- attempt's own status says how it ended.
--
-- wheel_checks: wheels that must be checked before they are used again, because a
-- build found one of its wheels missing or damaged. Every marking takes a new number
-- from the sequence, never used before. A check notes the number first and removes the
-- row only if it still has it, so a mark made during the check stays.
--
-- environment_selections: whether a ready environment could be built again, worked
-- out in the background. policy is a hash of what the answer depends on besides the
-- lock (Python, glibc, uv, allowed hosts). The row starts as 'unknown'; the result is
-- filled in once and then never changes. tried_at is the last start of the check: one
-- that gave no answer is due again after a day. Names no User, Project or run.
--
-- attempt_environment_selections: which result belongs to which attempt. Package names
-- are shown only through the attempt's execution, to those who may read it.
--
-- Additive: no existing table, row or column changes. Running an older Controller
-- means restoring the pre-upgrade backup, as for every migration.

CREATE TABLE wheel_lists (
    platform_id  uuid NOT NULL REFERENCES hpc_platforms (id) ON DELETE RESTRICT,
    list_sha256  text NOT NULL CHECK (list_sha256 ~ '^[0-9a-f]{64}$'),
    wheels       text[] NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (platform_id, list_sha256),
    CONSTRAINT wheel_lists_wheels
        CHECK (cardinality(wheels) <= 20000
               AND array_position(wheels, NULL) IS NULL
               AND (cardinality(wheels) = 0
                    OR array_to_string(wheels, ',') ~ '^[0-9a-f]{64}(,[0-9a-f]{64})*$'))
);

CREATE TRIGGER wheel_lists_immutable BEFORE UPDATE ON wheel_lists
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_change();

CREATE TABLE attempt_package_downloads (
    attempt_id      bigint PRIMARY KEY REFERENCES execution_attempts (id) ON DELETE CASCADE,
    platform_id     uuid NOT NULL REFERENCES hpc_platforms (id) ON DELETE RESTRICT,
    environment_id  text NOT NULL CHECK (environment_id ~ '^[0-9a-f]{64}$'),
    phase           text NOT NULL DEFAULT 'waiting'
                    CHECK (phase IN ('waiting', 'downloading', 'checking', 'ready', 'failed')),
    list_sha256     text,
    files           integer CHECK (files >= 0),
    files_done      integer NOT NULL DEFAULT 0 CHECK (files_done >= 0),
    bytes           bigint CHECK (bytes >= 0),
    bytes_done      bigint NOT NULL DEFAULT 0 CHECK (bytes_done >= 0),
    reason          text CHECK (reason ~ '^[a-z][a-z_]{0,63}$'),
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    CONSTRAINT attempt_package_downloads_list
        FOREIGN KEY (platform_id, list_sha256)
        REFERENCES wheel_lists (platform_id, list_sha256) ON DELETE RESTRICT,
    CONSTRAINT attempt_package_downloads_listed
        CHECK (phase IN ('waiting', 'failed') OR list_sha256 IS NOT NULL),
    CONSTRAINT attempt_package_downloads_files
        CHECK ((files IS NULL) = (list_sha256 IS NULL) AND files_done <= COALESCE(files, 0)),
    CONSTRAINT attempt_package_downloads_bytes
        CHECK (bytes IS NULL OR (list_sha256 IS NOT NULL AND bytes_done <= bytes)),
    CONSTRAINT attempt_package_downloads_finished
        CHECK ((phase IN ('ready', 'failed')) = (finished_at IS NOT NULL)),
    CONSTRAINT attempt_package_downloads_reason
        CHECK ((phase = 'failed') = (reason IS NOT NULL))
);

CREATE FUNCTION nest_attempt_package_download_transition() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.phase IN ('ready', 'failed') AND NEW IS DISTINCT FROM OLD THEN
        RAISE EXCEPTION 'a finished package download never changes'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'attempt_package_downloads_final';
    END IF;
    IF OLD.list_sha256 IS NOT NULL AND (
        NEW.list_sha256 IS DISTINCT FROM OLD.list_sha256
        OR NEW.files IS DISTINCT FROM OLD.files
        OR NEW.bytes IS DISTINCT FROM OLD.bytes
    ) THEN
        RAISE EXCEPTION 'a package download''s wheel list is set once'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'attempt_package_downloads_list_immutable';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER attempt_package_downloads_transition BEFORE UPDATE ON attempt_package_downloads
    FOR EACH ROW EXECUTE FUNCTION nest_attempt_package_download_transition();
CREATE TRIGGER attempt_package_downloads_immutable BEFORE UPDATE ON attempt_package_downloads
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change(
        'attempt_id', 'platform_id', 'environment_id', 'created_at');

CREATE TABLE wheel_checks (
    platform_id  uuid NOT NULL REFERENCES hpc_platforms (id) ON DELETE RESTRICT,
    sha256       text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    mark         bigint GENERATED ALWAYS AS IDENTITY,
    marked_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (platform_id, sha256)
);

CREATE TABLE environment_selections (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    platform_id     uuid NOT NULL REFERENCES hpc_platforms (id) ON DELETE RESTRICT,
    environment_id  text NOT NULL CHECK (environment_id ~ '^[0-9a-f]{64}$'),
    architecture    text NOT NULL CHECK (architecture ~ '^[a-z0-9_]{1,32}$'),
    policy          text NOT NULL CHECK (policy ~ '^[0-9a-f]{64}$'),
    result          text NOT NULL DEFAULT 'unknown'
                    CHECK (result IN ('unknown', 'supported', 'refused')),
    -- For 'refused': every package, as [{"name", "version", "reason", "host"}].
    refusals        jsonb CHECK (jsonb_typeof(refusals) = 'array' AND refusals <> '[]'),
    created_at      timestamptz NOT NULL DEFAULT now(),
    tried_at        timestamptz,
    decided_at      timestamptz,
    UNIQUE (platform_id, environment_id, architecture, policy),
    CONSTRAINT environment_selections_refusals
        CHECK ((result = 'refused') = (refusals IS NOT NULL)),
    CONSTRAINT environment_selections_decided
        CHECK ((result = 'unknown') = (decided_at IS NULL))
);

CREATE FUNCTION nest_environment_selection_final() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.result <> 'unknown' AND NEW IS DISTINCT FROM OLD THEN
        RAISE EXCEPTION 'an environment''s selection result never changes'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'environment_selections_final';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER environment_selections_final BEFORE UPDATE ON environment_selections
    FOR EACH ROW EXECUTE FUNCTION nest_environment_selection_final();
CREATE TRIGGER environment_selections_immutable BEFORE UPDATE ON environment_selections
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change(
        'id', 'platform_id', 'environment_id', 'architecture', 'policy', 'created_at');

CREATE TABLE attempt_environment_selections (
    attempt_id    bigint PRIMARY KEY REFERENCES execution_attempts (id) ON DELETE CASCADE,
    selection_id  bigint NOT NULL REFERENCES environment_selections (id) ON DELETE RESTRICT
);

CREATE TRIGGER attempt_environment_selections_immutable
    BEFORE UPDATE ON attempt_environment_selections
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_change();
