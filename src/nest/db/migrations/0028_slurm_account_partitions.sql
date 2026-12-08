-- 0028: partitions a Project's Slurm account may select per call (E04/D08, #191).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A call may name a Slurm partition (`@nest.remote(partition=...)`). Without a
-- partition it runs on the Platform's default partition, as before. With one, the
-- Controller admits it only when the operator lists that partition for the
-- Platform (`<prefix>PARTITIONS`) and a row here entitles the Project's resolved
-- Slurm account to it on that Platform. Naming the default partition needs no row,
-- because a call without a partition already runs there.
--
-- A row hangs off its Project x Platform account link (0013): unlinking the account,
-- or revoking the Project's Platform grant, removes its partitions. Rows are only
-- added or removed, never changed, and only by an operator; every change is
-- recorded in the security audit log (slurm_account.partition.*). Nothing here
-- grants a Platform, an account or an execution authority, and Slurm's own
-- association and partition limits still decide. Additive: no row exists after the
-- upgrade, so no call can select a partition other than the default until an
-- operator adds one.

CREATE TABLE project_platform_account_partitions (
    project_id        uuid NOT NULL,
    platform_id       uuid NOT NULL,
    slurm_account_id  bigint NOT NULL,
    -- The same syntax a call's partition must have (ExecuteRequest.partition).
    partition         text NOT NULL
                      CHECK (partition ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'),
    created_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, platform_id, slurm_account_id, partition),
    CONSTRAINT project_platform_account_partitions_link
        FOREIGN KEY (project_id, platform_id, slurm_account_id)
        REFERENCES project_platform_accounts (project_id, platform_id, slurm_account_id)
        ON DELETE CASCADE
);

CREATE TRIGGER project_platform_account_partitions_immutable
    BEFORE UPDATE ON project_platform_account_partitions
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_change();
CREATE TRIGGER project_platform_account_partitions_operator_managed
    BEFORE INSERT OR DELETE ON project_platform_account_partitions
    FOR EACH ROW EXECUTE FUNCTION nest_require_operator();
CREATE TRIGGER project_platform_account_partitions_no_truncate
    BEFORE TRUNCATE ON project_platform_account_partitions
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();

CREATE FUNCTION nest_security_audit_account_partition() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    entitlement project_platform_account_partitions;
BEGIN
    entitlement := COALESCE(NEW, OLD);
    PERFORM nest_security_audit(
        CASE TG_OP WHEN 'INSERT' THEN 'slurm_account.partition.added'
                   ELSE 'slurm_account.partition.removed' END,
        p_project => entitlement.project_id, p_resource_type => 'slurm_account',
        p_resource_id => entitlement.slurm_account_id::text,
        p_details => jsonb_build_object(
            'platform_id', entitlement.platform_id, 'partition', entitlement.partition));
    RETURN NULL;
END;
$$;

CREATE TRIGGER project_platform_account_partitions_security_audit
    AFTER INSERT OR DELETE ON project_platform_account_partitions
    FOR EACH ROW EXECUTE FUNCTION nest_security_audit_account_partition();
