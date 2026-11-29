-- 0022: per-User hosted pilot visibility (#96 C, a prerequisite of H09).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A hosted pilot approval is the operator's decision that one Nest User may be
-- shown the Cerulean-hosted pilot connection profile in the Management Console
-- (GET /api/connect) while NEST_CONSOLE_HOSTED_PROFILE=pilot. It is visibility
-- only: it grants no Project, Platform, Slurm account, Provider approval or
-- execution authority, and the Controller still authorizes every call exactly as
-- it does without it. A User without an approved row is not shown the pilot:
-- the default is deny.
--
-- The Console reads this table on every request, with no cache, so an approval or
-- revocation takes effect from the User's next page load on every replica. Only
-- an operator with database credentials (`nest-db pilot`) changes it, naming
-- themselves and a reason; every approval and revocation is recorded in the
-- security audit log (0009). A revocation keeps the row with status 'revoked',
-- never deleted, so history and the current decision are both kept.

CREATE TABLE hosted_pilot_access (
    user_id     uuid PRIMARY KEY REFERENCES users (id) ON DELETE RESTRICT,
    status      text NOT NULL CHECK (status IN ('approved', 'revoked')),
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TRIGGER hosted_pilot_access_immutable BEFORE UPDATE ON hosted_pilot_access
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change('user_id', 'created_at');
CREATE TRIGGER hosted_pilot_access_no_delete BEFORE DELETE ON hosted_pilot_access
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_change();
CREATE TRIGGER hosted_pilot_access_no_truncate BEFORE TRUNCATE ON hosted_pilot_access
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();

-- Operator managed: nest_require_operator (0012, 0017) admits a platform_admin
-- only on the tables it lists, which this is not, so every change must name the
-- operator making it.
CREATE TRIGGER hosted_pilot_access_operator_managed
    BEFORE INSERT OR UPDATE ON hosted_pilot_access
    FOR EACH ROW EXECUTE FUNCTION nest_require_operator();

CREATE FUNCTION nest_security_audit_hosted_pilot() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.status IS NOT DISTINCT FROM OLD.status THEN
        RETURN NULL;
    END IF;
    PERFORM nest_security_audit(
        CASE NEW.status WHEN 'approved' THEN 'hosted_pilot.access.granted'
                        ELSE 'hosted_pilot.access.revoked' END,
        p_target => NEW.user_id, p_resource_type => 'hosted_pilot',
        p_resource_id => NEW.user_id::text);
    RETURN NULL;
END;
$$;

CREATE TRIGGER hosted_pilot_access_security_audit
    AFTER INSERT OR UPDATE ON hosted_pilot_access
    FOR EACH ROW EXECUTE FUNCTION nest_security_audit_hosted_pilot();
