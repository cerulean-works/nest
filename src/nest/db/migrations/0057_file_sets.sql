-- 0057: File sets of #527 (part 3a): tables, states and what the limit counts.
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A file set is a batch of files kept in the file store: the inputs of runs, or
-- the artifacts of one run. The store holds the files and the pages of the
-- manifest; PostgreSQL holds what a run and the sweep need, and never a path
-- of a user's files (the pages of the manifest hold the paths).
--
-- Nothing calls the functions that write these tables before part 3b is merged.
-- The tables of later parts are not made here: each comes with the part that
-- uses it (uploads, cluster copies, the inputs of an attempt).
-- The foreign keys all refuse the removal of a row they point to: a Project and
-- a User are never removed, only marked deleted, so the deletion of a Project
-- works as before. The file sets of a deleted Project count as expired, and the
-- sweep of a later PR removes them.
--
-- The states of a file set:
--
--   uploading  inputs: the sender has not sealed the set.
--   collecting artifacts: the login node sends the files.
--   ready      sealed. No page is added and no file changes.
--   pending    artifacts: the run has ended and nothing was sent yet.
--   failed     artifacts: a collection that did not fit the limit of the Project.
--              It can go back to collecting.
--   deleting   a deletion was asked. New runs are refused.
--   deleted    removed from the store. Final.
--
-- The moves are held by nest_file_sets_transition(). Every state but deleted can
-- go to deleting.
--
-- The rules hold for every writer, the store and direct SQL alike:
--
--   * a row is made only as the store makes one (nest_file_set_new), and a row
--     is never removed: a set is marked deleted (nest_file_set_rows_stay);
--   * the totals of a set are what its pages say. Only the trigger that accepts
--     a page grows them, and a change that differs from the pages is refused;
--   * the names are removed once, with a deletion or after it, and the label
--     stays empty from then on.

