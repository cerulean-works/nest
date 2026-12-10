# Bootstrap and recover platform administration

This page is for operators of a Nest deployment. It covers creating the first
platform administrator, managing and deleting Users as an administrator, and
recovering administration when no usable administrator is left.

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
  and granting or removing it changes none of those.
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

## Delete a user

An active platform administrator can offboard another User from **Platform > Users**.
Open the person, then choose **Delete user…** at the foot of their page. The
confirmation reads the current impact before anything changes:

- their active sessions
- the Projects and Organizations they belong to
- work they have in flight
- pending invitations and HPC bindings

It lists what deletion changes and what it keeps, and stays disabled while
anything blocks it. To confirm, you type the person's email address (their name
if they have none, otherwise their ID; case does not matter) and give a reason,
which starts empty. Deletion is final.

Deletion is final and keeps history. The person is signed out everywhere and can
never sign in again with the same Google account. That account still resolves to
the deleted User, so no new account is created for it. They lose every Project,
Organization and platform role, and their new work is refused. Work already
running is not cancelled. Pending invitations and usable invite links they sent
are revoked. Their memberships, executions, accounting and audit records stay as
records. Deleted users are hidden from the directory and
the people pickers, and listed under **Deleted** on the Users page.

The rules:

- **Never yourself**, and never the last active administrator.
- **Never a required Owner or the last admin.** Someone who owns a live Project
  can't be deleted until its ownership is transferred (`project_owner`). The same
  applies to an Admin of a live Project with no other active Owner or Admin
  (`last_project_admin`), and to the only active `org_admin` of an Organization
  (`last_org_admin`). The confirmation names each one: transfer the role or add
  another admin there first. Nest never deletes or transfers a Project on its
  own. Only the Project's current Owner can transfer it, so a disabled Owner has
  to be re-enabled to do that first. No platform-admin transfer path exists, and
  the delete flow offers none.
- **Invitations they sent are revoked.** Every pending email invitation and
  usable invite link they issued is revoked in the same transaction. Memberships
  already granted through them stay.
- **Serialized with role changes.** A deletion takes the same lock as role
  changes and re-reads your own role in its transaction.
- **Audited.** `user.deleted` is recorded with you as actor and your reason,
  `invitation.revoked` or `invite_link.revoked` for each invitation it revoked,
  and `platform_role_revoked` for any role it ended.

A deleted User can't be restored, and Nest erases nothing on its own or after a
retention period. Erasing personal data is a manual operator step: see [Erase a
deleted user's personal data](#erase-a-deleted-users-personal-data). The
[privileged management API](privileged-api#delete-a-user) lists every refusal.

## Erase a deleted user's personal data

Run this only for a User who is already deleted, when your policy requires their
personal data to be removed (for example, an erasure request). Nest keeps the
User ID and every record that refers to it. Audit records, memberships,
executions and accounting refer to the User by ID only, so they stay intact and
the hash-chained audit log still verifies. The step clears the name and email
addresses Nest stored for that ID.

It needs the same database access as [Recover platform
administration](#recover-platform-administration) (the role in
`NEST_DATABASE_URL`), and is not available from the Console or the API.

1. Make sure the schema is current, then confirm the target is the User you
   expect and that `status=deleted`:

   ```bash
   nest-db verify
   nest-db admin find-user --email former.member@example.com
   # 0b6c… status=deleted issuer=https://accounts.google.com subject=1034… email_verified=True last_login=…
   ```

2. Clear the stored name and addresses in one transaction, connected with the
   same credentials (for example `psql "$NEST_DATABASE_URL"`). The `status =
   'deleted'` condition makes it do nothing for any other User:

   ```sql
   BEGIN;
   UPDATE users SET display_name = NULL, email = NULL, updated_at = now()
    WHERE id = '0b6c…' AND status = 'deleted';
   UPDATE user_identities SET email = NULL, email_verified = false
    WHERE user_id = '0b6c…'
      AND EXISTS (SELECT 1 FROM users WHERE id = '0b6c…' AND status = 'deleted');
   COMMIT;
   ```

   Keep the `user_identities` rows: their issuer and subject are what keep the
   same Google account refused at sign-in instead of creating a new User.

3. Check the result and the audit chain:

   ```bash
   nest-db admin find-user --email former.member@example.com   # no longer listed
   nest-db audit verify
   ```

Record the erasure (operator, reason, ticket) in your own change log: this step
writes no audit record of its own. It does not touch:

- email invitations addressed to their former address, whose address column is
  immutable, and `email_outbox` rows, which keep the recipient address
- HPC account bindings, which keep the UNIX account name for history
- audit records, which hold IDs, never the address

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
