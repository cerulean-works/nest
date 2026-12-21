-- 0050: Whether a Platform has GPUs (#460).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- gpu records NEST_PLATFORM_<ID>_GPU for a Platform mirrored from the environment:
-- 'available' (its nodes have GPUs, as Nest has always assumed) or 'none' (a
-- CPU-only Platform). Every existing Platform, and every operator-managed one, is
-- 'available', so nothing changes for them. The Controller's environment sync sets
-- it at every start, and the Console and the SDK read it to show "CPU only".
-- Changes are recorded by the existing hpc_platforms security audit trigger.

ALTER TABLE hpc_platforms
    ADD COLUMN gpu text NOT NULL DEFAULT 'available'
        CHECK (gpu IN ('available', 'none'));
