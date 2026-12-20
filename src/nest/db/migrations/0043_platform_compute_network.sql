-- 0043: Whether a Platform's compute nodes reach the network (#435).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- compute_network records NEST_PLATFORM_<ID>_COMPUTE_NETWORK for a Platform
-- mirrored from the environment: 'full' (compute nodes reach the network, as Nest
-- has always assumed) or 'none' (they reach nothing outside the cluster). Every
-- existing Platform, and every operator-managed one, is 'full', so nothing changes
-- for them. The Controller's environment sync sets it at every start, and the
-- Console and the SDK read it to tell users before and during a run. Changes are
-- recorded by the existing hpc_platforms security audit trigger.

ALTER TABLE hpc_platforms
    ADD COLUMN compute_network text NOT NULL DEFAULT 'full'
        CHECK (compute_network IN ('full', 'none'));
