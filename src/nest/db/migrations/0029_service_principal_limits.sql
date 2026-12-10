-- 0029: an operator may change a service principal's quotas (B09, #223).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- 0020 made every column of service_principals immutable except its status, so
-- raising a principal's max_active_sessions or max_exchanges_per_hour meant
-- creating a new principal under a new name and moving its trust policies and
-- grants. This lets an operator change the two quotas of an active principal in
-- place (`nest-db service-principal set-limits`). Nothing else changes:
--
-- * the name, description, ID and creation time stay immutable;
-- * a revoked principal's quotas can't change, because revocation is final;
-- * the change needs an operator and a reason (0020's nest_require_operator
--   trigger already covers UPDATE), and the bounds stay 1-100 and 1-10000;
-- * every change is recorded in the security audit log as
--   service_principal.limits_changed, with the old and new values.
--
-- A lower limit never ends a live service session: the exchange checks the
-- quotas only when it issues one. Additive: no row changes during the upgrade.

DROP TRIGGER service_principals_immutable ON service_principals;
CREATE TRIGGER service_principals_immutable BEFORE UPDATE ON service_principals
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change(
        'id', 'name', 'description', 'created_at');

CREATE FUNCTION nest_service_principal_limits() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.max_active_sessions IS DISTINCT FROM OLD.max_active_sessions
        OR NEW.max_exchanges_per_hour IS DISTINCT FROM OLD.max_exchanges_per_hour)
       AND (OLD.status <> 'active' OR NEW.status <> 'active') THEN
        RAISE EXCEPTION 'only an active service principal''s limits can change'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'service_principals_limits_active';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER service_principals_limits_active BEFORE UPDATE ON service_principals
    FOR EACH ROW EXECUTE FUNCTION nest_service_principal_limits();

CREATE FUNCTION nest_security_audit_service_limits() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.max_active_sessions IS DISTINCT FROM OLD.max_active_sessions
       OR NEW.max_exchanges_per_hour IS DISTINCT FROM OLD.max_exchanges_per_hour THEN
        PERFORM nest_security_audit(
            'service_principal.limits_changed', p_resource_type => 'service_principal',
            p_resource_id => NEW.id::text,
            p_details => jsonb_build_object(
                'name', NEW.name, 'service_principal_id', NEW.id,
                'old_max_active_sessions', OLD.max_active_sessions,
                'max_active_sessions', NEW.max_active_sessions,
                'old_max_exchanges_per_hour', OLD.max_exchanges_per_hour,
                'max_exchanges_per_hour', NEW.max_exchanges_per_hour));
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER service_principals_limits_audit AFTER UPDATE ON service_principals
    FOR EACH ROW EXECUTE FUNCTION nest_security_audit_service_limits();
