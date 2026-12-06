-- 0025: Project usage limits and Platform limit ceilings (F02c).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A Project's Owners and Admins may bound their own Project's use of Nest-managed
-- compute, for all Platforms or for one Platform, and platform administrators
-- may set per-Platform ceilings: the most any Project's limit can be on that
-- Platform. Both are optional; a limit with no row means "no Nest limit here".
-- Admission (F02a, 0018) reads both inside the transaction that records each
-- attempt, share-locking the rows it reads, and enforces the smallest of the
-- Project's value, the Platform's ceiling and the deployment's NEST_LIMIT_*
-- setting, recording the effective values and their source in
-- execution_reservations.limits. Changing a limit never touches a reservation:
-- live attempts keep what they hold, and only new admissions see the new value.
--
-- A platform administrator may override a Project's limit through the privileged
-- API. The override locks the row: the Project's Owners and Admins can no longer
-- raise, lower or clear it until a platform administrator clears or replaces it.
-- The trigger below enforces that for every writer, not only the application.
--
-- Nothing here grants anything. Slurm's own account, QoS and partition limits
-- still apply to every job and stay the final authority.
--
-- Every write is audited in security_audit_events by the triggers below, whoever
-- makes it, with the old and new value and the row's version. Who made it comes
-- from the transaction's audit settings (0005); the session, when the writer
-- names one, from nest.audit_session_id; a platform administrator's change of a
-- Project's limit is marked by nest.audit_limit_override.

CREATE TABLE project_usage_limits (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id          uuid NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    -- NULL: the limit applies to the Project's use of every Platform together.
    platform_id         uuid REFERENCES hpc_platforms (id) ON DELETE CASCADE,
    limit_name          text NOT NULL CHECK (limit_name IN (
                            'cpu_per_request', 'gpu_per_request', 'nodes_per_request',
                            'cpu_per_project', 'gpu_per_project', 'active_per_project',
                            'walltime_seconds')),
    -- Counts are bounded like NEST_LIMIT_* (config.MAX_LIMIT); a walltime in
    -- seconds like NEST_LIMIT_WALLTIME. Always positive: clearing deletes the row.
    value               bigint NOT NULL CHECK (
                            value >= 1 AND value <= CASE WHEN limit_name = 'walltime_seconds'
                                                         THEN 100000000 ELSE 1000000 END),
    -- Audit only: who set the current value.
    updated_by_user_id  uuid REFERENCES users (id) ON DELETE SET NULL,
    updated_at          timestamptz NOT NULL DEFAULT now(),
    -- Optimistic concurrency: every update increments it (trigger below).
    version             integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    -- Set by a platform administrator's override: the Project's Owners and Admins
    -- may not raise, lower or clear it; only another override may (trigger below).
    locked              boolean NOT NULL DEFAULT false
);

-- One value per Project, Platform (or all Platforms) and limit.
CREATE UNIQUE INDEX project_usage_limits_key ON project_usage_limits
    (project_id, COALESCE(platform_id, '00000000-0000-0000-0000-000000000000'::uuid), limit_name);
CREATE INDEX project_usage_limits_platform ON project_usage_limits (platform_id);

CREATE TABLE platform_limit_ceilings (
    platform_id         uuid NOT NULL REFERENCES hpc_platforms (id) ON DELETE CASCADE,
    limit_name          text NOT NULL CHECK (limit_name IN (
                            'cpu_per_request', 'gpu_per_request', 'nodes_per_request',
                            'cpu_per_project', 'gpu_per_project', 'active_per_project',
                            'walltime_seconds')),
    value               bigint NOT NULL CHECK (
                            value >= 1 AND value <= CASE WHEN limit_name = 'walltime_seconds'
                                                         THEN 100000000 ELSE 1000000 END),
    updated_by_user_id  uuid REFERENCES users (id) ON DELETE SET NULL,
    updated_at          timestamptz NOT NULL DEFAULT now(),
    version             integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    PRIMARY KEY (platform_id, limit_name)
);

-- The key of a limit never changes, and every update moves its version on by
-- exactly one and stamps it, whoever writes it.
CREATE FUNCTION nest_usage_limit_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.version := OLD.version + 1;
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

-- A limit a platform administrator set as an override is theirs: changing,
-- clearing, locking or unlocking it needs a transaction marked as an override
-- (nest.audit_limit_override, set by the privileged API), whoever writes it.
-- Foreign-key actions (a Project or Platform deleted, an updater's User row
-- removed) are not limit changes and pass.
CREATE FUNCTION nest_usage_limit_lock() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    result project_usage_limits := CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
BEGIN
    IF pg_trigger_depth() > 1
       OR nest_audit_setting('nest.audit_limit_override') = 'true' THEN
        RETURN result;
    END IF;
    IF TG_OP <> 'INSERT' THEN
        IF OLD.locked THEN
            RAISE EXCEPTION 'this limit was set by a platform administrator and is locked'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        IF NEW.locked THEN
            RAISE EXCEPTION 'only a platform administrator''s override may lock a limit'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;
    RETURN result;
