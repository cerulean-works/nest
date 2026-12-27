-- 0054: the sessions of ended logins can be deleted, and "last active" no longer
-- reads every session (#508).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- Each refresh of a login adds a user_sessions row, and rows were never deleted.
--
-- 1. When a User was last active was the latest of their sign-ins and of every
--    session they ever had (a session's creation, or its last refresh). It is
--    now stored for each User in user_last_active, kept up to date by a trigger
--    on user_sessions and filled here from the rows that exist. "Last active"
--    reads it from there, so deleting sessions changes nothing that is shown.
--
-- 2. With NEST_AUTH_SESSION_CLEANUP_INTERVAL set, the Controller deletes the
--    sessions of a login (a session family) once none of them can be refreshed
--    any more: every session of the family is revoked or expired. A login that
--    can still be refreshed keeps all of its sessions, so a refresh secret that
--    was rotated away is still recognised as reused. The audit log is not
--    affected: security_audit_events names sessions without a foreign key.
--
-- 3. Indexes for what reads sessions by family, by User and by reference.
--
-- Additive: no existing row changes. Running an older Controller on this schema
-- works, but it still reads every session for "last active"; as with every
-- migration, restoring the pre-upgrade backup is the way back after rows of
-- ended logins were deleted.

CREATE TABLE user_last_active (
    user_id          uuid PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    last_active_at   timestamptz NOT NULL
);

-- The stored time only moves forward, so it is the latest use of any session.
CREATE FUNCTION nest_user_last_active() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO user_last_active (user_id, last_active_at)
    VALUES (NEW.user_id, GREATEST(NEW.created_at, NEW.last_used_at))
    ON CONFLICT (user_id) DO UPDATE
        SET last_active_at = EXCLUDED.last_active_at
        WHERE user_last_active.last_active_at < EXCLUDED.last_active_at;
    RETURN NULL;
END;
$$;

CREATE TRIGGER user_sessions_last_active
    AFTER INSERT OR UPDATE OF created_at, last_used_at ON user_sessions
    FOR EACH ROW EXECUTE FUNCTION nest_user_last_active();

-- Below the trigger, which locks user_sessions against inserts and updates until
-- this migration commits: a session signed in meanwhile waits for that, and the
-- trigger records it when it goes through.
INSERT INTO user_last_active (user_id, last_active_at)
SELECT user_id, max(GREATEST(created_at, last_used_at))
FROM user_sessions
GROUP BY user_id;

-- A login (a session family) that still has a session which can be refreshed,
-- and so is never deleted: one row per such login at most.
CREATE INDEX user_sessions_family_live ON user_sessions (family_id) WHERE revoked_at IS NULL;

-- Every session of a User, ended ones included: disabling or deleting a User
-- and signing out everywhere select them all. user_sessions_user covers the
-- unrevoked ones only.
CREATE INDEX user_sessions_user_all ON user_sessions (user_id);

-- The references from user_sessions and cli_login_requests to a session, so that
-- deleting one finds the rows that name it (ON DELETE SET NULL) without a scan.
CREATE INDEX user_sessions_replaced_by
    ON user_sessions (replaced_by_session_id) WHERE replaced_by_session_id IS NOT NULL;
CREATE INDEX cli_login_requests_decided_by
    ON cli_login_requests (decided_by_session_id) WHERE decided_by_session_id IS NOT NULL;
CREATE INDEX cli_login_requests_session
    ON cli_login_requests (session_id) WHERE session_id IS NOT NULL;
