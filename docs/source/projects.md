# Share Projects and manage roles

A Nest Project is the unit of collaboration and authorization. Whoever creates a
Project is its Owner; the Owner and Admins add other Users with a role, and each
User can belong to any number of Projects. A Project's ID is a generated UUID that
never changes, whoever owns it and whatever it is called, and it is independent of
any Slurm or Provider account.

Every permission is decided on the Controller by one deny-by-default policy,
[`authz.decide`], enforced by [`authz.ProjectService`] and [`authz.Authorizer`]
([reference](api/authz)). Clients, including the
[Management Console](console), never decide permissions: hiding a button changes
nothing on the server.

## Roles

Each member has exactly one of four fixed roles, and every Project has exactly one
Owner.

| Action | Owner | Admin | Member | Viewer |
| --- | --- | --- | --- | --- |
| See the Project, its members, Runs and ordinary artifacts | yes | yes | yes | yes |
| Change settings (the name), read the audit history | yes | yes | no | no |
| See each member's email address (Console and API, browser sessions only) | yes | yes | no | no |
| Invite or add an `admin`, `member` or `viewer` | yes | yes | no | no |
| List, resend and revoke invitations and Invite Links | yes | yes | no | no |
| Change a non-Owner member's role among those three | yes | yes | no | no |
| Remove a non-Owner member | yes | yes | no | no |
| Leave the Project | no, transfer first | yes | yes | yes |
| Transfer ownership, delete the Project | yes | no | no | no |
| Submit a Run, if the Provider permits it | yes | yes | yes | no |
| Cancel one's own Run, if the Provider permits it | yes | yes | yes | no |
| Read sensitive artifacts, such as an execution's result and log | yes | yes | of own Runs | no |
| See the eligible HPC Platforms and the default Platform | yes | yes | yes | yes |
| Choose the default among eligible Platforms | yes | yes | no | no |