END;
$$;

CREATE TRIGGER project_usage_limits_lock BEFORE INSERT OR UPDATE OR DELETE ON project_usage_limits
    FOR EACH ROW EXECUTE FUNCTION nest_usage_limit_lock();
CREATE TRIGGER project_usage_limits_key_immutable BEFORE UPDATE ON project_usage_limits
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change('id', 'project_id', 'platform_id', 'limit_name');
CREATE TRIGGER project_usage_limits_version BEFORE UPDATE ON project_usage_limits
    FOR EACH ROW EXECUTE FUNCTION nest_usage_limit_update();
CREATE TRIGGER project_usage_limits_no_truncate BEFORE TRUNCATE ON project_usage_limits
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();

CREATE TRIGGER platform_limit_ceilings_key_immutable BEFORE UPDATE ON platform_limit_ceilings
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change('platform_id', 'limit_name');
CREATE TRIGGER platform_limit_ceilings_version BEFORE UPDATE ON platform_limit_ceilings
    FOR EACH ROW EXECUTE FUNCTION nest_usage_limit_update();
CREATE TRIGGER platform_limit_ceilings_no_truncate BEFORE TRUNCATE ON platform_limit_ceilings
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();

-- Security audit (0009). Values and versions only; never anything secret.
CREATE FUNCTION nest_security_audit_project_usage_limit() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    session uuid := nest_audit_setting('nest.audit_session_id')::uuid;
    override boolean := nest_audit_setting('nest.audit_limit_override') = 'true';
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM nest_security_audit(
            'project.limits.cleared', p_project => OLD.project_id,
            p_resource_type => 'project_limit', p_resource_id => OLD.limit_name,
            p_session => session,
            p_details => jsonb_build_object(
                'platform_id', OLD.platform_id, 'limit', OLD.limit_name,
                'old_value', OLD.value, 'version', OLD.version,
                'override', CASE WHEN override THEN true END));
    ELSIF TG_OP = 'INSERT' OR NEW.value IS DISTINCT FROM OLD.value
          OR NEW.locked IS DISTINCT FROM OLD.locked THEN
        PERFORM nest_security_audit(
            'project.limits.updated', p_actor => NEW.updated_by_user_id,
            p_project => NEW.project_id,
            p_resource_type => 'project_limit', p_resource_id => NEW.limit_name,
            p_session => session,
            p_details => jsonb_build_object(
                'platform_id', NEW.platform_id, 'limit', NEW.limit_name,
                'old_value', CASE WHEN TG_OP = 'UPDATE' THEN OLD.value END,
                'new_value', NEW.value, 'version', NEW.version,
                'override', CASE WHEN override THEN true END,
                'locked', CASE WHEN NEW.locked THEN true END));
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER project_usage_limits_security_audit
    AFTER INSERT OR UPDATE OR DELETE ON project_usage_limits
    FOR EACH ROW EXECUTE FUNCTION nest_security_audit_project_usage_limit();

CREATE FUNCTION nest_security_audit_platform_limit_ceiling() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    session uuid := nest_audit_setting('nest.audit_session_id')::uuid;
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM nest_security_audit(
            'platform.limit_ceiling.cleared',
            p_resource_type => 'platform', p_resource_id => OLD.platform_id::text,
            p_session => session,
            p_details => jsonb_build_object(
                'platform_id', OLD.platform_id, 'limit', OLD.limit_name,
                'old_value', OLD.value, 'version', OLD.version));
    ELSIF TG_OP = 'INSERT' OR NEW.value IS DISTINCT FROM OLD.value THEN
        PERFORM nest_security_audit(
            'platform.limit_ceiling.updated', p_actor => NEW.updated_by_user_id,
            p_resource_type => 'platform', p_resource_id => NEW.platform_id::text,
            p_session => session,
            p_details => jsonb_build_object(
                'platform_id', NEW.platform_id, 'limit', NEW.limit_name,
                'old_value', CASE WHEN TG_OP = 'UPDATE' THEN OLD.value END,
                'new_value', NEW.value, 'version', NEW.version));
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER platform_limit_ceilings_security_audit
    AFTER INSERT OR UPDATE OR DELETE ON platform_limit_ceilings
    FOR EACH ROW EXECUTE FUNCTION nest_security_audit_platform_limit_ceiling();
