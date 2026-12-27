# Use the privileged management API

**This page is for platform administrators and Console developers.** The
privileged management API lets an active `platform_admin` run the routine
onboarding steps through Nest instead of with database credentials: find Users,
create Projects with an explicit Owner, grant Platforms, link Slurm accounts,
approve Projects for a Provider, grant or remove another User's `platform_admin`
role, and read the audit log. It is the backend for the Console's **Platform** pages
(see [Console](console)).

It is served by the Controller's auth listener under `/api/admin`, next to the
Projects API (see [Share Projects and manage roles](projects)).

## Who may call it

Every route is deny by default. A request is served only when all of these hold:

- it carries a **browser** session cookie. CLI sessions are refused with
  `403 {"error": "forbidden", "reason": "browser_only"}`, whatever their scopes;
- the User is an **active `platform_admin`** now. The role is read from the
  database on every request, in the same transaction as the change and
  share-locked, so a revoked or disabled administrator is refused from the next
  request on, and a revocation racing a change either waits for it or refuses it
  (`403 ... "reason": "platform_admin_required"`);
- a `POST` passes the same-origin (CSRF) check of the Projects API: an `Origin`
  equal to the Nest origin, `Sec-Fetch-Site: same-origin` when sent, and
  `Content-Type: application/json` (`403 {"error": "cross_origin"}` and `415`
  otherwise);
- a change names a `reason` of 1 to 1000 characters (`400` otherwise), except that
  editing a stored runtime settings section may omit it while importing requires
  one.

Without a session, every route answers `401`. Authorization refusals (for example
`browser_only` or `platform_admin_required`) are recorded in the
[security audit log](audit-log) with the actor, the action (such as
`admin.provider.approve`) and the reason. Validation and state refusals (`400`,
`404`, `409`) change nothing and are not recorded there, except runtime settings
writes, whose refusals are recorded as `admin.settings.import` or
`admin.settings.update` with outcome `denied`; the `cross_origin` refusal of the
two settings write routes is recorded the same way, without the request values.

`platform_admin` still grants no Project role, Platform, Slurm account, Provider
approval or HPC identity. Creating a Project for someone else does not make the
administrator a member, and nothing here runs a job.

## Routes

Listings take `limit` (1 to 200, default 50) and return `next_after`, the cursor
to pass as `after` for the next page, or `null` on the last one. No response
contains a token, session, identity subject, login-node host, host key or HPC
credential.

