-- 0040: audited, time-limited support access to a Project (#335).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A platform administrator can join a Project as *support*: an ordinary
-- membership row that also carries when it expires and why it was granted.
--
--   support_expires_at  set for a support grant, NULL for every other membership.
--                       At most seven days after the grant was written. A
--                       support grant is never the Owner.
--   support_reason      the administrator's reason, 1 to 1000 characters; set
--                       exactly when support_expires_at is.
--
-- Both columns are fixed when the row is written: a membership never becomes, or
-- stops being, a support grant, and its expiry is never extended. An expired grant
-- confers nothing (the authorization queries compare the expiry with now()); the
-- Controller's periodic sweep then deletes it, which the triggers below record.
--
-- Every support grant, role change and removal is recorded three times, by
-- triggers, whoever made it:
--
--   project_audit_events   as the usual member_added, member_role_changed or
--                          member_removed, now with support_expires_at set;
--   platform_audit_events  as support_access_granted, support_access_role_changed
--                          or support_access_ended (details: project_id, role,
--                          expires_at, and for an end whether it expired, ended
--                          with the administrator's platform_admin role, the
--                          administrator left, or someone removed it);
--   security_audit_events  as project.support_access.granted, .role_changed or
--                          .ended.
--
-- Support access exists only because its holder is a platform administrator:
-- revoking platform_admin, however it is done, ends every support grant they hold.
--
-- No existing row changes: every current membership keeps NULL in both columns.

ALTER TABLE project_memberships
    ADD COLUMN support_expires_at timestamptz,
    ADD COLUMN support_reason text CHECK (length(support_reason) BETWEEN 1 AND 1000),
    ADD CONSTRAINT project_memberships_support_reason
        CHECK ((support_expires_at IS NULL) = (support_reason IS NULL)),
    ADD CONSTRAINT project_memberships_support_not_owner
        CHECK (support_expires_at IS NULL OR role <> 'owner');

CREATE INDEX project_memberships_support_expiry ON project_memberships (support_expires_at)
    WHERE support_expires_at IS NOT NULL;

CREATE FUNCTION nest_support_access_rules() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.support_expires_at IS NOT NULL
           AND NOT (NEW.support_expires_at > now()
                    AND NEW.support_expires_at <= now() + interval '7 days') THEN
            RAISE EXCEPTION 'Support access must expire within seven days'
                USING ERRCODE = 'check_violation',
                      CONSTRAINT = 'project_memberships_support_expiry';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.support_expires_at IS DISTINCT FROM OLD.support_expires_at
       OR NEW.support_reason IS DISTINCT FROM OLD.support_reason THEN
        RAISE EXCEPTION 'A support grant''s expiry and reason are fixed'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'project_memberships_support_immutable';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER project_memberships_support_rules BEFORE INSERT OR UPDATE ON project_memberships
    FOR EACH ROW EXECUTE FUNCTION nest_support_access_rules();

-- Project audit: the membership trigger of 0008, now recording whether the
-- membership is a support grant.
ALTER TABLE project_audit_events ADD COLUMN support_expires_at timestamptz;

CREATE OR REPLACE FUNCTION nest_audit_project_membership() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    actor uuid := nest_audit_setting('nest.audit_actor_user_id')::uuid;
    operator text := nest_audit_setting('nest.audit_operator');
    why text := nest_audit_setting('nest.audit_reason');
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO project_audit_events
            (project_id, event, target_user_id, new_role, actor_user_id, actor_operator, reason,
             support_expires_at)
        VALUES (NEW.project_id, 'member_added', NEW.user_id, NEW.role,
                COALESCE(actor, NEW.added_by_user_id,
                         CASE WHEN NEW.role = 'owner' THEN NEW.user_id END),
                operator, COALESCE(why, NEW.support_reason), NEW.support_expires_at);
        RETURN NEW;
    ELSIF TG_OP = 'UPDATE' THEN
        IF NEW.role IS DISTINCT FROM OLD.role THEN
            INSERT INTO project_audit_events
                (project_id, event, target_user_id, old_role, new_role,
                 actor_user_id, actor_operator, reason, support_expires_at)
            VALUES (NEW.project_id, 'member_role_changed', NEW.user_id, OLD.role, NEW.role,
                    actor, operator, why, NEW.support_expires_at);
        END IF;
        RETURN NEW;
    END IF;
    INSERT INTO project_audit_events
        (project_id, event, target_user_id, old_role, actor_user_id, actor_operator, reason,
         support_expires_at)
    VALUES (OLD.project_id, 'member_removed', OLD.user_id, OLD.role, actor, operator, why,
            OLD.support_expires_at);
    RETURN OLD;
END;
$$;

-- Platform and security audit of support grants.
ALTER TABLE platform_audit_events DROP CONSTRAINT platform_audit_events_event_check;
ALTER TABLE platform_audit_events ADD CONSTRAINT platform_audit_events_event_check
    CHECK (event IN (
        'bootstrap_completed',
        'bootstrap_refused',
        'platform_role_granted',
        'platform_role_revoked',
        'support_access_granted',
        'support_access_role_changed',
        'support_access_ended'));

CREATE FUNCTION nest_audit_support_access() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    actor uuid := nest_audit_setting('nest.audit_actor_user_id')::uuid;
    operator text := nest_audit_setting('nest.audit_operator');
    why text := nest_audit_setting('nest.audit_reason');
    ended text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.support_expires_at IS NULL THEN
            RETURN NULL;
        END IF;
        INSERT INTO platform_audit_events
            (event, target_user_id, actor_user_id, actor_operator, reason, details)
        VALUES ('support_access_granted', NEW.user_id, COALESCE(actor, NEW.added_by_user_id),
                operator, NEW.support_reason,
                jsonb_build_object('project_id', NEW.project_id, 'role', NEW.role,
                                   'expires_at', NEW.support_expires_at));
        PERFORM nest_security_audit(
            'project.support_access.granted', p_actor => NEW.added_by_user_id,
            p_target => NEW.user_id, p_project => NEW.project_id,
            p_resource_type => 'project', p_resource_id => NEW.project_id::text,
            p_details => jsonb_build_object('role', NEW.role,
                                            'expires_at', NEW.support_expires_at));
        RETURN NULL;
    ELSIF TG_OP = 'UPDATE' THEN
        IF NEW.support_expires_at IS NULL OR NEW.role IS NOT DISTINCT FROM OLD.role THEN
            RETURN NULL;
        END IF;
        INSERT INTO platform_audit_events
            (event, target_user_id, actor_user_id, actor_operator, reason, details)
        VALUES ('support_access_role_changed', NEW.user_id, actor, operator, why,
                jsonb_build_object('project_id', NEW.project_id, 'old_role', OLD.role,
                                   'role', NEW.role, 'expires_at', NEW.support_expires_at));
        PERFORM nest_security_audit(
            'project.support_access.role_changed', p_target => NEW.user_id,
            p_project => NEW.project_id, p_resource_type => 'project',
            p_resource_id => NEW.project_id::text,
            p_details => jsonb_build_object('old_role', OLD.role, 'new_role', NEW.role));
        RETURN NULL;
    END IF;
    IF OLD.support_expires_at IS NULL THEN
        RETURN NULL;
    END IF;
    ended := CASE
        WHEN OLD.support_expires_at <= now() THEN 'expired'
        WHEN NOT EXISTS (SELECT 1 FROM platform_role_assignments
                         WHERE user_id = OLD.user_id AND role = 'platform_admin')
            THEN 'platform_role_revoked'
        WHEN actor = OLD.user_id THEN 'left'
        ELSE 'removed'
    END;
    INSERT INTO platform_audit_events
        (event, target_user_id, actor_user_id, actor_operator, reason, details)
    VALUES ('support_access_ended', OLD.user_id, actor, operator, why,
            jsonb_build_object('project_id', OLD.project_id, 'role', OLD.role,
                               'expires_at', OLD.support_expires_at, 'ended', ended));
    PERFORM nest_security_audit(
        'project.support_access.ended', p_target => OLD.user_id, p_project => OLD.project_id,
        p_resource_type => 'project', p_resource_id => OLD.project_id::text, p_reason => ended,
        p_details => jsonb_build_object('role', OLD.role));
    RETURN NULL;
END;
$$;

CREATE TRIGGER project_memberships_support_audit
    AFTER INSERT OR UPDATE OR DELETE ON project_memberships
    FOR EACH ROW EXECUTE FUNCTION nest_audit_support_access();

-- Revoking platform_admin ends the support access it was the reason for.
CREATE FUNCTION nest_end_support_access_with_role() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.role = 'platform_admin' THEN
        DELETE FROM project_memberships
            WHERE user_id = OLD.user_id AND support_expires_at IS NOT NULL;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER platform_role_assignments_end_support_access
    AFTER DELETE ON platform_role_assignments
    FOR EACH ROW EXECUTE FUNCTION nest_end_support_access_with_role();

-- Invitations and Invite Links a support grant issued end with its authority:
-- when the grant ends for any reason (expiry, leaving, removal, platform role
-- revocation) or drops below admin, its pending invitations and live links are
-- revoked in the same transaction, so a later grant to the same user can never
-- revive them.
CREATE FUNCTION nest_revoke_support_invitations() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.support_expires_at IS NULL OR OLD.role <> 'admin' THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.role = 'admin' THEN
        RETURN NULL;
    END IF;
    UPDATE project_email_invitations
        SET status = 'revoked', revoked_at = now(), revoked_by_user_id = OLD.user_id,
            updated_at = now()
        WHERE project_id = OLD.project_id AND invited_by_user_id = OLD.user_id
          AND status = 'pending';
    UPDATE project_invite_links
        SET revoked_at = now(), revoked_by_user_id = OLD.user_id
        WHERE project_id = OLD.project_id AND created_by_user_id = OLD.user_id
          AND revoked_at IS NULL;
    RETURN NULL;
END;
$$;

CREATE TRIGGER project_memberships_support_invitations
    AFTER UPDATE OF role OR DELETE ON project_memberships
    FOR EACH ROW EXECUTE FUNCTION nest_revoke_support_invitations();