CREATE TABLE project_file_settings (
    project_id      uuid PRIMARY KEY REFERENCES projects (id) ON DELETE RESTRICT,
    -- Empty: the default of the deployment. Owners and Admins of the Project
    -- change it. The limit of bytes has no column: an operator changes it in
    -- the settings of the deployment alone.
    retention_days  integer CHECK (retention_days BETWEEN 1 AND 90),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE file_sets (
    id                    uuid PRIMARY KEY,
    project_id            uuid NOT NULL REFERENCES projects (id) ON DELETE RESTRICT,
    kind                  text NOT NULL CHECK (kind IN ('inputs', 'artifacts')),
    state                 text NOT NULL DEFAULT 'uploading'
                          CHECK (state IN ('uploading', 'collecting', 'ready', 'pending',
                                           'failed', 'deleting', 'deleted')),
    -- The User who made the set, for artifacts the User who submitted the run.
    -- Written from the principal the Controller checked, never from a caller.
    created_by_user_id    uuid NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    -- A label the User chose. It goes with the names when they are removed.
    label                 text NOT NULL DEFAULT ''
                          CHECK (label = '' OR length(label) BETWEEN 1 AND 200),
    -- Totals, grown by the trigger that accepts a page. They never go down and
    -- they change only while the set is uploading or collecting.
    files                 integer NOT NULL DEFAULT 0 CHECK (files BETWEEN 0 AND 100000),
    bytes                 bigint NOT NULL DEFAULT 0 CHECK (bytes >= 0),
    pages                 integer NOT NULL DEFAULT 0 CHECK (pages BETWEEN 0 AND 1000),
    -- The bytes of the pages of the manifest themselves. They count towards
    -- the limit of the Project too.
    manifest_bytes        integer NOT NULL DEFAULT 0 CHECK (manifest_bytes BETWEEN 0 AND 134217728),
    -- The hash of the manifest, set when the set is sealed. It stays after a
    -- deletion: the totals and the hash stay when the names are removed.
    manifest_sha256       text CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    kept                  boolean NOT NULL DEFAULT false,
    -- When the sweep may delete the set. Empty while it is kept, and until the
    -- set is sealed.
    expires_at            timestamptz,
    -- A code, only while the state is failed: limit (the collection did not fit
    -- the limit of the Project).
    failure               text CHECK (failure IS NULL OR failure = 'limit'),
    -- When the names were removed: the label here, and the pages of the manifest
    -- in the store (the sweep removes them). Only with or after a deletion.
    names_removed_at      timestamptz,
    -- The last page accepted. A set that is uploading is deleted 7 days after
    -- it, when it was never sealed. Later parts name other acts that count.
    last_activity_at       timestamptz NOT NULL DEFAULT now(),
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    sealed_at             timestamptz,
    CONSTRAINT file_sets_sealed
        CHECK ((sealed_at IS NULL) = (manifest_sha256 IS NULL)),
    CONSTRAINT file_sets_seal_stays
        CHECK (sealed_at IS NULL OR state IN ('ready', 'deleting', 'deleted')),
    CONSTRAINT file_sets_kinds
        CHECK (kind = 'artifacts' OR state NOT IN ('pending', 'collecting', 'failed')),
    CONSTRAINT file_sets_failed
        CHECK ((state = 'failed') = (failure IS NOT NULL)),
    CONSTRAINT file_sets_kept
        CHECK (NOT kept OR expires_at IS NULL),
    -- The label is a name, as the paths in the pages are: it goes when the
    -- names are removed. This check holds when no trigger runs.
    CONSTRAINT file_sets_names_gone
        CHECK (names_removed_at IS NULL OR label = '')
);

CREATE INDEX file_sets_project ON file_sets (project_id, created_at DESC);
CREATE INDEX file_sets_uploading ON file_sets (project_id) WHERE state = 'uploading';
CREATE INDEX file_sets_expiring ON file_sets (expires_at) WHERE expires_at IS NOT NULL;

-- What a change of a row of file_sets must hold, for every writer.
CREATE FUNCTION nest_file_sets_transition() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    -- The row of a deleted set with the three columns that may still change.
    final file_sets%ROWTYPE;
    -- What the pages of the set say it holds.
    page_files bigint;
    page_bytes bigint;
    page_pages bigint;
    page_manifest_bytes bigint;
    -- The hash of the pages of the set, as the store makes it when it seals.
    page_hash text;
BEGIN
    -- A deleted file set is final. Only its names can still be removed: its label
    -- becomes empty, the time of the removal is written, and `updated_at` moves
    -- with them. A statement that changes one of those together with any other
    -- column is refused as well.
    IF OLD.state = 'deleted' THEN
        IF (NEW.label <> '' AND NEW.label <> OLD.label)
            OR (NEW.names_removed_at IS DISTINCT FROM OLD.names_removed_at
                AND (OLD.names_removed_at IS NOT NULL OR NEW.names_removed_at IS NULL)) THEN
            RAISE EXCEPTION 'a deleted file set never changes; only its names can still be removed'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_final';
        END IF;
        final := OLD;
        final.label := NEW.label;
        final.names_removed_at := NEW.names_removed_at;
        final.updated_at := NEW.updated_at;
        IF NEW.* IS DISTINCT FROM final.* THEN
            RAISE EXCEPTION 'a deleted file set never changes; only its names can still be removed'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_final';
        END IF;
    END IF;
    IF NEW.id <> OLD.id OR NEW.project_id <> OLD.project_id OR NEW.kind <> OLD.kind
        OR NEW.created_by_user_id <> OLD.created_by_user_id
        OR NEW.created_at <> OLD.created_at THEN
        RAISE EXCEPTION 'a file set keeps its Project, its kind, its creator and its time of creation'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_fixed';
    END IF;
    IF NEW.files < OLD.files OR NEW.bytes < OLD.bytes OR NEW.pages < OLD.pages
        OR NEW.manifest_bytes < OLD.manifest_bytes THEN
        RAISE EXCEPTION 'the totals of a file set never go down'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_totals';
    END IF;
    IF (NEW.files, NEW.bytes, NEW.pages, NEW.manifest_bytes)
        IS DISTINCT FROM (OLD.files, OLD.bytes, OLD.pages, OLD.manifest_bytes)
        AND NEW.state NOT IN ('uploading', 'collecting') THEN
        RAISE EXCEPTION 'the contents of a file set change only while it uploads or collects'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_contents';
    END IF;
    -- The totals are grown by nest_file_set_page_counted() alone. A statement
    -- that writes other totals than the pages of the set give is refused, also
    -- on a set that is open: a page could otherwise be added after them. The
    -- pages are read only when a total changes, so other changes stay cheap.
    IF (NEW.files, NEW.bytes, NEW.pages, NEW.manifest_bytes)
        IS DISTINCT FROM (OLD.files, OLD.bytes, OLD.pages, OLD.manifest_bytes) THEN
        SELECT COALESCE(sum(files), 0), COALESCE(sum(bytes), 0),
               count(*), COALESCE(sum(size), 0)
          INTO page_files, page_bytes, page_pages, page_manifest_bytes
          FROM file_set_pages
         WHERE file_set_id = NEW.id;
        IF (NEW.files, NEW.bytes, NEW.pages, NEW.manifest_bytes)
            IS DISTINCT FROM (page_files, page_bytes, page_pages, page_manifest_bytes) THEN
            RAISE EXCEPTION 'the totals of a file set are those of its pages'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_pages_totals';
        END IF;
    END IF;
    IF NEW.state <> OLD.state AND NOT (
        NEW.state = 'deleting'
        OR (OLD.state = 'pending' AND NEW.state = 'collecting')
        OR (OLD.state IN ('uploading', 'collecting') AND NEW.state = 'ready')
        OR (OLD.state = 'collecting' AND NEW.state = 'failed')
        OR (OLD.state = 'failed' AND NEW.state = 'collecting')
        OR (OLD.state = 'deleting' AND NEW.state = 'deleted')
    ) THEN
        RAISE EXCEPTION 'a file set cannot go from % to %', OLD.state, NEW.state
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_move';
    END IF;
    IF OLD.sealed_at IS NOT NULL AND (
        NEW.sealed_at IS DISTINCT FROM OLD.sealed_at
        OR NEW.manifest_sha256 IS DISTINCT FROM OLD.manifest_sha256
    ) THEN
        RAISE EXCEPTION 'a file set is sealed once'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_sealed_once';
    END IF;
    IF NEW.state = 'ready' AND (
        NEW.sealed_at IS NULL OR NEW.manifest_sha256 IS NULL
        OR (OLD.state <> 'ready' AND OLD.sealed_at IS NOT NULL)
    ) THEN
        RAISE EXCEPTION 'a file set is sealed when it goes to ready, with the hash of its manifest'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_seal';
    END IF;
    -- A set is sealed with at least one page, and with the hash of its pages in
    -- order: the SHA-256 over the raw 32 bytes of each page hash, as
    -- nest.manifest.manifest_hash makes it. The store checks both first and
    -- answers its own errors; this holds for direct SQL.
    IF NEW.sealed_at IS NOT NULL AND OLD.sealed_at IS NULL THEN
        IF NEW.pages < 1 THEN
            RAISE EXCEPTION 'a file set with no page is not sealed'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_seal';
        END IF;
        SELECT encode(
                   sha256(string_agg(decode(page.sha256, 'hex'), ''::bytea ORDER BY page.number)),
                   'hex'
               )
          INTO page_hash
          FROM file_set_pages AS page
         WHERE page.file_set_id = NEW.id;
        IF NEW.manifest_sha256 IS DISTINCT FROM page_hash THEN
            RAISE EXCEPTION 'the hash of a sealed file set is the hash of its pages, in order'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_seal_hash';
        END IF;
    END IF;
    IF NEW.expires_at IS DISTINCT FROM OLD.expires_at AND NEW.state <> 'ready' THEN
        RAISE EXCEPTION 'the time a file set expires is set while it is ready'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_expires';
    END IF;
    -- IS DISTINCT FROM: with <> an empty value passed both rules.
    IF OLD.names_removed_at IS NOT NULL AND (
        NEW.names_removed_at IS DISTINCT FROM OLD.names_removed_at OR NEW.label <> ''
    ) THEN
        RAISE EXCEPTION 'the names of a file set are removed once, and its label stays empty'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_names_once';
    END IF;
    IF NEW.names_removed_at IS DISTINCT FROM OLD.names_removed_at AND (
        NEW.state NOT IN ('deleting', 'deleted') OR NEW.label <> ''
    ) THEN
        RAISE EXCEPTION 'the names are removed only with a deletion, and the label goes with them'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_names';
    END IF;
    IF NEW.last_activity_at < OLD.last_activity_at THEN
        RAISE EXCEPTION 'the last activity of a file set never goes back'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_activity';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER file_sets_transition BEFORE UPDATE ON file_sets
    FOR EACH ROW EXECUTE FUNCTION nest_file_sets_transition();
CREATE TRIGGER file_sets_no_truncate BEFORE TRUNCATE ON file_sets
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();

-- A row is made only as the store makes one: a new set is `uploading` for
-- inputs and `pending` for artifacts, with nothing held, sealed or failed.
-- Each column checked here is as FileSetStore.create writes it, so a row made
-- by direct SQL can be no other than a new set.
-- The transition rule holds on UPDATE only; this one closes the INSERT.
CREATE FUNCTION nest_file_set_new() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- The CASE is in parentheses: a THEN that is not inside parentheses
    -- ends the expression of the IF.
    IF NEW.state <> (CASE WHEN NEW.kind = 'inputs' THEN 'uploading' ELSE 'pending' END)
        OR NEW.files <> 0 OR NEW.bytes <> 0 OR NEW.pages <> 0 OR NEW.manifest_bytes <> 0
        OR NEW.sealed_at IS NOT NULL OR NEW.manifest_sha256 IS NOT NULL
        OR NEW.failure IS NOT NULL OR NEW.expires_at IS NOT NULL OR NEW.kept
        OR NEW.names_removed_at IS NOT NULL THEN
        RAISE EXCEPTION 'a file set is made as a new one: uploading or pending, with nothing held or sealed'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_sets_new';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER file_sets_new BEFORE INSERT ON file_sets
    FOR EACH ROW EXECUTE FUNCTION nest_file_set_new();

-- A row is never removed, for any writer: a set is marked `deleted`. Its row
-- and its pages say what was uploaded.
CREATE FUNCTION nest_file_set_rows_stay() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'a file set is never removed; it is marked deleted'
        USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = 'file_sets_rows_stay';
END;
$$;

CREATE TRIGGER file_sets_rows_stay BEFORE DELETE ON file_sets
    FOR EACH ROW EXECUTE FUNCTION nest_file_set_rows_stay();

-- One row for each page of the manifest the Controller accepted: its hash and
-- its totals. A row is added when the page is accepted and never changes or
-- goes, not when the names are removed: a hash holds no path.
CREATE TABLE file_set_pages (
    file_set_id  uuid NOT NULL REFERENCES file_sets (id) ON DELETE RESTRICT,
    number       integer NOT NULL CHECK (number BETWEEN 0 AND 999),
    sha256       text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    -- How many files the page lists and how many bytes they hold together.
    files        integer NOT NULL CHECK (files BETWEEN 0 AND 1000),
    bytes        bigint NOT NULL CHECK (bytes >= 0),
    -- The size of the page itself as it is kept in the store.
    size         integer NOT NULL CHECK (size BETWEEN 1 AND 1048576),
    accepted_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (file_set_id, number)
);

-- A page is accepted only as the next one of a set that is uploading or
-- collecting. The row of the set is locked, so two pages sent at the same time
-- cannot both take one number.
CREATE FUNCTION nest_file_set_page_accept() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    set_state text;
    set_pages integer;
BEGIN
    SELECT state, pages INTO set_state, set_pages FROM file_sets
        WHERE id = NEW.file_set_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no file set for a page'
            USING ERRCODE = 'foreign_key_violation', CONSTRAINT = 'file_set_pages_set';
    END IF;
    IF set_state NOT IN ('uploading', 'collecting') THEN
        RAISE EXCEPTION 'a page is added only while the file set uploads or collects'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_set_pages_state';
    END IF;
    IF NEW.number <> set_pages THEN
        RAISE EXCEPTION 'page % of the file set comes where page % is due', NEW.number, set_pages
            USING ERRCODE = 'check_violation', CONSTRAINT = 'file_set_pages_order';
    END IF;
    RETURN NEW;
END;
$$;

-- The page grows the totals of its set and marks its activity.
CREATE FUNCTION nest_file_set_page_counted() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE file_sets
       SET pages = pages + 1,
           files = files + NEW.files,
           bytes = bytes + NEW.bytes,
           manifest_bytes = manifest_bytes + NEW.size,
           last_activity_at = now(),
           updated_at = now()
     WHERE id = NEW.file_set_id;
    RETURN NEW;
END;
$$;

CREATE TRIGGER file_set_pages_accept BEFORE INSERT ON file_set_pages
    FOR EACH ROW EXECUTE FUNCTION nest_file_set_page_accept();
CREATE TRIGGER file_set_pages_counted AFTER INSERT ON file_set_pages
    FOR EACH ROW EXECUTE FUNCTION nest_file_set_page_counted();
CREATE TRIGGER file_set_pages_immutable BEFORE UPDATE OR DELETE ON file_set_pages
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_change();
CREATE TRIGGER file_set_pages_no_truncate BEFORE TRUNCATE ON file_set_pages
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();
