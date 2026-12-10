-- 0034: Attribute GPU usage to logical GPU types (#192).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- execution_reservations.gpu_type: the logical GPU type an attempt's reserved
-- GPUs count against at admission, from the Platform's operator inventory: the
-- call's explicit gpu_type, or the only type the inventory lists for its
-- partition. NULL when the attempt reserves no GPU, the Controller has no
-- inventory, or the call is untyped on a partition with several types (Slurm
-- may place it on any of them). Admission counts live reservations by it for the
-- inventory's per-type limits (gpu_type_limits), under the admission lock. Set at
-- insert like every reservation column (0018 keeps the table append-only).
--
-- execution_attempt_accounting.observed_gpu_type: the logical GPU type Slurm
-- actually allocated, mapped from the record's typed GRES (gpu_type, as Slurm
-- named it) through the inventory partition the attempt ran on, when the
-- collector recorded it. NULL when Slurm recorded no typed GRES, more than one
-- type, or one the inventory does not map: unknown is never guessed.
-- observed_inventory_version is the inventory version that mapping used (set
-- whenever the collector had an inventory, even when the type stayed unknown),
-- since the inventory may change between admission and the record; NULL means
-- no inventory was consulted. Both are set only together with a recorded row.
--
-- Admission counts a cap conservatively across the cutover: a live GPU
-- reservation attributed to no type (any from before this migration) counts
-- against every capped type its attempt's partition offers (see GpuTypeCap).
--
-- Additive: existing rows keep NULL, the same as unattributed.

ALTER TABLE execution_reservations
    ADD COLUMN gpu_type text CHECK (gpu_type ~ '^[a-z0-9][a-z0-9_.-]{0,31}$');

CREATE INDEX execution_reservations_gpu_type
    ON execution_reservations (platform_id, gpu_type) WHERE gpu_type IS NOT NULL;

ALTER TABLE execution_attempt_accounting
    ADD COLUMN observed_gpu_type text
        CHECK (observed_gpu_type ~ '^[a-z0-9][a-z0-9_.-]{0,31}$'),
    ADD COLUMN observed_inventory_version integer
        CHECK (observed_inventory_version >= 0),
    ADD CONSTRAINT execution_attempt_accounting_observed_recorded
        CHECK (status = 'recorded'
               OR (observed_gpu_type IS NULL AND observed_inventory_version IS NULL)),
    ADD CONSTRAINT execution_attempt_accounting_observed_inventory
        CHECK (observed_gpu_type IS NULL OR observed_inventory_version IS NOT NULL);
