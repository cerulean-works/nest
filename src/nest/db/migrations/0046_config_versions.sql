-- 0046: Versioned runtime settings and the replica drift heartbeat (#428 item 1).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- config_versions is the one store for database-backed settings, shared by the
-- deployment scope (#428) and the Platform scope (#436 Phase 3). Each row is one
-- immutable version of one document: the deployment's `console` or `limits` section,
-- or one Platform's document. A change writes version n+1; nothing updates or
-- deletes a version. The document is non-secret and validated against its schema in
-- code (`nest.runtime_settings`) on every write and every load.
--
-- Storing a document makes the database the source of truth for that section, so
-- every Controller serving it must understand database settings. The forward guard
-- enforces that here, whoever writes the row: an insert records
-- `config_db_settings` and `config_schema_<section>_v<N>` in controller_requirements
-- in the same transaction, and those entries cannot be removed while a version they
-- protect exists. A Controller that does not support them refuses to start.
--
-- controller_replicas and config_drift_reports are the replica heartbeat: each
-- Controller renews a lease and reports, per section, the version it compared its
-- environment and file against, a digest of those bootstrap values and the names
-- (never the values) of the fields that differ.
--
-- Additive: no existing row changes. This release writes no config_versions row.

CREATE TABLE config_versions (
    scope          text NOT NULL CHECK (scope IN ('deployment', 'platform')),
    section        text NOT NULL,
    platform_id    uuid REFERENCES hpc_platforms (id),
    version        integer NOT NULL CHECK (version >= 1),
    schema_version integer NOT NULL CHECK (schema_version >= 1),
    document       jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object'),
    actor          text NOT NULL CHECK (length(actor) BETWEEN 1 AND 200),
    reason         text CHECK (reason IS NULL OR length(reason) BETWEEN 1 AND 2000),
    created_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT config_versions_scope_section CHECK (
        (scope = 'deployment' AND section IN ('console', 'limits') AND platform_id IS NULL)
        OR (scope = 'platform' AND section = 'platform' AND platform_id IS NOT NULL)
    )
);

CREATE UNIQUE INDEX config_versions_deployment_version
    ON config_versions (section, version) WHERE scope = 'deployment';
CREATE UNIQUE INDEX config_versions_platform_version
    ON config_versions (platform_id, version) WHERE scope = 'platform';

CREATE FUNCTION config_versions_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'a stored settings version is immutable; write version n+1 instead'
        USING ERRCODE = 'integrity_constraint_violation',
              CONSTRAINT = 'config_versions_immutable';
END;
$$;

CREATE TRIGGER config_versions_no_update BEFORE UPDATE OR DELETE ON config_versions
    FOR EACH ROW EXECUTE FUNCTION config_versions_immutable();
CREATE TRIGGER config_versions_no_truncate BEFORE TRUNCATE ON config_versions
    FOR EACH STATEMENT EXECUTE FUNCTION config_versions_immutable();

-- Versions are numbered 1, 2, ... per document, so a stale writer that read version n
-- and writes n+1 after another writer conflicts on the unique index.
CREATE FUNCTION config_versions_next() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    latest integer;
BEGIN
    SELECT max(version) INTO latest FROM config_versions
     WHERE scope = NEW.scope AND section = NEW.section
       AND platform_id IS NOT DISTINCT FROM NEW.platform_id;
    IF NEW.version <> coalesce(latest, 0) + 1 THEN
        RAISE EXCEPTION 'settings version % does not follow the current version %',
            NEW.version, coalesce(latest, 0)
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'config_versions_sequence';
    END IF;
    INSERT INTO controller_requirements (requirement)
    VALUES ('config_db_settings'),
           ('config_schema_' || NEW.section || '_v' || NEW.schema_version)
    ON CONFLICT (requirement) DO NOTHING;
    PERFORM pg_notify('nest_config_changed', json_build_object(
        'scope', NEW.scope, 'section', NEW.section,
        'platform_id', NEW.platform_id, 'version', NEW.version)::text);
    RETURN NEW;
END;
$$;

CREATE TRIGGER config_versions_insert BEFORE INSERT ON config_versions
    FOR EACH ROW EXECUTE FUNCTION config_versions_next();

-- The guard entries stay while any version they protect exists.
CREATE FUNCTION controller_requirements_config_kept() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.requirement = 'config_db_settings'
       AND EXISTS (SELECT 1 FROM config_versions) THEN
        RAISE EXCEPTION 'config_db_settings stays while a settings version is stored'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'controller_requirements_config_kept';
    END IF;
    IF OLD.requirement LIKE 'config\_schema\_%' AND EXISTS (
        SELECT 1 FROM config_versions
         WHERE 'config_schema_' || section || '_v' || schema_version = OLD.requirement
    ) THEN
        RAISE EXCEPTION '% stays while a settings version of that schema is stored',
            OLD.requirement
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'controller_requirements_config_kept';
    END IF;
    RETURN OLD;
END;
$$;

CREATE TRIGGER controller_requirements_config_kept BEFORE DELETE ON controller_requirements
    FOR EACH ROW EXECUTE FUNCTION controller_requirements_config_kept();

CREATE FUNCTION controller_requirements_config_truncate() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM config_versions) THEN
        RAISE EXCEPTION 'config_db_settings stays while a settings version is stored'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'controller_requirements_config_kept';
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER controller_requirements_config_no_truncate
    BEFORE TRUNCATE ON controller_requirements
    FOR EACH STATEMENT EXECUTE FUNCTION controller_requirements_config_truncate();

CREATE TABLE controller_replicas (
    replica_id       uuid PRIMARY KEY,
    started_at       timestamptz NOT NULL,
    heartbeat_at     timestamptz NOT NULL,
    lease_expires_at timestamptz NOT NULL,
    nest_version     text CHECK (nest_version IS NULL OR length(nest_version) BETWEEN 1 AND 64),
    CHECK (lease_expires_at > heartbeat_at)
);

CREATE TABLE config_drift_reports (
    replica_id       uuid NOT NULL REFERENCES controller_replicas (replica_id) ON DELETE CASCADE,
    scope            text NOT NULL CHECK (scope IN ('deployment', 'platform')),
    section          text NOT NULL CHECK (section ~ '^[a-z][a-z0-9_]{0,31}$'),
    platform_id      uuid REFERENCES hpc_platforms (id),
    -- The stored version compared against; NULL while the section is not stored.
    document_version integer CHECK (document_version IS NULL OR document_version >= 1),
    schema_version   integer CHECK (schema_version IS NULL OR schema_version >= 1),
    -- SHA-256 of this replica's own environment and file values for the section's
    -- runtime fields, canonicalised.
    bootstrap_digest text NOT NULL CHECK (bootstrap_digest ~ '^[0-9a-f]{64}$'),
    -- Field names only, never values.
    drifted_fields   text[] NOT NULL DEFAULT '{}',
    reported_at      timestamptz NOT NULL,
    CHECK ((document_version IS NULL) = (schema_version IS NULL)),
    CHECK ((scope = 'platform') = (platform_id IS NOT NULL))
);

CREATE UNIQUE INDEX config_drift_reports_key ON config_drift_reports
    (replica_id, scope, section, coalesce(platform_id, '00000000-0000-0000-0000-000000000000'));
