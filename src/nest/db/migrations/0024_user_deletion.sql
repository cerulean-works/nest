-- 0024: deleting a User through Nest (#139): a durable tombstone, not erasure.
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A deleted User is a third, final status beside 'active' and 'disabled'. The row
-- and its identities are kept, so nothing that references them changes: execution
-- ownership, reservations, Project memberships, invitations, audit records and
-- accounting keep the same User ID, and a deleted User's Google (issuer, subject)
-- still resolves to this row. Sign-in therefore finds a User that is not active
-- and is refused (IdentityStore.create_session), instead of creating a new
-- account; an email address alone never identifies a User (0003).
--
-- Every authorization check already requires users.status = 'active', so a
-- deleted User has no effective Project role, platform role, session or
-- admission from the commit on. Unlike 'disabled', 'deleted' cannot be undone:
-- restoring or re-enrolling a deleted User, and physically erasing one, are
-- left to a later, explicit decision. Rows already stored are not touched.

ALTER TABLE users ADD COLUMN deleted_at timestamptz;

ALTER TABLE users DROP CONSTRAINT users_status_check;
ALTER TABLE users ADD CONSTRAINT users_status_check
    CHECK (status IN ('active', 'disabled', 'deleted'));

-- disabled_at keeps meaning "access stopped": set for a disabled and a deleted User.
-- Deleting a disabled User keeps when they were disabled.
ALTER TABLE users DROP CONSTRAINT users_check;
ALTER TABLE users ADD CONSTRAINT users_disabled_at_check
    CHECK ((status = 'active') = (disabled_at IS NULL));
ALTER TABLE users ADD CONSTRAINT users_deleted_at_check
    CHECK ((status = 'deleted') = (deleted_at IS NOT NULL));

-- 'deleted' is final: a deleted User is never enabled or disabled again, and when
-- they were deleted never changes.
CREATE FUNCTION nest_forbid_user_undelete() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'deleted' AND (NEW.status IS DISTINCT FROM 'deleted'
            OR NEW.deleted_at IS DISTINCT FROM OLD.deleted_at
            OR NEW.disabled_at IS DISTINCT FROM OLD.disabled_at) THEN
        RAISE EXCEPTION 'a deleted User cannot be restored'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'users_deleted_final';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER users_deleted_final BEFORE UPDATE ON users
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_user_undelete();

-- A deleted User can never be given a new Project or Organization membership,
-- nor become a Project's Owner or an org_admin. FOR SHARE conflicts with the
-- deletion's row lock, so a concurrent add or ownership transfer either commits
-- first, and the deletion then sees it (and refuses a required Owner), or waits
-- for the deletion and is refused here. Existing memberships may still be
-- demoted or removed.
CREATE FUNCTION nest_forbid_deleted_member() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    member_status text;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.role IS NOT DISTINCT FROM OLD.role THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.role NOT IN ('owner', 'org_admin') THEN
        RETURN NEW;
    END IF;
    SELECT status INTO member_status FROM users WHERE id = NEW.user_id FOR SHARE;
    -- A missing User is left to the foreign key.
    IF FOUND AND member_status = 'deleted' THEN
        RAISE EXCEPTION 'a deleted User cannot be given a membership or role'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'memberships_not_deleted_user';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER project_memberships_not_deleted_user
    BEFORE INSERT OR UPDATE OF role ON project_memberships
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_deleted_member();
CREATE TRIGGER organization_memberships_not_deleted_user
    BEFORE INSERT OR UPDATE OF role ON organization_memberships
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_deleted_member();

-- The security audit log (0009) names a deletion as such. Before this, any status
-- other than 'disabled' was recorded as user.enabled.
CREATE OR REPLACE FUNCTION nest_security_audit_user() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        PERFORM nest_security_audit(
            CASE NEW.status
                WHEN 'deleted' THEN 'user.deleted'
                WHEN 'disabled' THEN 'user.disabled'
                ELSE 'user.enabled'
            END,
            p_target => NEW.id, p_resource_type => 'user', p_resource_id => NEW.id::text);
    END IF;
    RETURN NULL;
END;
$$;
