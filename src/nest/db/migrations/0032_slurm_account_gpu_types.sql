-- 0032: GPU types a Project's Slurm account may request per call (E04, #192).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A call may require a GPU type (`@nest.remote(gpu_type=...)`). Without one it asks
-- for untyped GPUs, as before. With one, the Controller admits it only when the
-- operator's GPU type inventory (`<prefix>GPU_TYPES` / `<prefix>GPU_TYPES_FILE`)
-- says how Slurm enforces that type on the call's partition, and a row here
-- entitles the Project's resolved Slurm account to that type on that partition
-- and Platform. A row names the partition explicitly, the default one included:
-- entitlement to a type on one partition says nothing about another. A row does
-- not entitle the account to the partition itself; a non-default partition still
-- needs its 0028 row.
--
-- A row hangs off its Project x Platform account link (0013): unlinking the account,
-- or revoking the Project's Platform grant, removes it. Rows are only added or
-- removed, never changed; added only by an operator, removed by an operator or an
-- active platform_admin (as 0028's); every change is recorded in the security
-- audit log (slurm_account.gpu_type.*). Slurm's own association and partition
-- limits still decide. Additive: no row exists after the upgrade, so no call can
-- require a GPU type until an operator adds one.

CREATE TABLE project_platform_account_gpu_types (
    project_id        uuid NOT NULL,
    platform_id       uuid NOT NULL,
    slurm_account_id  bigint NOT NULL,
    -- The same syntax as ExecuteRequest.partition and ExecuteRequest.gpu_type.
    partition         text NOT NULL
                      CHECK (partition ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'),
    gpu_type          text NOT NULL
                      CHECK (gpu_type ~ '^[a-z0-9][a-z0-9_.-]{0,31}$'),
    created_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, platform_id, slurm_account_id, partition, gpu_type),
    CONSTRAINT project_platform_account_gpu_types_link
        FOREIGN KEY (project_id, platform_id, slurm_account_id)
        REFERENCES project_platform_accounts (project_id, platform_id, slurm_account_id)
        ON DELETE CASCADE
);

-- 0028's function, with this table added to the tables an active platform_admin
-- may delete from (directly or by cascade). Adding a row still needs an operator.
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
                             'project_platform_account_gpu_types')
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

CREATE TRIGGER project_platform_account_gpu_types_immutable
    BEFORE UPDATE ON project_platform_account_gpu_types
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_change();
CREATE TRIGGER project_platform_account_gpu_types_operator_managed
    BEFORE INSERT OR DELETE ON project_platform_account_gpu_types
    FOR EACH ROW EXECUTE FUNCTION nest_require_operator();
CREATE TRIGGER project_platform_account_gpu_types_no_truncate
    BEFORE TRUNCATE ON project_platform_account_gpu_types
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();

CREATE FUNCTION nest_security_audit_account_gpu_type() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    entitlement project_platform_account_gpu_types;
BEGIN
    entitlement := COALESCE(NEW, OLD);
    PERFORM nest_security_audit(
        CASE TG_OP WHEN 'INSERT' THEN 'slurm_account.gpu_type.added'
                   ELSE 'slurm_account.gpu_type.removed' END,
        p_project => entitlement.project_id, p_resource_type => 'slurm_account',
        p_resource_id => entitlement.slurm_account_id::text,
        p_details => jsonb_build_object(
            'platform_id', entitlement.platform_id, 'partition', entitlement.partition,
            'gpu_type', entitlement.gpu_type));
    RETURN NULL;
END;
$$;

CREATE TRIGGER project_platform_account_gpu_types_security_audit
    AFTER INSERT OR DELETE ON project_platform_account_gpu_types
    FOR EACH ROW EXECUTE FUNCTION nest_security_audit_account_gpu_type();
