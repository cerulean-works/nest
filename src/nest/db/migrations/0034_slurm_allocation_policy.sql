-- 0034: Slurm allocation grants, Project Slurm defaults and observed Slurm
-- metadata per attempt (E04, #166).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A call's structured Slurm options (`slurm=`) resolve field by field from the
-- request, the Project's default on the Platform, and the Platform's versioned
-- Slurm profile (operator configuration, `<prefix>SLURM_PROFILES`). Three things
-- live here:
--
-- project_platform_account_slurm_grants: what calls charging a Project's linked
--   Slurm account may use on a Platform, whatever layer sets it: a QoS
--   (option 'qos', value the QoS name), exclusive nodes ('exclusive', 'true'), or
--   a restricted profile ('profile', the profile ID). Hung off the account link
--   (0013), like 0028's partitions and 0033's GPU types: unlinking the account or
--   revoking the Platform grant removes them. Only added or removed, never
--   changed; added only by an operator, removed by an operator or an active
--   platform_admin; audited (slurm_account.slurm_grant.*). The profile must also
--   permit the option; a grant alone permits nothing, and Slurm's association and
--   QoS limits still decide.
--
-- project_platform_slurm_defaults: a Project's default Slurm options on a Platform,
--   between the request and the profile. Operator managed and audited
--   (project.slurm_defaults.*). The stored options are validated again on every
--   call against the profile in force and the account's grants, so a default the
--   profile no longer permits is refused, never applied silently. A default cannot
--   set an account (that is the account registry's Project default) or a profile.
--
-- execution_attempt_slurm_observations: what Slurm itself reported about an
--   attempt's allocation (partition, QoS, account, nodes), as last read through the
--   Controller's own channel: squeue while the job is queued or running, sacct once
--   accounting has its final record (which is never replaced by squeue). The
--   account is stored for comparison and operators; GetExecution answers only
--   whether it matches the attempt's recorded account.
--
-- Additive: no existing row changes, no grant or default exists after the upgrade,
-- and no call can use an allocation option until the operator's profile permits it.

CREATE TABLE project_platform_account_slurm_grants (
    project_id        uuid NOT NULL,
    platform_id       uuid NOT NULL,
    slurm_account_id  bigint NOT NULL,
    option            text NOT NULL CHECK (option IN ('qos', 'exclusive', 'profile')),
    value             text NOT NULL CHECK (value ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'),
    created_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, platform_id, slurm_account_id, option, value),
    CHECK (option <> 'exclusive' OR value = 'true'),
    CONSTRAINT project_platform_account_slurm_grants_link
        FOREIGN KEY (project_id, platform_id, slurm_account_id)
        REFERENCES project_platform_accounts (project_id, platform_id, slurm_account_id)
        ON DELETE CASCADE
);

CREATE TABLE project_platform_slurm_defaults (
    project_id   uuid NOT NULL,
    platform_id  uuid NOT NULL,
    -- {"sbatch": {...}, "srun": {...}}, string values only; validated again per call.
    options      jsonb NOT NULL CHECK (jsonb_typeof(options) = 'object'
                                       AND options - 'sbatch' - 'srun' = '{}'::jsonb
                                       AND NOT (options -> 'sbatch' ? 'account')),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, platform_id),
    CONSTRAINT project_platform_slurm_defaults_grant
        FOREIGN KEY (platform_id, project_id)
        REFERENCES hpc_platform_project_grants (platform_id, project_id) ON DELETE CASCADE
);

-- 0033's function, with the Slurm grants added to the tables an active
-- platform_admin may delete from (directly or by cascade), and the Project Slurm
-- defaults to those an account-link or Platform-grant removal cascades into.
-- Adding or changing a row still needs an operator.
CREATE OR REPLACE FUNCTION nest_require_operator() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    changed text;
    actor uuid;
BEGIN
    IF nest_audit_setting('nest.audit_operator') IS NOT NULL THEN
        RETURN COALESCE(NEW, OLD);
    END IF;
    IF TG_TABLE_NAME IN ('hpc_platform_project_grants', 'project_platform_accounts',
                         'provider_project_approvals')
       OR (TG_TABLE_NAME IN ('project_platform_account_partitions',
                             'project_platform_account_gpu_types',
                             'project_platform_account_slurm_grants',
                             'project_platform_slurm_defaults')
           AND TG_OP = 'DELETE') THEN
        actor := nest_audit_setting('nest.audit_actor_user_id')::uuid;
        IF actor IS NOT NULL AND EXISTS (
            SELECT 1 FROM platform_role_assignments r JOIN users u ON u.id = r.user_id
            WHERE r.user_id = actor AND r.role = 'platform_admin' AND u.status = 'active'
        ) THEN
            RETURN COALESCE(NEW, OLD);
        END IF;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        SELECT string_agg(key, ',' ORDER BY key) INTO changed
        FROM jsonb_each(to_jsonb(NEW)) n
        WHERE NOT (key = ANY (COALESCE(TG_ARGV, '{}'::text[])))
          AND n.value IS DISTINCT FROM to_jsonb(OLD) -> key;
        IF changed IS NULL THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION '% is operator managed: name the operator making the change', TG_TABLE_NAME
        USING ERRCODE = 'insufficient_privilege',
              CONSTRAINT = TG_TABLE_NAME || '_operator_managed';
END;
$$;

CREATE TRIGGER project_platform_account_slurm_grants_immutable
    BEFORE UPDATE ON project_platform_account_slurm_grants
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_change();
CREATE TRIGGER project_platform_account_slurm_grants_operator_managed
    BEFORE INSERT OR DELETE ON project_platform_account_slurm_grants
    FOR EACH ROW EXECUTE FUNCTION nest_require_operator();
CREATE TRIGGER project_platform_account_slurm_grants_no_truncate
    BEFORE TRUNCATE ON project_platform_account_slurm_grants
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();

CREATE FUNCTION nest_security_audit_account_slurm_grant() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    entitlement project_platform_account_slurm_grants;
BEGIN
    entitlement := COALESCE(NEW, OLD);
    PERFORM nest_security_audit(
        CASE TG_OP WHEN 'INSERT' THEN 'slurm_account.slurm_grant.added'
                   ELSE 'slurm_account.slurm_grant.removed' END,
        p_project => entitlement.project_id, p_resource_type => 'slurm_account',
        p_resource_id => entitlement.slurm_account_id::text,
        p_details => jsonb_build_object(
            'platform_id', entitlement.platform_id, 'option', entitlement.option,
            'value', entitlement.value));
    RETURN NULL;
END;
$$;

CREATE TRIGGER project_platform_account_slurm_grants_security_audit
    AFTER INSERT OR DELETE ON project_platform_account_slurm_grants
    FOR EACH ROW EXECUTE FUNCTION nest_security_audit_account_slurm_grant();

CREATE TRIGGER project_platform_slurm_defaults_immutable
    BEFORE UPDATE ON project_platform_slurm_defaults
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change('project_id', 'platform_id');
CREATE TRIGGER project_platform_slurm_defaults_operator_managed
    BEFORE INSERT OR UPDATE OR DELETE ON project_platform_slurm_defaults
    FOR EACH ROW EXECUTE FUNCTION nest_require_operator('updated_at');
CREATE TRIGGER project_platform_slurm_defaults_no_truncate
    BEFORE TRUNCATE ON project_platform_slurm_defaults
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();

CREATE FUNCTION nest_security_audit_project_slurm_defaults() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    rec project_platform_slurm_defaults;
BEGIN
    rec := COALESCE(NEW, OLD);
    IF TG_OP = 'UPDATE' AND NEW.options IS NOT DISTINCT FROM OLD.options THEN
        RETURN NULL;
    END IF;
    PERFORM nest_security_audit(
        CASE TG_OP WHEN 'DELETE' THEN 'project.slurm_defaults.cleared'
                   ELSE 'project.slurm_defaults.set' END,
        p_project => rec.project_id, p_resource_type => 'platform',
        p_resource_id => rec.platform_id::text,
        p_details => CASE WHEN TG_OP = 'DELETE' THEN '{}'::jsonb
                          ELSE jsonb_build_object('options', NEW.options) END);
    RETURN NULL;
END;
$$;

CREATE TRIGGER project_platform_slurm_defaults_security_audit
    AFTER INSERT OR UPDATE OR DELETE ON project_platform_slurm_defaults
    FOR EACH ROW EXECUTE FUNCTION nest_security_audit_project_slurm_defaults();

CREATE TABLE execution_attempt_slurm_observations (
    attempt_id   bigint PRIMARY KEY REFERENCES execution_attempts (id),
    source       text NOT NULL CHECK (source IN ('squeue', 'sacct')),
    observed_at  timestamptz NOT NULL DEFAULT now(),
    -- As Slurm printed them; NULL when it reported nothing.
    partition    text CHECK (partition ~ '^[A-Za-z0-9_.-]{1,64}$'),
    qos          text CHECK (qos ~ '^[A-Za-z0-9_.-]{1,64}$'),
    account      text CHECK (account ~ '^[A-Za-z0-9_.-]{1,64}$'),
    node_list    text CHECK (length(node_list) BETWEEN 1 AND 2000)
);

CREATE TRIGGER execution_attempt_slurm_observations_no_delete
    BEFORE DELETE ON execution_attempt_slurm_observations
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_change();
CREATE TRIGGER execution_attempt_slurm_observations_no_truncate
    BEFORE TRUNCATE ON execution_attempt_slurm_observations
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();
