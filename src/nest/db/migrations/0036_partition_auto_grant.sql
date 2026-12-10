-- 0036: automatic partition placement grant (E09, #193).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A call may ask the Controller to place it (`@nest.remote(partition="auto")`):
-- the Controller discovers the Platform's partitions with read-only Slurm queries
-- and submits once to the partitions that the operator's capability inventory,
-- the Project's partition and GPU type grants, Slurm's limits and admission all
-- allow. The operator enables that per Project x Platform account link with a
-- Slurm grant (0035) of the new option 'partition_auto', value 'true'
-- (`nest-db account allow-slurm-grant PLATFORM NAME partition_auto`). Like the
-- other Slurm grants it hangs off the account link, is only added or removed,
-- needs an operator to add, may be removed by an active platform_admin, is
-- re-checked share-locked with every attempt and is audited
-- (slurm_account.slurm_grant.*). The grant enables discovery only: it grants no
-- partition, GPU type, account or QoS, and Slurm still decides placement.
--
-- Additive: no row changes and no grant exists after the upgrade, so no call is
-- placed automatically until an operator adds one.

ALTER TABLE project_platform_account_slurm_grants
    DROP CONSTRAINT project_platform_account_slurm_grants_option_check;
ALTER TABLE project_platform_account_slurm_grants
    ADD CONSTRAINT project_platform_account_slurm_grants_option_check
    CHECK (option IN ('qos', 'exclusive', 'profile', 'partition_auto'));
ALTER TABLE project_platform_account_slurm_grants
    ADD CONSTRAINT project_platform_account_slurm_grants_partition_auto_check
    CHECK (option <> 'partition_auto' OR value = 'true');