- **Another member's Run.** Every role sees every Run of the Project: its state,
  error kind, timeline, resources, Slurm accounting and function name, alike in the CLI
  (`nest execution status`), the Console and the API. Its output (what the
  function wrote to stdout and stderr), its result and its free-form text (error
  messages, a failed environment build's failure reason and last log lines) are
  sensitive artifacts: only its submitter and the
  Project's Owner and Admins read them. The whole worker job log and environment
  build log are also for Platform administrators only. A non-member sees none of
  the Project's Runs, refused exactly as a Run that does not exist.
- `owner` is never granted by an invitation, by adding a member or by a role change.
  It moves only when the current Owner transfers ownership, which demotes them
  (to `admin` by default) in the same transaction. An Admin therefore cannot make
  themselves Owner, and nobody can remove or demote the Owner, so a Project always
  has its one Owner.
- Deleting a Project keeps its rows, Runs and history, but nobody has a role in it
  any more and it cannot be restored. The database refuses a hard `DELETE` or
  `TRUNCATE` of `projects` from any writer, so deletion is always this audited
  soft delete.
- Everything not allowed above is refused, including any action by a User who is
  not a member, by a disabled User, or on a deleted Project.

**Platform and Organization roles grant nothing here.** A `platform_admin` manages
the Nest service and has no role in any Project they are not a member of, except
through [support access](#support-access). Being in
an Organization lets a User file new Projects under it, and grants no role in its
Projects. Which HPC Platforms a Project may use is the operator's grant; see
[Project eligibility and default Platform](platforms#project-eligibility-and-default-platform).

Project and Organization IDs are tenant keys: the database refuses to change them
(`projects_id_immutable`, `organizations_id_immutable`). Two Projects that share a
Slurm account, or an account string, stay two Projects with their own members,
Owner, Runs and permissions; see [Map Slurm accounts to Projects](slurm-accounts).

## Support access

A platform administrator who needs to help a Project can join it as **support**
without its Owner (see
[Join a Project as support](platform-admin#join-a-project-as-support)). Support
access is an ordinary membership, `viewer` unless the administrator explicitly
chose `member` or `admin`, with an expiry of at most seven days (24 hours by
default) and a required reason:

- The Owner and Admins are emailed when it is granted, and the member list shows
  it as *Support access (expires …)*. The Activity page shows *Support access
  granted*, *role changed* and *ended* entries with the reason.
- The Owner and Admins can remove it at any time like any other member's
  membership, and the administrator can leave.
- It ends by itself: from its expiry it grants nothing (invitations and Invite
  Links its holder issued can no longer be accepted), and the Controller's periodic
  sweep then removes it, recorded with the reason *Support access expired*. It also
  ends when its holder loses `platform_admin`. However it ends, or if its role drops
  below `admin`, the invitations and Invite Links it issued that are still pending
  are revoked, and a later grant doesn't bring them back.
- It is never the Owner, ownership can't be transferred to it, and it never counts
  as the remaining Owner or Admin when the platform's deletion rules ask whether
  someone else still manages the Project.

## Organizations

An Organization is an optional grouping of Projects with a generated, immutable ID.
[`authz.OrganizationService`] authorizes every Organization change on the server
with [`authz.decide_organization`]:

| Action | `org_admin` | `member` |
| --- | --- | --- |
| See the Organization and its members | yes | yes |
| File a new Project under it | yes | yes |
| Rename it, or delete it once no Project is filed under it | yes | no |
| Add an existing User, change a member's role | yes | no |
| Remove a member | yes | only themselves |

Whoever creates an Organization is its first `org_admin`, and it always keeps at
least one: the last `org_admin` cannot be demoted, removed or leave. Reads need a
browser session or a CLI session with `projects:read`; changes need a browser
session. Organization roles grant no Project role, no Platform and no HPC
authority, and an Organization with Projects filed under it, live or deleted,
cannot be deleted. Changes are recorded in the security audit log
(`organization.created`, `organization.renamed`, `organization.deleted`,
`organization.member.added`, `organization.member.role_changed` and
`organization.member.removed`).

| Route | Body | Does |
| --- | --- | --- |
| `GET /api/organizations` | | Lists your Organizations with your role |
| `POST /api/organizations` | `name` | Creates one, with you as `org_admin` |
| `GET /api/organizations/<id>` | | Describes one |
| `POST /api/organizations/<id>/rename` | `name` | Renames it |
| `POST /api/organizations/<id>/delete` | | Deletes it |
| `GET /api/organizations/<id>/members` | | Lists members, `org_admin`s first |
| `POST /api/organizations/<id>/members` | `user_id`, `role` | Adds an existing User |
| `POST /api/organizations/<id>/members/<user_id>/role` | `role` | Changes a role |
| `POST /api/organizations/<id>/members/<user_id>/remove` | | Removes a member, or leaves |

They answer like the Projects API below, and a broken Organization rule is `409
{"error": "organization_rule", "reason": "last_org_admin" | "not_empty" |
"already_member"}`.

## Provider and HPC authority

A Project role never grants HPC authority. Submitting or cancelling a Run needs both
the role above and the permission of the Run's Provider, asked through an
[`authz.ProviderAuthority`] after the role check passes. The Provider decides from
its own policy, such as whether the User has a linked Provider Account, never from
Project membership, so Project Owners and Platform Admins gain no UNIX or Slurm
access by their role. Until Provider account policy is configured, the default
[`authz.DenyAllProviders`] refuses every Run action. The Controller's gRPC
execution service uses the operator's Provider approvals instead: durable ones in
PostgreSQL ([`authz.DatabaseProviderApprovals`], `NEST_PROVIDER_APPROVALS=database`)
or the startup-only list in `NEST_PROVIDER_ALLOWED_PROJECTS`
([`authz.AllowedProjects`]); see
[Authenticated execution](security#authenticated-execution).

## File sets

A file set is a batch of files that a member sends to the file store for a Project:
the inputs of runs, or the artifacts of one run (see
[File sets: the manifest, paths and hashes](file-manifest)). [`authz.FileSetService`]
checks each act on a file set and records it in the security audit log (see
[Review the security audit log](audit-log)). Its rules follow the role, with one
addition: some acts are for the User who made the file set, however their own
role in the Project changes afterwards. The Controller serves every act of this
table but the last as a call of its protocol; see
[File set calls](api/controller#file-set-calls).

| Act on a file set | Maker of the set | Owner, Admin | Member | Viewer | Maker who is a Viewer now |
| --- | --- | --- | --- | --- | --- |
| Make a file set | yes, as a Member | yes | yes | no | no |
| See its ID, kind, state, totals and time of creation | yes | yes | yes | yes | yes |
| See its label | yes | yes | no | no | yes |
| Read the list of files, one page of the manifest at a time, once it is `ready` | yes | yes | no | no | yes |
| List the file sets of the Project (newest first, 100 at a time) | yes | yes | yes | yes | yes |
| Send a page of its manifest | yes | no | no | no | yes |
| Ask for upload links for a page the Controller accepted | yes | no | no | no | yes |
| Ask which files of an accepted page are not in the file store yet | yes | no | no | no | yes |
| Seal it, after the Controller has checked the files in the file store | yes | no | no | no | yes |
| Mark it kept, or not kept any more | yes | yes | no | no | no |
| Ask for its deletion | yes | yes | no | no | yes |
| Remove its names, with its deletion or after it | yes | yes | no | no | yes |
| Ask for download links for a page, once it is `ready` | yes | yes | no | no | yes |
| Use it in a run | not built yet (part 6 of #527) | | | | |

- **The maker.** The User who made a file set keeps the rights of the maker on
  that set when their role changes: made a Viewer since, they may still finish
  and seal an upload they started, read and download the set, ask for its
  deletion and remove its names, with the deletion or after it. They may not
  make a new file set, mark one kept, use one in a run or change how long it is
  kept. A maker who left the Project may do none of it. An Owner or an Admin has the rights of the maker
  on a set they made, and of their role on every other set.
- **The label and the list of files.** A Viewer and a Member who did not make the
  set learn that it exists and what it holds in total (how many files, bytes and
  pages), and neither its label nor the names of its files. No error tells them
  the label or who made the set.
- **A file set of artifacts.** Only a file set of inputs is made through a
  caller. The Controller makes a file set of artifacts for a run, with its pages
  and its seal (part 7 of #527); they are its own act. No member makes such a
  set, sends a page of it or seals it, not even the member recorded as its
  maker; the service refuses all three. Seeing such a set, reading it, keeping it
  and asking for its deletion work as for a set of inputs.
- **Pages, links and files.** A page of the manifest is sent as its bytes. The
  Controller checks the page and writes it to the file store before it accepts
  the page. An upload link is given only for a file of a page the Controller
  accepted, and only while the file set is `uploading`. Asking for links marks
  activity on the file set; asking which files are missing does not. A file is
  at most 64 MiB. The listing of the sets of a Project leaves out the sets that
  are `deleted`, and it shows the label only to a caller who may read the names
  of that set. If the file store cannot be reached or refuses, the caller gets
  "unavailable, try again" and nothing changes.
- **The file list and download links.** Both are given only for a file set that
  is `ready`: before the seal the Controller has not checked that every file is
  in the file store, and a set asked for deletion gives none. The file list is
  read one page of the manifest at a time, and each record holds the place of
  its file in the set, its path, its size and its SHA-256. A download link is
  signed for one file. Asking for download links is no activity on the file set.
- **The seal.** Before the file set becomes `ready`, the Controller checks every
  file against the manifest: each page read from the file store must hash to the
  page it accepted, and each file must be in the file store with the size of its
  record. A file that is missing is sent again, and the seal is asked again.
  If a file is in the file store with another size than its record, a page in
  the file store is not the page the Controller accepted or is no longer
  there, the file store holds an object the manifest does not list, it holds
  an object of the set under a key that is not a place of six digits, or the
  pages break a rule that holds over all of them together, sending again
  does not help: the error says to delete the file set and to start a new
  one, and the Controller logs a warning with the ID of the set. Each of
  those is named before the files that are missing. One check runs in a
  Controller at a time, on the thread
  that serves the call: a second caller gets "try again later" at once, and a
  seal of a large set can hold one thread of the server for a while. A seal
  asked again with the same hash and the same mark of keeping, on a file set
  that is `ready`, answers the sealed set without a second check. Another hash,
  or another mark of keeping, is refused. The same answer is given to a seal
  that was asked again while a first seal of the set was being checked: when
  the first seal has ended, the one asked again finds the set `ready` and is
  answered as sealed, with no change and no event.
- **Who is not a member** gets the answer of a file set that does not exist, for
  a former Member as for a User who never was one.
- **Sessions.** A CLI session needs `jobs:run` to make, change or read the list
  of files of a file set and to ask for upload links or for the files that are
  missing, and `projects:read` to see one or to list the sets of a Project.
  To mark a file set kept, to ask for its deletion or to remove its names, a
  CLI session needs `jobs:run`; to read the days of the Project, `jobs:run`
  or `projects:read`. A browser session needs nothing more.
- **Days of a Project.** Only Owners and Admins, in a browser session, set how
  many days the file sets of their Project stay, from 1 to 90, or clear the number
  so that the days of the deployment apply (`project.file_settings.update`). Each
  change is recorded in the audit of the Project; asking for the days the Project
  already has changes nothing and is not recorded. A lower number does not move
  the time of a file set that is sealed. A file set whose "kept" mark is taken
  away later gets its time from the days that apply then, counted from its seal,
  so it can expire at once. No call of the SDK or command of the CLI does it
  yet; `GetProjectFileDays`, a call of the protocol, only answers the days that
  apply to every member of the Project (see
  [File set calls](api/controller#file-set-calls)).

## Sessions and scopes

Changes to a Project or its members need a browser session. A CLI session (see
[Sign in from the command line](cli-login)) is limited to its scopes:
`projects:read` reads Projects and members, and `jobs:run` acts on Runs and reads
artifacts. A CLI session cannot create, change or delete Projects or memberships.

## Revocation and caching

Nest caches no permission. Every check reads the caller's membership, the User's
status and the Project's deletion from the database in one query, so removing a
member, lowering a role, disabling a User or deleting a Project is refused from
the very next API request, with the same access token. Long-lived responses, such
as an event stream, must check again before each event they send, and stop when
the check fails.

Each change locks the Project row, reads the caller's and the target member's
current roles, decides and changes in one transaction. A change that races with
the caller's own demotion or removal waits for it and is then refused.

## Audit history

Migration `0008_project_audit` records every Project creation, rename and deletion
and every membership addition, role change and removal in
`project_audit_events`, from database triggers, so changes made through
`nest-db` or plain SQL are recorded too. Each entry names the member, the old and
new roles, the acting User (or operator), the reason when one was given (set as
for [platform administration](platform-admin), and always for
[support access](#support-access)), and `support_expires_at` when the membership was
support access (migration `0040_support_access`). Entries cannot be updated, deleted or
truncated, and outlive the Users and Projects they name. Owners and Admins read
them with `GET /api/projects/<id>/audit`; operators read them with
[`db.ProjectStore.audit_history`].

## Projects API

The auth listener (see [Sign in with Google](authentication)) serves a JSON API
under `/api/projects`. Browsers authenticate with the session cookie, and their
`POST`s must be same-origin, carrying `Origin`. The CLI authenticates with
`Authorization: Bearer <access token>`. Every `POST` body is JSON
(`Content-Type: application/json`).

| Route | Body | Does |
| --- | --- | --- |
| `GET /api/projects` | | Lists your Projects with your role |
| `POST /api/projects` | `name`, `reason`, optional `owner_user_id`, `organization_id` | Creates a Project with its Owner (`platform_admin` with a browser session only; see below) |
| `GET /api/projects/<id>` | | Describes a Project |
| `POST /api/projects/<id>/rename` | `name` | Renames it |
| `POST /api/projects/<id>/delete` | | Deletes it |
| `POST /api/projects/<id>/transfer` | `user_id`, optional `previous_owner_role` | Transfers ownership |
| `GET /api/projects/<id>/members` | | Lists members, Owner first; `support_expires_at` is set for support access. For Owners and Admins through the Console, each member also has `last_active_on`: the UTC date they were last active (`null`: never), and `email` (absent for everyone else, never `null` for them; also sent to a platform administrator with live support access) |
| `POST /api/projects/<id>/members` | `role` and exactly one of `user_id`, `email` | Adds an existing User, by ID or by verified email address |
| `POST /api/projects/<id>/members/<user_id>/role` | `role` | Changes a role |
| `POST /api/projects/<id>/members/<user_id>/remove` | | Removes a member, or leaves |
| `GET /api/projects/<id>/audit?limit=&before=` | | Audit history, newest first, with `reason` and `support_expires_at` |
| `GET /api/projects/<id>/platforms` | | Eligible Platforms and the default |
| `POST /api/projects/<id>/platforms/default` | `platform` (slug, ID or `null`) | Chooses or clears the default |

```bash
curl -s -H "Authorization: Bearer $NEST_ACCESS_TOKEN" \
    https://nest.example.com/api/projects
```

Only an active `platform_admin` may create a Project. Anyone else is refused with
`403 {"error": "forbidden", "reason": "platform_admin_required"}`, and a CLI
session with `browser_only`. The Owner is `owner_user_id`, or the administrator
when it is omitted; the Project and its Owner are created in one transaction, and
an administrator who names another Owner becomes no member. The Console creates
Projects through the privileged API instead; see [Use the privileged management API](privileged-api) and
[Create a Project for a User](project-onboarding#create-a-project-for-a-user).

Errors are JSON `{"error": ...}`:

| Status | `error` | Meaning |
| --- | --- | --- |
| `401` | `unauthenticated` | No valid session |
| `403` | `forbidden`, with a `reason` | You are a member but your role or session does not allow it |
| `403` | `cross_origin` | A browser `POST` from another site, or without `Origin` |
| `404` | `not_found` | No such Project, or you are not a member: the two look the same |
| `404` | `member_not_found`, `user_not_found` | The named User is not a member, or does not exist |
| `404` | `no_account_for_email` | Adding by `email`: no single active User has that verified address (invite it instead) |
| `409` | `already_member`, `owner_rule` | The User is already a member, or the change would break the one-Owner rule |
| `400` | `invalid_request` | A malformed body or value |

Adding a member by `email` matches the one active User whose verified address it
is, ignoring case; several Users with the address, or a disabled one, count as no
account. Sending both `user_id` and `email`, or neither, is `400
invalid_request`. The role check comes first, so only the Project's Owner and
Admins learn whether an address has a Nest account, a disclosure accepted so the
Console can add members without an ID. Each lookup that matches no account is
recorded in the security audit log as `member.email_lookup` (outcome `failed`,
reason `no_account_for_email`, with the caller, the Project and the role asked
for), never with the address itself.

Email invitations and Invite Links have their own routes under
`/api/projects/<id>/invitations` and `/api/projects/<id>/invite-links`; see
[Invite people to a Project](invitations).

The gRPC execution service authorizes Project access with
[`authz.ExecutionAccess`] (see [Security](security)). If it chooses a Platform per
request, it must call [`authz.PlatformCatalog.select_platform`] like
every other interface.
