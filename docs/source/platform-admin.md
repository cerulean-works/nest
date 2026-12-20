# Bootstrap and recover platform administration

This page is for operators of a Nest deployment. It covers creating the first
platform administrator, managing and deleting Users as an administrator, joining a
Project as support, and recovering administration when no usable administrator is
left.

`platform_admin` is the service-wide role that manages Nest itself. It grants no
Project role and no Provider or HPC access (see
[Users, Projects and memberships](database#users-projects-and-memberships)). A new
deployment has no administrator. Nest creates the first one exactly once, from
the Google account you name in `NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL`. After that, only
an existing administrator (in the Console, see
[Manage administrators in the Console](#manage-administrators-in-the-console)) or an
operator with database credentials can grant the role.

The bootstrap needs the PostgreSQL database (`NEST_DATABASE_URL`) with migration
`0005_platform_admin_bootstrap` applied (`nest-db upgrade`), and
[Google sign-in](authentication) enabled (`NEST_GOOGLE_CLIENT_ID`).

## Bootstrap the first administrator

1. Set the address of the Google account that should become the first
   administrator, then restart the Controller:

   ```bash
   export NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL="admin@example.com"
   ```

   The Controller logs `Platform bootstrap pending` at startup. It never logs the
   address.

2. Sign in to Nest with that Google account. At the first successful sign-in whose
   address Google reports as **verified**, Nest records the bootstrap and grants
   `platform_admin` to that User in one transaction.

3. Check the result:

   ```bash
   nest-db admin status
   # bootstrap: completed 2026-11-17T09:12:03+00:00 method=google_first_login user_id=0b6c…
   # platform_admin: 1
   #   0b6c… granted=2026-11-17T09:12:03+00:00 status=active
   ```

4. Unset `NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL`. Leaving it set is harmless, as the
   next section explains, and the Controller logs at startup that it has no effect.

### What the bootstrap guarantees

- **Only that account, only verified.** The identity must be a Google identity
  (issuer `https://accounts.google.com`). Its current email claim, as stored
  by the sign-in, must equal the configured address (matched case-insensitively,
  with no other rewriting, so Gmail's dot and `+` variants are different
  addresses). Google must report it as verified. The User must not be
  disabled. Nest reads these facts from the database inside the claim's
  transaction, never from values the caller passes in.
- **Once.** The bootstrap is a single row in `platform_bootstrap`, so concurrent
  sign-ins serialize on it and at most one claim succeeds. The row cannot be
  updated, deleted or truncated.
- **Changing the setting grants nothing.** Once the row exists, a different
  address, or the same one on a new Google account, claims nothing, and
  existing role assignments are never touched. Revoking every administrator
  does not reopen the bootstrap either.
- **Any earlier administrator closes it.** If an administrator is granted any
  other way before the configured account signs in, through `nest-db admin
  grant`, the Python API or plain SQL, that grant records the bootstrap
  (`method=direct_grant`) and the setting can no longer take effect. A
  database that already had an administrator when migration 0005 was applied
  is recorded as `method=preexisting_admin`.
- **Audited.** The claim, every grant and revocation of `platform_admin`, and
  every refused claim by an identity with the configured address are written to
  `platform_audit_events` (see [Audit log](#audit-log)).

- **Active Users only.** A disabled User cannot be granted `platform_admin`
  (`nest-db admin grant` exits with status 1), and an administrator who is
  disabled has no effective role until re-enabled (migration
  `0016_platform_role_boundaries`).

If the claim is refused, for example because the address was not yet verified,
the sign-in itself still succeeds without the role, a `bootstrap_refused` event
records why, and a later verified sign-in can still claim.

## Manage administrators in the Console

An active platform administrator can make another User a platform administrator,
or remove the role, from **Platform > Users** in the [Console](console): find the
person by name or email, open them, and use **Make administrator** or **Remove
administrator** under **Service role**. The dialog explains what the role does and
does not cover and needs a reason, which is recorded. The page then shows the new
role and its history (who changed it, when and why) from the platform audit log.
Behind it are two routes of the [privileged management API](privileged-api).

The policy is deliberately narrower than the operator CLI:

- **Only other Users.** Nobody can change their own role through Nest; the Console
  offers no button on your own page and the server refuses
  (`self_role_change`). Another administrator, or an operator with `nest-db admin`,
  can.
- **Only active Users can be granted it.** A disabled or unknown User is refused.
  Removing a disabled User's dormant role is allowed.
- **Never the last active administrator.** A removal that would leave no active
  `platform_admin` is refused (`last_platform_admin`). Every role change through
  Nest takes the same transaction-scoped lock before it re-reads the caller's own
  role, so two administrators removing each other at the same moment end with one
  of them removed and the other refused, never with none.
- **Checked when the change is made.** The caller must be an active
  `platform_admin` with a browser session, re-read in the changing transaction:
  a stale page, a caller whose role was removed or who was disabled meanwhile,
  CLI tokens and service principals are all refused.
- **Effective from the next request.** Every privileged request reads the role
  from the database, so the change applies without a redeploy or a new sign-in.
  No session is ended: someone whose role is removed stays signed in and keeps
  their Projects, but every Platform page and administration route refuses them
  from their next request. To also end their sessions, see
  [Revoke sessions](authentication#revoke-sessions).
- **Nothing else changes.** `platform_admin` grants no Project role, HPC Platform,
  Slurm account, Provider approval, HPC identity or service principal authority,
  and granting it changes none of those. The one way for an administrator to
  take a Project role without its Owner is the audited, time-limited
  [support access](#join-a-project-as-support), and removing `platform_admin`
  ends every support grant the User holds; it changes nothing else.
- **Audited as the administrator.** Each change writes
  `platform_role_granted` or `platform_role_revoked` to `platform_audit_events`
  with the administrator as `actor_user_id`, the target, the reason, the time and
  the database role, and no operator name, together with an
  `admin.platform_role.grant` or `.revoke` entry in the security audit log.
  Authorization refusals (`browser_only`, `platform_admin_required`,
  `self_role_change`) are recorded in the security audit log with outcome
  `denied`. A `400`, `404` or `409` answer (bad reason, unknown or disabled User,
  last platform administrator) changes nothing and is not recorded. A duplicate request (granting
  to an administrator, removing from someone who isn't one) changes and records
  nothing and answers `changed: false`.

The one-time bootstrap and the recovery below are unchanged: removing every
administrator through any path never reopens the bootstrap, and `nest-db admin`
remains the way to recover when no usable administrator is left.

## See when users signed in and were last active

**Platform > Users** in the [Console](console) lists each person's **Last sign-in**,
the latest sign-in through any of their identities, or *Never* for someone who
was created (for example by an operator) but never signed in. Choosing **Last
sign-in** beside **Joined** above the list sorts the most recent first and those
who never signed in last. Opening a person shows:

- **Last sign-in** per identity: the issuer (such as `https://accounts.google.com`)
  and when it was last used. The identity's subject is never shown.
- **Last active**: the latest of their sign-ins and session use (a session
  starting or being refreshed). It is only as precise as the last session refresh,
  not a per-request time.
- **Active sessions**: each session that is neither revoked nor expired, as
  *Console* or *CLI*, with when it was created, last used and when it expires. No
  session ID, token or hash.
- **Sign-in audit entries**: their `session.created` events in the security audit
  log (`GET /api/admin/audit?event=session.created&target_user_id=<id>`).

The same fields are in the [privileged management API](privileged-api):
`last_sign_in_at` on every user, `sort=last_sign_in` on the directory, and
`identities`, `last_active_at` and `active_sessions` on `GET
/api/admin/users/<id>`. The command-line equivalent is `nest-db admin find-user`
(`last_login=`).

A Project's Owner and Admins see only a date-only *Last active* for their own
Project's members, on its Members page; members see no one's activity. See [Last
sign-in and last active](console#last-sign-in-and-last-active).

## Join a Project as support

Being a platform administrator gives you no role in a Project. When you need to help
one (look at a failed run, check its limits, reproduce a problem) and its Owner
can't add you, join it as **support**: open the Project from **Platform > All
projects** in the [Console](console) and use **Join as support**, or
`POST /api/admin/projects/<id>/support` (see [privileged API](privileged-api)).

- **Who.** An active `platform_admin` through a browser session, re-checked in the
  joining transaction. CLI tokens, service principals and other Users are refused
  (`browser_only`, `platform_admin_required`), and each refusal is recorded in the
  security audit log. You can't join a Project you are already a member of
  (`409 already_member`).
- **A reason is required.** It is kept in the platform audit log, the Project's
  Activity (its audit history) and the security audit log, and is included in the
  email to the Project's Owner and Admins.
- **Role.** `viewer` by default. `member` (which can run work charged to the
  Project's HPC allocation) and `admin` (which can also manage its members) need a
  separate explicit choice (`"elevated": true`, a checkbox in the Console), and the
  role is audited. `owner` is never granted (`owner_by_transfer_only`), support
  access can't receive an ownership transfer, and it never counts as the Owner or
  as the remaining Admin in the [deletion rules](#delete-a-user).
- **Expiry.** 24 hours by default, at most seven days (`expires_in_hours`, 1 to
  168). The database refuses a later expiry from any writer, and the expiry and
  reason can't be changed afterwards. From the moment it expires the access confers
  nothing: every authorization check compares the expiry with the database clock.
  Invitations and Invite Links you issued while it lasted can't be accepted after
  it expires, and once the grant ends for any reason, or its role drops below
  `admin`, the pending ones are revoked in the same transaction (recorded as
  `invitation.revoked` and `invite_link.revoked`), so a later grant or membership
  never revives them. Deleting the row is the job of the Controller's recovery sweep
  (`RecoverySweeper`), which runs at start and every five minutes on every
  Controller with a database, with or without the execution registry, and records
  the end. An expired grant the sweep hasn't reached yet never blocks anything:
  joining again, adding you as an ordinary member or accepting an invitation
  removes it first, recorded the same way.
- **Visible.** The Project's active Owner and Admins are emailed when email
  delivery is enabled (the message is queued in the same transaction as the grant).
  Their member list shows the grant as *Support access (expires …)*, and its
  Activity shows *Support access granted* with your reason.
- **Removal.** The Owner and Admins can remove it at any time like any other
  member, and you can leave it from the Project's page. Losing `platform_admin`,
  however it is revoked, ends every support grant you hold. Each end is recorded
  with how it ended: `expired`, `platform_role_revoked`, `left` or `removed`.
- **What lasts.** Changes you make with an `admin` support role are ordinary
  Project changes and outlive your access: a member you added or whose invitation
  was accepted while your access lasted stays a member, and a CI access request
  you made stays a request that only a platform administrator's approval turns
  into access. Choose `admin` only when you need to manage the Project.
- **Nothing else changes.** Support access is an ordinary Project membership while
  it lasts: Provider approval, Platform grants and Slurm accounts still decide
  whether you can run anything. With any support role, `viewer` included, you
  read the Project's runs' worker logs and environment build logs, as a Platform
  administrator with any Project role does, but not another member's output
  unless the role is `admin` (see
  [Who sees what](console-executions#who-sees-what)).

## Delete a user

An active platform administrator can offboard another User from **Platform > Users**.
Open the person, then choose **Delete user…** at the foot of their page. The
confirmation reads the current impact before anything changes:

- their active sessions
- the Projects and Organizations they belong to
- work they have in flight
- pending invitations they sent, which deletion revokes
- HPC bindings

It lists what deletion changes and what it keeps, and stays disabled while
anything blocks it. A blocked confirmation names the Projects and Organizations
concerned. Transfer those roles first, then delete. To confirm, you type the person's email address (their name
if they have none, otherwise their ID; case does not matter) and give a reason,
which starts empty. Deletion is final.

Deletion is final and keeps history. The person is signed out everywhere and can
never sign in again with the same Google account. That account still resolves to
the deleted User, so no new account is created for it. They lose every Project,
Organization and platform role, and their new work is refused. Work already
running is not cancelled. Every invitation they sent that is still pending, and
every live invite link they created, is revoked. Their memberships, executions,
past invitations, accounting and audit records stay as records. Deleted users are hidden from the directory and
the people pickers, and listed under **Deleted** on the Users page.

The rules:

- **Never yourself**, and never the last active administrator.
- **Never a required Owner or admin.** Someone who owns a live Project can't be
  deleted until its ownership is transferred (`project_owner`). An Admin of a live
  Project can't be deleted when no other active Owner or Admin would remain there,
  which happens when its Owner is disabled (`last_project_admin`). The same
  applies to the only active `org_admin` of an Organization (`last_org_admin`).
  Nest never deletes or transfers a Project on its own, and the delete flow has no
  transfer step. Only the Project's current Owner can transfer it, so a disabled
  Owner has to be re-enabled to do that first. No platform-admin transfer path
  exists yet.
- **Serialized with role changes.** A deletion takes the same lock as role
  changes and re-reads your own role in its transaction.
- **Audited.** `user.deleted` is recorded with you as actor and your reason,
  `platform_role_revoked` for any role it ended, and `invitation.revoked` or
  `invite_link.revoked` for each invitation it revoked.

A deleted User can't be restored. Nest never erases personal data on its own,
after a retention period or otherwise. The [privileged management
API](privileged-api#delete-a-user) lists every refusal.

### Erase a deleted user's personal data

Erasing personal data is a manual operator step. Use it when a deleted person
asks for it, after the User is deleted. Use the same database credentials as
`nest-db`.

1. Find the User's ID, and check that it shows `status=deleted`:

   ```console
   $ nest-db admin find-user --email person@example.com
   ```

   Stop if the status is anything else: delete the User first.

2. Open a SQL shell on the Nest database with the ID set once, so it can't be
   mistyped between statements:

   ```console
   $ psql "$NEST_DATABASE_URL" -v ON_ERROR_STOP=1 -v uid=<user-id>
   ```

   For the Docker-managed database ([Store Controller records in
   PostgreSQL](database)), run `docker compose --profile local-db exec postgres
   psql -U nest -v ON_ERROR_STOP=1 -v uid=<user-id>` instead.

3. Erase, checking each row count before you commit:

   ```sql
   BEGIN;
   SELECT status, display_name, email FROM users WHERE id = :'uid';
   -- Expect one row with status 'deleted'. Otherwise: ROLLBACK;
   UPDATE users SET display_name = NULL, email = NULL, updated_at = now()
       WHERE id = :'uid' AND status = 'deleted';
   -- Expect UPDATE 1. On UPDATE 0: ROLLBACK; nothing was erased.
   UPDATE user_identities SET email = NULL, email_verified = false
       WHERE user_id = :'uid'
       AND EXISTS (SELECT 1 FROM users WHERE id = :'uid' AND status = 'deleted');
   -- Expect one row per identity they signed in with.
   COMMIT;
   ```

4. Check the result. Every address should be empty:

   ```sql
   SELECT u.display_name, u.email, i.email AS identity_email
       FROM users u LEFT JOIN user_identities i ON i.user_id = u.id
       WHERE u.id = :'uid';
   ```

This clears the name and the email addresses Nest shows for them. It keeps:

- The User row, its ID and the identity's issuer and subject. Their Google account
  still resolves to the deleted User, so sign-in stays refused and never creates a
  new account.
- Audit records. These reference Users by ID only and hold no email address. The
  bootstrap entry also names the claiming identity's issuer and subject.
- The address on invitations sent *to* them, and the recipient of invitation
  emails in the outbox. The schema keeps both immutable, and this step does not
  change them.

The database writes no audit record for this step. Record the request, who ran
it, and when in your own change log.

## Recover platform administration

Use this when no usable administrator is left: the only administrator left the
team, lost their Google account or was disabled, or the wrong person holds the
role. Recovery uses `nest-db admin` on a host that has the Controller's database
settings. It does not reopen the bootstrap and does not use
`NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL`.

**Authentication.** `nest-db admin` authenticates as the PostgreSQL role in
`NEST_DATABASE_URL` (with `NEST_DATABASE_PASSWORD_FILE`, TLS client certificates
and the other `NEST_DATABASE_*` settings, exactly as the Controller does). Anyone
who can run it can already change every table, so restrict those credentials to
the operators who may recover administration. Every change records the
PostgreSQL role (`database_role`, set by the server and not by Nest) together
with the operator name and reason you give. The operator name is self-declared;
the database role is the authenticated part. Give each operator their own
database role if you need to tell operators apart.

1. Make sure the schema is current. `nest-db admin` refuses to run otherwise:

   ```bash
   nest-db verify
   ```

2. Inspect the current state:

   ```bash
   nest-db admin status
   nest-db admin audit --limit 20
   ```

3. Ask the new administrator to sign in to Nest once, so that they have a User,
   then find their User ID. Matching ignores case. Check that the identity is the
   one you expect (`issuer`, `subject`) and that `email_verified=True`, because
   an address alone never identifies a User:

   ```bash
   nest-db admin find-user --email new.admin@example.com
   # 5f1e… status=active issuer=https://accounts.google.com subject=1034… email_verified=True last_login=…
   ```

4. Grant the role, naming yourself and the reason:

   ```bash
   nest-db admin grant --user-id 5f1e… --operator "alice (ops)" \
       --reason "Only admin account disabled; ticket OPS-123"
   ```

5. Revoke the role from any account that should no longer hold it:

   ```bash
   nest-db admin revoke --user-id 0b6c… --operator "alice (ops)" \
       --reason "Account compromised; ticket OPS-123"
   ```

   To end that User's existing sessions as well, run
   `nest-db sessions revoke --user-id 0b6c…`, or disable the User (for example
   with [`db.IdentityStore.set_user_status`]), which also revokes all of their
   sessions. See [Revoke sessions](authentication#revoke-sessions).

6. Confirm with `nest-db admin status` and `nest-db admin audit`.

`grant` and `revoke` exit with status 1 when nothing changed (the User already had,
or did not have, the role, or does not exist), 2 for invalid arguments, and 3 when
the database is unreachable.

## Audit log

`platform_audit_events` is append-only: the database rejects every update, delete
and truncate. It records:

| Event | When |
| --- | --- |
| `bootstrap_completed` | The bootstrap row was written. `details.method` says how; for `google_first_login`, `details.issuer` and `details.subject` name the claiming identity. |
| `bootstrap_refused` | An identity with the configured address could not claim. `details.outcome` is `email_not_verified`, `not_google`, `user_not_active` or `already_completed`. Ordinary sign-ins, and the first administrator signing in again, are not recorded. |
| `platform_role_granted`, `platform_role_revoked` | Any change to `platform_role_assignments`, however it was made, including plain SQL and the cascade when a User row is deleted. |
| `support_access_granted` | An administrator joined a Project as [support](#join-a-project-as-support). `target_user_id` is the administrator, `reason` their reason; `details` holds `project_id`, `role` and `expires_at`. |
| `support_access_role_changed` | A support grant's role changed. `details` holds `project_id`, `old_role`, `role` and `expires_at`. |
| `support_access_ended` | A support grant was removed. `details.ended` is `expired` (past its expiry), `platform_role_revoked` (the holder lost `platform_admin`), `left` (the administrator) or `removed` (anyone else). |

Each entry has `target_user_id`, `actor_user_id` (an administrator acting through
Nest, such as in the Console), `actor_operator` (from `nest-db admin` only),
`reason`, and `database_role`.
User IDs are kept even after the User is deleted. No email address is stored in
the log. Read it with `nest-db admin audit [--user-id UUID] [--limit N]`,
[`db.audit_events`], or for one User in the Console's user page
(`GET /api/admin/users/<id>/role-events`).

## Integrate the bootstrap with sign-in

The Controller's Google sign-in ([`auth.GoogleSignIn`]) already calls
[`db.PlatformAdminBootstrap.claim`] on every successful sign-in, in the same
transaction as the sign-in and its session. A different sign-in flow can do the
same:

```python
from nest.db import BootstrapOutcome, IdentityStore, PlatformAdminBootstrap

identities = IdentityStore(database)
bootstrap = PlatformAdminBootstrap(database, config.bootstrap_admin_email)

with database.connection() as conn:
    user, identity, created = identities.sign_in(
        issuer=claims["iss"],
        subject=claims["sub"],
        email=claims["email"],
        email_verified=claims["email_verified"],
        conn=conn,
    )
    if bootstrap.claim(identity, conn=conn) is BootstrapOutcome.CLAIMED:
        ...  # user is now the first platform_admin
```

Pass only claims from an ID token whose signature, issuer, audience and expiry
you have verified.