| Method | Route | Body or query | Answer |
| --- | --- | --- | --- |
| `GET` | `/api/admin/users` | `limit`, `after`, `email` (exact, any case), `q` (part of a name or address), `deleted=true` (deleted Users only), `sort` (`joined`, the default, oldest first; `last_sign_in`, latest sign-in first and never-signed-in last) | `{"users": [...], "next_after"}`; deleted Users are left out unless `deleted=true`. Each User has `last_sign_in_at` (`null`: never) |
| `GET` | `/api/admin/users/<user-id>` | | One User, deleted ones included, with `identities` (`issuer`, `created_at`, `last_login_at`), `last_active_at` and `active_sessions` (`kind`, `created_at`, `last_used_at`, `expires_at`; neither revoked nor expired). No subject, session ID, token or hash (see [See when users signed in](platform-admin#see-when-users-signed-in-and-were-last-active)) |
| `GET` | `/api/admin/users/<user-id>/projects` | | `{"memberships": [{"project", "role", "created_at"}]}`, live Projects only |
| `POST` | `/api/admin/users/<user-id>/platform-admin/grant`, `/revoke` | `reason` | `{"changed": bool, "user"}` (see [Manage platform administrators](#manage-platform-administrators)) |
| `GET` | `/api/admin/users/<user-id>/role-events` | `limit` | `{"events": [...]}`, their platform role history, newest first |
| `GET` | `/api/admin/users/<user-id>/deletion-impact` | | What deleting them would affect, and `blockers` (see [Delete a User](#delete-a-user)) |
| `POST` | `/api/admin/users/<user-id>/delete` | `reason` | `{"changed": bool, "revoked_sessions": int, "user"}` |
| `GET` | `/api/admin/projects` | `limit`, `after`, `include_deleted=true`, `q` (part of the name, or the start of the ID) | `{"projects": [...], "next_after"}`, each with `owner`, `member_count` and `readiness` |
| `POST` | `/api/admin/projects` | `name`, `owner_user_id` (default: you), `organization_id`, `reason` | `201` the Project |
| `GET` | `/api/admin/projects/<id>/access` | | `{"project", "members", "platforms", "accounts", "provider_approvals", "policy", "readiness"}` |
| `POST` | `/api/admin/projects/<id>/platforms/grant`, `/revoke` | `platform` (slug or ID), `reason` | `{"changed": bool}` |
| `POST` | `/api/admin/projects/<id>/accounts/link` | `platform`, `account`, `modes` (`["A"]`), `default`, `reason` | The link |
| `POST` | `/api/admin/projects/<id>/accounts/unlink` | `platform`, `account`, `reason` | `{"changed": true}` |
| `GET` | `/api/admin/platforms` | | Every Platform, including disabled ones |
| `GET` | `/api/admin/platforms/<platform>/accounts` | | Its registered Slurm accounts |
| `GET` | `/api/admin/platforms/<platform>/storage` | | Its run storage health, counts only: `archive` (`pending`, `archived`, `failed`, `refused`), `sweep` (`swept`, `refused`), `input_deletion` (`deleted`, `missing`, `refused`) and `disk` (`level`, `used_percent`, `checked_at`; `null` before the first check). See [Scratch maintenance](console-executions#for-operators-scratch-maintenance) |
| `GET` | `/api/admin/platforms/<platform>/interconnect` | `limit` (1 to 100, default 50) | The Platform's newest interconnect preflight results: `{"results": [{"attempt_id", "execution_id", "project_id", "project_name", "attempt", "status", "reason_code", "node_count", "recorded_at"}]}`. `status` is `PASS`, `WARN`, `UNSUPPORTED`, `INCONCLUSIVE` or `SKIPPED`; the `reason_code` key holds the closed reason code (such as `all_passed`, `ecc_uncorrected` or `skipped_cpu_only`), or `null` when there is none — the same field name, meaning and constant-phrase fallback (through an older stored report's phrase) as the execution detail API's `reason_code`; the Console localizes it by code; `node_count` is the number of nodes checked (1 for a single-node call, 0 when `SKIPPED`); `recorded_at` is the Controller's collection time in UTC ISO 8601, never the worker's timestamp, and the report is a troubleshooting hint, not evidence; `attempt_id` is the attempt's numeric registry ID as a decimal string (the `execution_attempts` identity is a `bigint`, not a UUID), never a UUID. Unknown Platform: `404`; invalid `limit`: `400`. Authorization refusals are recorded under `admin.platform.interconnect`. See [Interconnect preflight](multinode#interconnect-preflight) and [Platform status](console#platform-status) |
| `GET` | `/api/admin/provider-approvals` | `provider`, `project_id`, `status`, `limit`, `after` | `{"provider_approvals": [...], "next_after"}` |
| `POST` | `/api/admin/provider-approvals/approve`, `/revoke` | `provider`, `project_id`, `reason` | `{"changed": bool, "policy"}` |
| `GET` | `/api/admin/provider-policy` | | `{"source", "provider", "approvals_effective"}` |
| `GET` | `/api/admin/settings` | | Runtime settings: `{"database", "stale", "sections", "replicas", ...}`, each section with its `owner` (`bootstrap` or `database`), whether this Controller `applied` the stored version, the stored version, `valid`, `problems` and `fields` (`key`, `env`, `source` and `value` in force, `stored`, `safety`, `drifted`); each replica with its lease and drift reports (see [Runtime settings](console#runtime-settings)). Until the Controller's first successful stored read, `/api/connect` answers `503 config_unavailable` and env/file values are not served for the section |
| `POST` | `/api/admin/settings/import` | `reason` (required), `scope` (`deployment`, the default), `section` (`console`, the default) | `{"changed": true, "scope", "section", "version", ...settings view}`; `409 version_conflict` when already stored or when a concurrent write wins a unique/sequence race, `400 invalid_settings` with value-free `problems` (see [Runtime settings](database#runtime-settings)); importing fences every earlier Controller release, so take a backup first and note that going back means restoring it |
| `POST` | `/api/admin/settings/console` | `document` (the four `console.*` runtime fields), `expected_version`, `reason` (optional) | `{"changed": true, "scope", "section", "version", ...settings view}`; `409 version_conflict` with `current_version` (also when a concurrent write wins a unique/sequence race), `409 not_imported`, `400 invalid_settings` with value-free `problems` (see [Runtime settings](database#runtime-settings)) |
| `GET` | `/api/admin/audit` | `limit`, `before`, `event`, `project_id`, `actor_user_id`, `target_user_id` | `{"events": [...], "next_after"}` (newest first; pass `next_after` as `before`) |
| `GET` | `/api/admin/email` | | `{"enabled", "provider", "sender", "tls_mode", "authenticated", "custom_ca", "max_attempts", "public_url", "limits"}` |
| `GET` | `/api/admin/email/tests` | | `{"tests": [...]}`: the last 20 test messages of the past 30 days, newest first |
| `POST` | `/api/admin/email/tests` | `recipient` (one address), `request_id` (a UUID per deliberate send) | `201` the queued test message; `200` with `"replayed": true` for a retried `request_id` |
| `GET` | `/api/admin/email/tests/<id>` | | One test message |
| `GET` | `/api/admin/ci-access` | `status` (`pending` by default, a status, or `all`), `limit` (1 to 200, default 50) | `{"enabled", "missing", "requests"}`: CI access requests across Projects, with Project and Platform names (see [Approve CI access requests](ci-access-approval)) |
| `GET` | `/api/admin/ci-access/<id>` | | One CI access request |
| `POST` | `/api/admin/ci-access/<id>/approve`, `/reject`, `/revoke` | `reason` | The request; approval creates its service principal, trust policy and grant in one transaction. `409 ci_access_disabled`, `409 request_state` |
| `GET` | `/api/admin/limits` | | `{"limit_names", "max_values", "admission_policy", "platforms", "ceilings", "deployment", "projects"}`: every Platform's ceilings and the Projects that set limits of their own (see [Project usage limits and Platform ceilings](admission-limits#project-usage-limits-and-platform-ceilings)) |
| `POST` | `/api/admin/platforms/<platform>/ceilings` | `limit`, `value` (`null` clears), `expected_version` (`0` when none was set), `reason` | `{"changed": bool, ...}` the ceilings view; `409 version_conflict` with `current_version` |
| `GET` | `/api/admin/projects/<id>/limits` | | A Project's limits, as its members see them on *Usage limits* (`role` is `null`) |
| `POST` | `/api/admin/projects/<id>/limits` | `platform` (slug, ID or `null` for every Platform), `limit`, `value` (`null` clears), `expected_version`, `reason` | `{"changed": bool, ...}`; an override, still within the Platform's ceiling (`409 above_platform_ceiling`). The value it sets is locked (`"locked": true`): the Project's Owners and Admins get `409 locked_by_platform_override` until a platform administrator clears it here |

A test message has `id`, `request_id`, `requested_by` (`id`, `name`),
`recipient_hint` (masked, such as `a•••@example.org`), `status` (`pending`,
`sending`, `sent` meaning accepted by the SMTP server, or `failed`), `attempts`,
`max_attempts`, `last_error` (error class and SMTP code only), `last_error_kind`,
`created_at`, `updated_at`, `next_attempt_at` and `sent_at`. Sending answers
`409 email_disabled` when email delivery is off, `409 request_id_reused` when the
request ID was used for another address or its message was deleted after 30 days,
and `429 rate_limited` with `limit` and
`retry_after` at a limit. Any field other than `recipient` and `request_id` is
refused, after the caller is authorized. No body, SMTP host, port, username,
password or server reply is ever returned. See [Send a test email from the Console](email#send-a-test-email-from-the-console).

A User in the directory has only `id`, `display_name`, `email` (the last verified
address, informational: an address never identifies a User by itself), `status`,
`created_at`, `disabled_at` and `platform_roles`.

`q` finds without an ID, ignoring case: Users whose name or address contains it,
Projects whose name contains it or whose ID starts with it. `%` and `_` match
themselves. A User search needs at least two characters other than spaces and a
Project search at least one (`400 invalid_request`); an empty `q` filters nothing.
Paging and order are unchanged.

Each listed Project and a Project's `access` also carry:

- `owner`: `{"id", "display_name", "email"}`, or `null`;
- `member_count` (in the listing);
- `members` (in `access`): `[{"user_id", "display_name", "email", "role",
  "created_at"}]`, the Owner first;
- `readiness`: `{"evaluated": bool, "missing": [...]}`, what the Project still
  needs before its members may run work on this Controller: `provider` (no
  effective Provider approval), `platform` (the Controller's Platform is not active
  or not granted) and `account` (no default Slurm account). It is decided by the
  Controller's own checks ([`authz.ExecutionAccess.project_readiness`]), the
  Project-level part of the eligibility the SDK and the *Connect* page use, with
  the same Provider policy (database approvals or the environment allow-list, and
  recorded revocations). The Platform check asks only whether the Project is
  granted the served Platform, without the member check a User's eligibility adds,
  since the administrator asking is usually not a member. `evaluated` is `false`,
  with nothing missing, where this listener has no execution access to ask or the
  Controller serves no Platform.

`GET /api/admin/users/<user-id>/projects` answers `404 user_not_found` for an
unknown User. `target_user_id` on the audit log selects the events about a User
(a membership added or a role granted), where `actor_user_id` selects those they
made.

Errors use the Projects API's shapes: `404 not_found`, `404 user_not_found` (the
Owner is missing or disabled), `404 account_not_found`, `409 platform_not_granted`
(link an account only after granting its Platform), `409 account_rule`, and `400
invalid_request`.

Every Provider approval answer (`provider-approvals` list, `approve`, `revoke`,
and a Project's `access`) carries `policy`, which `GET /api/admin/provider-policy`
also returns: `{"source": "database" | "environment" | "unknown", "provider",
"approvals_effective"}` for the Controller serving the request. With
`environment`, an approval made here is recorded but grants nothing until the
cutover (`approvals_effective: false`); a revocation refuses new submissions in
either mode, and a revocation of a Project with no approval record yet is kept as
a tombstone that later imports respect. With several Controllers, the answer is
the serving Controller's: keep them on the same setting.

`provider` is the Provider key a Controller records with each decision: its
default Platform Profile ID (`default` for the `NEST_SLURM_*` form, otherwise the
`NEST_PLATFORMS` ID), or `local`. An approval applies only to Controllers with
`NEST_PROVIDER_APPROVALS=database` (see
[Onboard a Project](project-onboarding#1-approve-the-project-for-the-provider)).

## Manage platform administrators

`POST /api/admin/users/<user-id>/platform-admin/grant` makes another active User a
`platform_admin`; `/revoke` removes the role. Both take `{"reason": "..."}` and
answer `200 {"changed": bool, "user": {...}}`, the User as stored after the change,
read in the same transaction. A duplicate request (granting to an administrator,
or removing from someone who isn't one) answers `changed: false` and writes and
records nothing, so retrying is safe.

On top of the checks every route makes, the server, in the changing transaction:

1. takes a transaction-scoped advisory lock that every role change through Nest
   takes, so they run one at a time;
2. re-reads the caller's own role (`403 platform_admin_required`), so a caller
   whose role was removed, or who was disabled, while their request waited is
   refused, and two administrators removing each other at once end with exactly
   one of them removed;
3. refuses a change to the caller's own role (`403 forbidden`, `reason`
   `self_role_change`): recover your own role with `nest-db admin` or ask another
   administrator;
4. refuses an unknown User (`404 user_not_found`) and a grant to a disabled User
   (`409 user_not_active`; the database refuses it too, migration 0016); removing
   a disabled User's dormant role is allowed;
5. refuses a removal that would leave no active `platform_admin`
   (`409 last_platform_admin`), with every active administrator's assignment
   locked until commit.

The role takes effect at the User's next request: no session is created or
ended. It grants or removes no Project role, Platform, Slurm account, Provider
approval, HPC identity or service principal authority. Each change is recorded in
`platform_audit_events` (`platform_role_granted` or `platform_role_revoked`, with
`actor_user_id` the caller, `target_user_id`, `reason`, `occurred_at` and
`database_role`, and no `actor_operator`) and in the security audit log
(`admin.platform_role.grant` or `.revoke`, `note` the reason) in the same
transaction. Authorization refusals (`browser_only`, `platform_admin_required`,
`self_role_change`) are recorded in the security audit log under the same event
names with outcome `denied`. A `400` (reason), `404 user_not_found`, `409` for a
disabled User or `409 last_platform_admin` changes nothing and is not recorded.

`GET /api/admin/users/<user-id>/role-events` returns those platform audit entries
for one User, newest first, whoever made them: each has `id`, `occurred_at`,
`event`, `role`, `target_user_id`, `actor_user_id`, `actor_operator` (set for
`nest-db admin` changes), `database_role` and `reason`.

## Delete a User

`POST /api/admin/users/<user-id>/delete` deletes another User. It takes
`{"reason": "..."}` and answers `200 {"changed": bool, "revoked_sessions": int,
"revoked_invitations": int, "user": {...}}`. Deletion is a final, audited
tombstone (migration 0024), not erasure: no deleted User can be restored, and
erasing personal data is a [manual operator
step](platform-admin#erase-a-deleted-users-personal-data). A repeated request answers `changed: false` and writes and records
nothing.

On top of the checks every route makes, the server does this in one transaction:

1. It takes the same advisory lock as every platform role change through Nest, so
   deletions and role changes run one at a time. It then re-reads the caller's own
   `platform_admin` (`403 platform_admin_required`).
2. It refuses the caller's own account (`403 forbidden`, `reason` `self_deletion`)
   and an unknown User (`404 user_not_found`).
3. It locks the target's row, then refuses with `409 deletion_blocked`:
   - `reason` `project_owner` while they own a live Project, until its ownership is
     transferred through the Project's normal flow. `ids` lists those Projects.
   - `reason` `last_project_admin` where they are an Admin of a live Project and
     no other active Owner or Admin would remain (its Owner is disabled). `ids`
     lists those Projects.
   - `reason` `last_org_admin` where no other active `org_admin` would remain in
     an Organization. `ids` lists those Organizations.

   The delete flow transfers no role. The administrator transfers it first.

   It refuses with `409 last_platform_admin` if no other active administrator
   would remain.
4. It sets `status = 'deleted'` and `deleted_at`. `disabled_at` keeps the first
   time access stopped.
5. It revokes every browser and CLI session (`revoked_reason` `user_deleted`) and
   their access tokens.
6. It ends their platform roles.
7. It revokes every pending email invitation they sent and every live invite link
   they created (`revoked_invitations`). Each is recorded as `invitation.revoked`
   or `invite_link.revoked`, with the caller as actor and the reason as `note`.

From the commit on, the User is refused everywhere because every check requires an
active User. That covers sign-in, session refresh, CLI approval, Project and
platform roles, and admission of new work. The same Google issuer and subject still
resolve to the deleted row, so sign-in is refused (`user_deleted`) and never
creates a new account. Concurrent requests behave as follows:

- **Sign-in, refresh or admission.** These share-lock the User row. One that
  committed first is revoked by the deletion. One that started later waits, then
  finds the User not active.
- **Ownership transfer or new membership.** One that committed first is seen, and
  the deletion is refused. One that started later is refused by the database
  (`memberships_not_deleted_user`).
- **A role change in a Project they belong to.** The deletion locks every live
  Project they are a member of, before and again after their User row. That is the
  same row every membership change locks. A promotion of them, or a demotion or
  removal of another Admin, that committed first is seen by `last_project_admin`.
  One that started later waits for the deletion.
- **An invitation or invite link they issue.** Creating one locks its Project and
  share-locks the issuer's row. One that committed first is revoked by the
  deletion. One that started later waits, then is refused (`issuer_not_authorized`).
- **A redemption of one of their invitations.** The deletion locks their open
  invitations and invite links before their User row, the order a redemption
  takes. One in progress finishes first; the deletion then revokes what is still
  open.

**Kept as is:**

- the User row and their identities
- Project and Organization memberships, which grant nothing now
- executions already admitted (none is cancelled, and operator reconciliation still
  works), reservations and accounting
- completed, expired and revoked invitations they sent, and spent invite links,
  as history
- HPC account bindings and every audit record

No Project is deleted or transferred. No Platform grant, Slurm account link,
Provider approval or service principal changes. A deleted User cannot be enabled,
disabled, made an administrator or given a membership again: the database refuses
it. Restoring a User is not supported, and Nest never erases personal data on its
own.

The security audit log records `user.deleted`, with the caller as actor and the
reason as `note`. Each ended role is recorded as `platform_role_revoked` in
`platform_audit_events`. Authorization refusals (`browser_only`,
`platform_admin_required`, `self_deletion`) are recorded as `admin.user.delete` with
outcome `denied`. A `400` (reason), `404 user_not_found`, `409 deletion_blocked` or
`409 last_platform_admin` changes nothing and is not recorded.

`GET /api/admin/users/<user-id>/deletion-impact` is the read the confirmation
shows. It returns:

- `user`
- `owned_projects` (`id`, `name`)
- `sole_admin_projects` (`id`, `name`): live Projects where no other active Owner
  or Admin would remain
- `sole_org_admin` (Organization IDs) and `sole_org_admin_organizations` (`id`,
  `name`)
- counts of `project_memberships`, `organization_memberships`,
  `active_executions` (an attempt in flight), `active_sessions` (every unrevoked
  session the deletion revokes, an idle one past its expiry included),
  `pending_invitations` (pending email invitations they sent, plus live invite
  links they created, which the deletion revokes) and `hpc_bindings`
- `blockers`: any of `self_deletion`, `already_deleted`, `project_owner`,
  `last_project_admin`, `last_org_admin` and `last_platform_admin`

It changes nothing. The deletion checks everything again.

## Create a Project

Only an active `platform_admin` may create Projects, through either
`POST /api/admin/projects` or the existing `POST /api/projects`, which now takes
the same optional `owner_user_id` and the same **required** `reason` (`400
invalid_request` when it is missing, blank or longer than 1000 characters, checked
by the service after the caller is authorized, so no entry point can skip it). The Project and its first Owner
membership are written in one transaction; if the Owner is not an active User,
nothing is created. The Project's audit history records `project_created` and the
Owner's `member_added` with the administrator as actor and your reason. An
ordinary signed-in User is refused with `platform_admin_required`.

The Owner then manages the Project exactly as before: invitations, roles,
transfer and deletion are unchanged and need no administrator.

## Audit

Every grant, revocation, account link and approval made here is recorded by the
database's triggers in `security_audit_events`, with `actor_user_id` (the
administrator), `note` (your reason) and `database_role`. A test email is
recorded as `admin.email.test` in the same transaction that queues it, without
the recipient address, and needs no reason. Read them with
`GET /api/admin/audit`, `nest-db audit list`, or
[`audit.AuditLog.events`].

## What stays in the operator CLI

Registering, changing or disabling Platforms and login nodes, registering or
disabling Slurm accounts, the Mode A operator default, native-default policy,
recovering `platform_admin` (your own role, or when no usable administrator is
left), session revocation and Execution Registry
reconciliation stay with `nest-db` and database credentials (see
[Register HPC Platforms and login nodes](platforms),
[Map Slurm accounts to Projects](slurm-accounts) and
[Bootstrap and recover platform administration](platform-admin)). The database
enforces this too: an administrator acting through Nest may change only Platform
grants, Project account links and Provider approvals among the operator-managed
tables; every other one still needs an operator name (migration
`0017_provider_project_approvals`). Platform role assignments were never
operator-only in the database; the policy above is enforced by the service.

## Compatibility

- `POST /api/projects` keeps its answer, and its request now also needs a
  `reason`. `role` is present in the answer only when you are the Owner.
- Existing Projects, memberships, invitations and Invite Links are untouched.
- The routes are additive: clients of the Projects, Platforms, Organizations and
  invitations APIs need no change.
