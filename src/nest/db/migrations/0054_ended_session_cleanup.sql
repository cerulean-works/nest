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
-- 4. What waits. The locks below are the first thing this migration does, and
--    each is held until this migration commits, index builds included. Whatever
--    waits for one of them waits for the whole migration. Plain reads go on.
--
--    - A new sign-in request of the command line, from the time it takes the
--      lock of the sign-in cap, waits for that lock.
--    - Locks on a row of users wait at the next statement: every sign-in,
--      refresh, sign-in decision and CLI sign-in redeem, a sign-out
--      everywhere, a disabling and a deletion, and every write to users or
--      insert of a row that references a User (creating a User, a submission's
--      check of its submitter, a change of the Console language).
--    - A sign-out of one login, which locks its sessions without locking its
--      User, waits at the lock on user_sessions.
--    - A poll of a pending sign-in request, which updates its request alone,
--      waits at the lock on cli_login_requests.
--
-- Additive: no existing row changes and nothing is deleted. A Controller of a
-- version before this migration does not start on the database afterwards: it
-- refuses a database with a migration it does not have. To go back, restore the
-- backup taken before the upgrade first, then start the older Controller.

-- Every lock this migration needs, taken at its start and in one order, so that
-- it never holds one of them while it waits for a transaction that needs it
-- (see "Lock order" in docs/source/database.md).
--
-- 0. The lock of the sign-in cap, an advisory lock of the application
--    (CLI_LOGIN_CAP_LOCK_CLASS in nest/db/cli_logins.py, 0x4E53434C). A new
--    sign-in request (CLILoginStore.create) takes it and then writes
--    cli_login_requests; its insert then locks users, through the foreign key
--    to users, although it names no User yet. It is the one path that writes
--    cli_login_requests before it locks users. Taken first, this statement
--    waits here, holding nothing, until such a request is stored. A request
--    that starts later waits for this lock until the migration commits, so it
--    never holds a request row while the migration holds users.
--    Without this lock, cli_login_requests cannot be locked at all without a
--    deadlock: locked after users, the migration would wait for a request row
--    whose insert waits for the migration; locked before users, a redeem or a
--    decision that holds a User would wait for the migration while the
--    migration waits for that User.
SELECT pg_advisory_xact_lock(1314079564, 0);

-- 1. users, EXCLUSIVE. The back-fill below inserts rows that reference users,
--    and each insert locks the User's row for its foreign key. That lock must
--    never wait: a disabling, a deletion and a sign-out everywhere hold their
--    User FOR UPDATE and then update user_sessions, which waits for the lock
--    the trigger below takes; waiting for each other is a deadlock.
--
--    EXCLUSIVE covers every lock on a row: SELECT ... FOR UPDATE and FOR SHARE
--    take ROW SHARE on the table, which the weaker SHARE mode lets through. So
--    every transaction that holds a row of users makes this statement wait here,
--    holding no lock on a table, until it commits; one that starts later waits
--    for the migration at its first lock on a User. A transaction that locks two
--    Users one after the other is on one side of this statement only: it holds
--    its first table lock on users until it commits.
--
-- 2. user_sessions, SHARE ROW EXCLUSIVE. The trigger below takes this lock,
--    and each index a SHARE lock, so it is taken here, before any of them. A
--    transaction that arrives here while the migration waits for it holds no
--    lock on users (it would be waiting at the first statement instead). The
--    application has one such path: a sign-out of one login, which holds the
--    family's advisory lock and its session rows, and then deletes access
--    tokens and commits. It needs nothing this migration holds.
--
--    No statement of the application writes to user_sessions before it has
--    locked its User (sign-in and a refresh FOR SHARE, a disabling, a deletion
--    and a sign-out everywhere FOR UPDATE), and the sessions of a family never
--    change their User.
--
-- 3. cli_login_requests, SHARE. The two indexes below take this lock. A
--    transaction that holds a row this statement waits for holds nothing the
--    migration waits for: a decision and a redeem update their request after
--    they locked their User, so the migration already waited for them at
--    users; a new sign-in request holds the lock of the cap, so it was waited
--    for there; a poll of a pending request updates its request and commits.
--    The row lock a redeem takes on its request (FOR UPDATE: ROW SHARE) does
--    not wait for SHARE: the redeem goes on to its User and waits for the
--    migration there.
LOCK TABLE users IN EXCLUSIVE MODE;
LOCK TABLE user_sessions IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE cli_login_requests IN SHARE MODE;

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

-- Below the trigger, which records each insert: a session signed in while the
-- migration ran waited for its lock on user_sessions and was recorded by the
-- trigger when it went through. The lock on users is held, so the foreign key
-- check of each row never waits while user_sessions is locked.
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
