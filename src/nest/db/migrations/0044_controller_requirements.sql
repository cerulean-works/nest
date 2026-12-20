-- 0044: The Controller forward guard (#431 Phase 2b).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- controller_requirements lists features this database needs from every Controller
-- that serves it, such as `platform_config_db` or `transport_agent`. A Controller
-- refuses to start while a row names a requirement its build does not support, so
-- rolling back to a release that would silently ignore what a newer one stored
-- fails at startup instead. The feature that needs a requirement writes its row in
-- the same transaction as its first dependent data; this migration adds the table
-- empty, and nothing in this release writes it.
--
-- Additive: no existing row changes, and an empty table changes nothing.

CREATE TABLE controller_requirements (
    requirement      text PRIMARY KEY
        CHECK (requirement ~ '^[a-z][a-z0-9_]{0,62}$'),
    added_at         timestamptz NOT NULL DEFAULT now(),
    added_by_version text
        CHECK (added_by_version IS NULL OR length(added_by_version) BETWEEN 1 AND 64)
);
