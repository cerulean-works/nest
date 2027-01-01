# Manage Projects in the browser

The Management Console is a browser page on the Controller's auth listener, at
`https://<your Nest>/console`. With it, a signed-in User can see their Projects,
connect their computer to one, and manage members, invitations and roles without
the CLI. Platform administrators also
get the privileged pages, which use the [privileged management API](privileged-api).
This page is for Console users and administrators first; the architecture,
development and deployment notes at the end are for operators and contributors.

The Console is a client of the same JSON routes as the CLI. It makes no permission
decisions: the Controller checks every request against the
[Project role matrix](projects#roles). The Console hides controls that a role can't
use, but hiding a control changes nothing on the server.

## What it supports

| Page | Route | Who | What |
| --- | --- | --- | --- |
| Sign in, account menu, sign out | `/console` | Everyone | Google sign-in; the account menu shows your name and email, the theme (Light, Dark, System), *API tokens* and sign out |
| Home | `/console#/` | Any signed-in User | The next steps that apply to you (invitations to answer, connecting your computer, what a Project you manage still needs), then your Projects with whether each can run here |
| Connect | `/console#/connect` | Any signed-in User | Copyable install, connection, sign-in and `nest projects use` commands for the Project chosen on the page |
| Your projects | `/console#/projects` | Any signed-in User | Searchable list with a role filter, your role and whether each Project can run here; platform administrators also get *New project* |
| New project | `/console#/projects/new` | `platform_admin` | A name and an Owner found by searching names and email addresses. The old address `#/admin/new` opens this page |
| Project: members | `/console#/projects/<id>` | Every role | Members by name; Owner and Admin also see each member's email address (and search by name or email, and sort by either), add members by email, change roles and remove, and see the date each member was last active; Members and Viewers see no email; non-Owners leave |
| Project: executions | `/console#/projects/<id>/executions`, `…/executions/<execution ID>` | Every role (every run's metadata); its submitter, Owner and Admins read its output; the submitter cancels | The Project's runs on this Controller's Platform with filters and pages; one run's state, attempt timeline, environment digests, log and result status; cancel your own live run (see [See your Executions in the browser](console-executions)) |
| Project: invitations | `/console#/projects/<id>/invitations` | Owner, Admin | Email invitations (invite, resend, revoke) and Invite Links (create, revoke) |
| Project: activity | `/console#/projects/<id>/activity` | Owner, Admin | Recent membership changes (Project audit) |
| Project: usage limits | `/console#/projects/<id>/limits` | Every role reads; Owner, Admin change | The Project's own limits, on every Platform and per Platform, beside the limit that applies and where it comes from, and what the Project's live work holds now; set, change and clear (see [Usage limits](#usage-limits)) |
| Project: GPU usage | `/console#/projects/<id>/usage` | Every role reads the Project's total and their own; Owner, Admin (and support access) also each member's, and export CSV | GPU-hours of Nest-submitted jobs from recorded Slurm accounting, by Platform and GPU type, with CPU-hours beside them and what isn't counted yet (see [See GPU usage](gpu-usage)) |
| Project: CI access | `/console#/projects/<id>/ci-access`, `…/ci-access/<request>` | Owner, Admin | Request CI access for a GitHub Actions workflow, withdraw or revoke it; once approved, the workflow file to copy, the runs that signed in and their Executions (see [Request CI access for a Project](ci-access)) |
| GPU usage | `/console#/usage` | Any signed-in User | Your own GPU-hours and CPU-hours, in total and per Project, beside each Project's total, for a range you pick, and *Export CSV* of your own figures in the browser; not a billing statement (see [See GPU usage](gpu-usage)) |
| API tokens | `/console#/account/api-tokens` | Any signed-in User | Your personal API tokens for the Usage API: make one (name, Projects, scopes, expiry; its value shown once), rotate, revoke, and when each was last used (see [Read GPU usage from a service](usage-api)) |
| Invitations | `/console#/invitations` | Any signed-in User | Accept or decline; join with an invitation link or Invite Link |
| Platform: All projects | `/console#/admin` | `platform_admin` | Every Project, searched on the server by name, with its Owner, member count and whether it is ready to run |
| Platform: a Project's setup | `/console#/admin/projects/<id>` | `platform_admin` | The *Ready to run* checklist, members, Platform grants, Slurm account links, Provider approvals and recent changes |
| Platform: Users | `/console#/admin/users`, `#/admin/users/<id>` | `platform_admin` | The user directory, searched by name or email, with each person's service role and last sign-in, sortable by it; a user's details, sign-ins, last activity, active sessions, API tokens, Projects and recent activity, and making another active user a platform administrator or removing the role, with its history (see [Last sign-in and last active](#last-sign-in-and-last-active)) |
| Platform: Email | `/console#/admin/email` | `platform_admin` | Whether email delivery is on and its non-secret settings; send a test email to one address and watch its delivery state ([Send a test email from the Console](email#send-a-test-email-from-the-console)) |
| Platform: Usage limits | `/console#/admin/limits` | `platform_admin` | Each Platform's ceilings, set, changed and cleared with a reason, beside this Nest's own limits; the Projects that set limits of their own |
| Platform: Usage | `/console#/admin/usage` | `platform_admin` | Every Project's and User's GPU-hours and CPU-hours, and each User × Project pair, sortable, with CSV export; each read is audited (see [See GPU usage](gpu-usage)) |
| Platform: All API tokens | `/console#/admin/api-tokens` | `platform_admin` | Everyone's API tokens, never their values, with owner, scopes, Projects, last use and expiry; revoke with a reason. A user's own are also on their page in *Users* (see [Read GPU usage from a service](usage-api)) |
| Platform: CI access | `/console#/admin/ci-access` | `platform_admin` | Requests for CI access across Projects; approve, reject or revoke with a reason (see [Approve CI access requests](ci-access-approval)) |
| Platform: Platforms | `/console#/admin/platforms`, `#/admin/platforms/<slug>` | `platform_admin` | The Platform catalog (name, slug, operator, scheduler, source, status, CPU-only and default markers) and each Platform's run storage health and recent interconnect preflight results (see [Platform status](#platform-status)) |

The sidebar lists Home, Invitations (with the number pending) and Connect, then
your Projects. The Project you are viewing opens in place with its pages. Platform
administrators also see a **+** (*New project*) on the Projects heading, shown on
hover or keyboard focus, and always on touch screens and in the phone menu, and a
*Platform* section. **Cmd+K** on a Mac (Ctrl+K elsewhere), or
*Search* at the top of the sidebar, opens a command menu that finds any page, any
of your Projects and the theme by name; for a platform administrator it also offers
*New project* and searches every Project and every person on the server as you
type. In lists, **j**
and **k** (then the arrow keys) move through the rows, **Enter** opens one and
**Escape** lets go. **[** hides and shows the sidebar. **G** then a letter jumps to
a page (**G H** Home, **G I** Invitations, **G C** Connect, **G P** your Projects),
and **?** lists every shortcut.

Names several of your Projects share are told apart by the start of their ID
(`Shared lab (3f0c1a2b)`), never by guessing. There is no global "current Project":
the *Connect* page has its own Project picker, which starts on the Project you last
opened (remembered by ID, per User, in the browser's local storage and checked
against the server's list). Choosing a Project there never changes the SDK's saved
choice: only the commands you copy and run yourself do that.

**No page asks for a user ID.** People are chosen by name or email: a Project's
Owner or Admin adds a member by their email address, and a platform administrator
picks a new Project's Owner by searching. IDs appear only where they help support,
small, with a copy button.

These are left out on purpose: renaming, transferring or deleting a Project (use
the CLI or the API), disabling or re-enabling a User (operator CLI; deleting a User is in
**Admin > Users**), changing your own
platform role (another administrator, or `nest-db admin`), and Organizations. **Budgets, quotas on GPU-hours, costs and per-user HPC
account binding** are not available in the Console: it has no navigation entry,
count or placeholder data for them. GPU-hours used are shown read-only (see
[See GPU usage](gpu-usage)). A Project's runs and their results are on its
Executions page (see [Console executions](console-executions)).

## Usage limits

*Project → Usage limits* shows one table for **All Platforms** and one for each
Platform the Project is granted (and any it was granted and still has limits on).
For each limit (GPUs, CPUs and nodes per job, wall time per job, GPUs and CPUs in
use, jobs in flight) it shows:

- **Project's limit**: the value the Project's Owners and Admins set, or *Not set*;
- **Applies**: the limit admission uses, the smallest of the Project's value, the
  Platform's ceiling and this Nest's own `NEST_LIMIT_*` setting, with where it
  comes from; *No Nest limit — Slurm decides* where none applies;
- **Platform ceiling**: on a Platform's table, the ceiling a platform
  administrator set there (*None* if none), whichever value applies;
- **In use**: for GPUs, CPUs and jobs in flight, what the Project's live
  attempts hold now (their reservations), against the limit;
- **Last changed**: when and by whom.

Owners and Admins get *Set*, *Change* and *Clear*. A Platform's value can't go
above its ceiling (the dialog says so before sending, and the server refuses it
anyway). A value a platform administrator set as an override is shown
read-only, marked *Set by a platform administrator*, with no *Change* or
*Clear*: only a platform administrator can change or clear it. Every change names the version the page read: if someone else changed
the limit meanwhile, the change is refused, the page reads the current value
again and the dialog says to check it and try again. Members and Viewers see the
same page read-only; a page whose Project you lost says it is not available, and
an ended session shows sign-in. The page says plainly that Slurm's QoS and
account limits still apply and that lowering a limit stops no running work.

Platform administrators set ceilings on *Platform → Usage limits*, with a reason
for the audit log, and see which Projects set limits of their own. Overriding a
Project's limits is in the [privileged API](privileged-api), not the Console. See
[Project usage limits and Platform ceilings](admission-limits#project-usage-limits-and-platform-ceilings).

## Runtime settings

*Platform → Runtime settings* (`GET /api/admin/settings`) shows every deployment
setting a platform admin can change at run time or will later be able to change
(#428): the Console connection settings (`console.*`) and the deployment limits
(`limits.*`). Each setting shows the value **in force** on this Controller and its
source (`File (nest.toml)`, `Environment`, `Database` or `Default`; a default shows
as *Not set*), from the same code as `nest-controller config show`.

Only a platform administrator can open the page or call its write routes; every
other caller is refused by the server whatever the Console shows. While the
`console` section comes from env or file, *Import settings* opens a dialog that
says version 1 copies the values set in the environment or file, not built-in
defaults, and requires a reason. Before the import is confirmed, the dialog warns
that importing fences every earlier Controller release: after the import, every
earlier release refuses to start on this database, going back to an earlier
release then means restoring a backup taken before the import, and a backup
should be taken first. Once stored, the section shows a *Stored vN* column, its
source is `Database`, and *Edit settings* opens a dialog for `Controller address`,
`Controller TLS`, `Hosted profile` and `Install ref`, filled from the stored
version; the reason is optional. The dialog shows the server's validation
refusals value-free, and a stale save (`version_conflict`) keeps the values
entered, reads the current version, says to check them and try again, and uses the
new version on the next save. Before import, edits are refused as `not_imported`.
Every change is audited (`settings.imported`, `settings.changed`); cross-origin
refusals of the two write routes are also audited as denied with reason
`cross_origin`, without the request values.

The Console gives each settings request 10 seconds and checks the shape of every
answer before using it. A malformed or unfinished answer shows an error notice
with *Try again* instead of a blank page; a save that times out or returns an
unreadable answer never shows success, and the page reads the current settings
again before enabling another attempt. If that refresh also fails, the page says
to reload before trying again.

A stored version is applied on the next Console render and connection request,
without a restart: each replica refreshes on `NOTIFY nest_config_changed` and on a
periodic check, so replicas converge within seconds. Environment and file values
that differ from the stored ones are ignored; a warning notice names them. An
invalid stored version is never replaced by env, file or an earlier version: the
page names its problem in a notice, shows *Invalid stored setting* instead of
values, hides the stored values, and `/api/connect` fails closed with
`config_invalid`; *Edit settings* starts empty and lets an administrator write a
valid version to repair it. Before a replica's first successful read of stored
settings it answers `/api/connect` with `503 config_unavailable` and does not use
env or file values for the section. The four `console.*` settings only change what the
Connect panel shows; they cannot enable the hosted default or approve hosted pilot
Users, and the server still refuses a hosted-session binding or an `install_ref`
newer than the running Controller.

The `limits.*` section stays read-only in this release; its stored version, if one
exists, is shown the same way. *Replicas* lists every Controller sharing the
database with its last heartbeat, Nest version and the fields it reports as
differing from the stored version. A replica whose lease expired is marked
*Stale*, and its drift as unknown.

## Last sign-in and last active

The Console shows when people signed in and were last active from what Nest
already records; nothing new is collected.

- **Last sign-in** is the latest sign-in through any of the person's identities
  (Google or another issuer). *Never* means the user exists, for example added by
  an operator, but has never signed in.
- **Last active** is the latest of their sign-ins and their session use: a session
  starting, or the Console or CLI refreshing it. It is only as precise as the last
  session refresh, not a per-request time, so someone working now can show a time
  up to one refresh interval ago.

Who sees what is decided by the server on every request:

| Who | Where | What |
| --- | --- | --- |
| Platform administrators | **Platform > Users** and a user's page | Last sign-in in the list, sortable (latest first, *Never* last); on a user's page, last sign-in per identity (issuer and time), last active, their active sessions (Console or CLI, created, last used, expires; revoked and expired ones left out) and a link to their sign-ins in the security audit log |
| A Project's Owner and Admins | The Project's **Members** page | *Last active* as a date only (UTC), and each member's *Email* address, for that Project's members only |
| A platform administrator with live support access to the Project | The Project's **Members** page | The *Email* column only, not *Last active*. A platform administrator with no role in the Project gets no Project page and no emails; support access is the way in |
| Members and Viewers | Nowhere | No activity and no email address of other people: the members API leaves out the `email` field, not just the column |

No token, session ID, hash or identity subject is shown or sent. The Members date
and email addresses are sent only to an Owner or Admin (or support access) signed in to the Console,
not to CLI sessions. Addresses are not written to logs, metrics or audit details by this page.

## Add a member by email

A Project's Owner or Admin types the person's email address and chooses a role.
If one active Nest User has that verified address, they are added at once
(`POST /api/projects/<id>/members` with `email`). If nobody has signed in with it,
the server answers `404 no_account_for_email` and the page offers to send an email
invitation instead, with the same role; the invitation link is then shown once.
This tells a Project's managers whether an address has a Nest account, a trade-off
accepted for this one action; everyone else learns nothing, because the role check
comes first.

## Connect to a Project

The *Connect* page is the onboarding path from the browser to a first remote call.
It shows, for the Project chosen on the page:

1. **Install Nest** (once per uv project), pinned to the SDK this deployment runs.
   On a Release deployment that is its release, `uv add 'cerulean-nest==<version>'`
   (`NEST_CONSOLE_INSTALL_REF`); otherwise it is `uv add 'cerulean-nest @ git+…'` at
   the commit the Controller was built
   from (`NEST_BUILD_REVISION`, recorded by the Controller image; see
   [Deploy](deploy#configuration)), which the page names. Only when the Controller
   does not know its commit does the page fall back to the development build,
   `main`, and it says so, since `main` can be newer than the Controller.
   `GET /api/connect` reports which in `install_ref` (`tag`, `revision` or `main`)
   and the commit in `build_revision`.
2. **Connect and sign in** (each new terminal): the `export` lines of the chosen
   connection profile, `uv run nest login` and `uv run nest auth status --check`.
3. **Select the Project**: `uv run nest projects use <id>` with the Project's ID
   already filled in, and `uv run nest projects current`. It is offered only for a
   Project that can run here; with exactly one such Project the SDK selects it by
   itself, which the page says. `uv run nest projects select` chooses from a list
   instead.
4. **Run a remote function**: a minimal `main.py` and
   `NEST_PROJECT_ID=<id> uv run python main.py`. The Project ID is set on that one
   command, so the example runs in the chosen Project even when another one is saved
   or `NEST_PROJECT_ID` is exported, and nothing saved or exported is changed. Outside
   this command the SDK chooses the Project as usual
   ([Choose the Project your calls run in](project-selection)).

Steps 3 and 4 are offered only when a connection profile is published and the server
reports that the chosen Project can run on this Controller. For a Project that cannot
run yet, whose eligibility could not be checked, or when you are in no Project, the
page shows only how to install and sign in and says what is missing; it never
switches to another Project for you. Running the example anyway could run it in
another of your Projects, so the page offers no command for that.

Every block has a **Copy** button (with a screen-reader announcement; where the
browser grants no clipboard access, the command is selected instead). Nothing runs
from the browser and the browser never changes local settings.

**Eligibility comes from the server.** `GET /api/connect` asks the Controller's own
execution access check ([`authz.ExecutionAccess.project_eligibility`]) for each of
your Projects, the same rules as the SDK's `ListEligibleProjects`, and reports every
unmet one: `role` (Viewers cannot run), `provider` (no effective Provider approval),
`platform` (the Controller's Platform is not granted), `account` (no default Slurm
account) or `controller` (the Controller serves no Platform). The page explains each
with the person to ask; it never names an account. Management access and compute
eligibility are separate: a Viewer can read a Project the Controller would refuse to
run in. Like the SDK's listing, the answer is advice; every call is authorized again.

**Connection profiles come from the operator** (`NEST_CONSOLE_*`, see
[Environment variables](configuration#console-connection-profiles)):

| Profile | Shown when | Settings |
| --- | --- | --- |
| Private network, *Public gateway* or *Direct (TLS)* | `NEST_CONSOLE_CONTROLLER_ADDRESS` is set; always first. *Public gateway* when it is this deployment's own gateway over TLS, such as Main's `grpc.main.nest.cerulean.works:443` | `NEST_AUTH_URL` (this Nest's origin), `NEST_CONTROLLER_ADDRESS`, `NEST_CONTROLLER_TLS`, and `NEST_HOSTED_SESSION_ADDRESS` where the SDK requires it |
| Hosted gateway, default | `NEST_CONSOLE_HOSTED_PROFILE=pilot` on the hosted sign-in origin (`https://nest.cerulean.works`, Release) only, still only to approved Users, while `HOSTED_PROFILE_DEFAULT` is on (from `v0.1.0a5`). The page says no setting is needed | None |
| Hosted gateway, *Pilot* | The same, while `HOSTED_PROFILE_DEFAULT` is off (a Controller before `v0.1.0a5`, or a rollback) | `NEST_PROFILE=hosted` |

Each profile has an `id` in `GET /api/connect`: `private` (Private network), `public-gateway`
(this deployment's own gateway over TLS, such as Main's), `direct-tls` (any other address over TLS)
and `hosted`. Before #396 the three explicit-address profiles all used `private`. Only the Console reads
the id, and it does not store it.

The private profile is listed first, but when the server offers the hosted gateway the
page starts on it; the user can still choose the private network.

With no profile for the caller, the page shows only how to install and sign in, and
offers no Project selection or run commands, which could not reach the Controller.
`GET /api/connect` then says why in `missing_profile`, and the page shows it:

| `reason` | When | The page says |
| --- | --- | --- |
| `unpublished` | No `NEST_CONSOLE_CONTROLLER_ADDRESS`, and no hosted pilot here | This Nest doesn't offer its connection settings yet. A platform administrator also gets a *For the operator* box naming the settings to set; anyone else is asked to have the operator publish them |
| `pilot_elsewhere` | `NEST_CONSOLE_HOSTED_PROFILE=pilot` on a sign-in origin other than Release's, such as Main, where the hosted profile never applies | The same, plus that the pilot setting has no effect on this Nest |
| `pilot_not_approved` | The hosted pilot is offered here, but the operator has not approved this User | Ask the operator to add you to the pilot (no operator box) |
| `pilot_unavailable` | The hosted pilot is offered here, but the database could not say whether this User is approved (nothing is offered: fail closed) | Nest couldn't check your access just now; reload in a moment (no operator box) |

Only a platform administrator is sent the settings: for anyone else,
`operator_settings` is an empty list, and the page names no variable or value.
The *For the operator* box fills in values only for the deployment's own public
gateway: on Main, `NEST_CONSOLE_CONTROLLER_ADDRESS=grpc.main.nest.cerulean.works:443`
and `NEST_CONSOLE_CONTROLLER_TLS=true`. Elsewhere, Release included, it names the
settings with placeholders, so Main is never shown Release's names, nor the reverse.

**Main must set its gateway.** Main signs in at `https://main.nest.cerulean.works`, so
the hosted pilot profile, which sends only Release's session, is never offered there
whatever `NEST_CONSOLE_HOSTED_PROFILE` says. Until Main's operator sets
`NEST_CONSOLE_CONTROLLER_ADDRESS=grpc.main.nest.cerulean.works:443` and
`NEST_CONSOLE_CONTROLLER_TLS=true` and redeploys, Main's Connect page offers no step 3
even though the gateway works. The copied settings are
the ones in [Move the sign-in origin](origin-migration) for Main's public gateway.

A deployment whose users should get working commands from the page sets
`NEST_CONSOLE_CONTROLLER_ADDRESS` and `NEST_CONSOLE_CONTROLLER_TLS`. The server builds every command,
quoting each value for a POSIX shell, from settings that were validated at startup
(a plain `host:port`, nothing else free-form); the browser adds only a Project ID it
checked is a UUID. No Project name, token, key or password is ever part of a
command. The tests load each profile's settings through the SDK's own
`load_client_config` to prove they are accepted as copied.

## Platform pages use the privileged API

Creating a Project, the user directory, platform administrator roles, Platform
grants, Slurm account links and Provider approvals all go through the
[privileged management API](privileged-api) under `/api/admin`. The Console never uses
another route, a direct database write or a client-side shortcut for these actions:

- A server without `/api/admin` (no `AuthHTTPServer.admin`) renders the page with
  `data-privileged-api="unavailable"`. The Console then shows no Platform section
  and no Project creation form to anyone.
- A server with `/api/admin` renders `available`. The Console then shows the
  Platform section only if `GET /auth/session` says `platform_admin: true` (whether
  the caller is an active platform administrator now); it requests no admin-only
  route to find out, so a member's page loads see no refusal. The server re-checks the `platform_admin` role on every request, so
  revoking the role takes effect on the next request, and the sidebar drops the
  section as soon as a Platform page is refused.

**Create a project.** Creation starts under Projects: *New project* in the
sidebar's Projects heading, on the *Your projects* page (also in its empty state)
or in the command menu, and *New project* on *Platform → All projects* opens the
same page. Only platform administrators see these actions; anyone else who opens
the address is told only a platform administrator can create Projects, and the
server refuses the request itself (`platform_admin_required`). Name the Project and
search for its Owner by part of their name or email address
(`GET /api/admin/users?q=`). People appear after their first sign-in; when nobody
matches, the page says so and gives this Console's address to send them, to sign in
once and be found. *Cancel* returns to the list you came from.

The creator becomes a member only by naming themself as the Owner. A Project
created for someone else is listed under *Platform → All projects*, not under *Your
projects*, and its setup page says you are not a member. Creating a Project grants
no compute access to anyone: after creation the Console opens the Project's setup
page, where its Platform, Slurm account and Provider approval are granted.

**A Project's setup page** starts with a *Ready to run* checklist: a Provider
approval that is effective on this Controller, a Platform grant, and a default
Slurm account. Each row comes from the server's `readiness`, decided by the
Controller's own checks. Each missing item has its own button, which opens a small
dialog: grant a Platform picked from the catalog, link a Slurm account picked from
the granted Platform's registered accounts (made the default when there is none
yet), or approve the Provider this Controller checks. Below are the members, the
Platform grants, account links and Provider approvals, each with its revoke or
unlink, and the Project's recent changes from the security audit log.

### Platform status

*Platform → Platforms* lists every Platform on this Nest: its display name (with a *Default*
marker where it is the default and *CPU only* when it has no GPUs), slug, operator, scheduler,
where its record comes from (*Operator* for one managed in the database, *Environment* for one
mirrored from the Provider Profile), and whether it is active or disabled. Opening one shows its
summary at once and two separate sections, **Run storage** and **Interconnect preflight**, each
loaded on its own with a 10-second timeout, so one slow or failed read leaves the summary and the
other section usable.

The **Run storage** section reads `GET /api/admin/platforms/<slug>/storage`: the run archive counts
(pending, archived, failed and refused), verified sweep (swept and refused), input deletion
(deleted, missing and refused), and the latest disk check's level, percentage and time. Refusal
counts and disk levels carry a hint saying what they mean, and the archive's refused count is
visibly noted as included in Failed. No path, host or file system name is shown. When no disk
check is recorded, the section says so, and it always notes that the archive, sweep, input
deletion and disk check are off by default, so zeros can mean nothing has been recorded yet rather
than a healthy empty state.

The **Interconnect preflight** section reads `GET /api/admin/platforms/<slug>/interconnect?limit=50`:
the Platform's most recent preflight results, newest first, with counts by status over the
returned set, the latest result time, a compact oldest-first status strip and a table of status,
run (execution ID and Project), node count, recorded time and reason. The recorded time is the
Controller's collection time, not the worker's clock. Statuses and their hints
come from the preflight contract (`PASS`, `WARN`, `UNSUPPORTED`, `INCONCLUSIVE`, `SKIPPED`), and
each reason is chosen by its closed reason code — the route returns the `reason_code` closed
code or `null` — and shown in the page's language (an unknown code shows a generic localized
sentence, never stored text); the table
keeps its required columns and fits a 320 px-wide page. When no results have been
recorded the section says so; an empty list is not shown for a malformed answer.

The Console checks each answer before showing it. For storage, every field it uses must be present
with the expected type (non-negative integer counts; `disk` null or a level, an integer percentage
or null, and a parseable time). For preflight results, `results` must be an array of well-typed
rows with unique `attempt_id`s, a known status, an integer `attempt` of at least 1, a non-negative
integer `node_count`, a string or `null` `reason_code`, and a parseable
`recorded_at`. Extra fields are ignored. A malformed answer shows an error in that section rather than numbers or an empty state.
A read that times out, is refused (including a missing route or Platform), or cannot reach Nest
shows its error in that section alone, while the summary and the other section stay usable.

The page's *Refresh* re-reads both sections. A missing Platform gets a page saying it doesn't exist
with a link back to the list; a revoked administrator role or an ended session leaves the Platform
pages at the next request.

**Every change asks for its own reason** in its dialog, prefilled with a short
description you can edit, and the reason goes to the security audit log with your
name.

**Platform administrators.** A user's page shows their **Service role**: whether
they are a platform administrator, kept apart from their Project roles (listed
below it) and from compute access. **Make administrator** and **Remove
administrator** open a confirmation that says what the role covers and what it
leaves alone (Projects and their roles; HPC Platforms, Slurm accounts, Provider
approvals and HPC identities; sessions and service principals), and ask for a
reason, which starts empty: say why in your own words. Cancel changes nothing. The
page then shows the new role and its history from the platform audit log (who,
when, why; operator changes name the operator). Your own page offers no change,
disabled users can't be made administrators, and the server refuses removing the
last active administrator. The change applies from the person's next request,
without a new sign-in; someone whose role is removed stays signed in and loses the
Platform section at their next page. See
[Manage administrators in the Console](platform-admin#manage-administrators-in-the-console)
for the exact rules.

**Deleting users.** **Delete user…** at the foot of a user's page opens a
confirmation that reads the current impact first:

- their sessions, Projects and Organizations
- work in flight
- pending invitations and HPC bindings

It says what changes now and what is kept. Deleting someone who still owns a
Project, or who is an Organization's only active admin, is refused until that
changes. Confirming needs their email address typed out (their name if they have
none, otherwise their ID; case does not matter) and a reason. Cancel
changes nothing. A deleted user's page shows a **Deleted user** notice and keeps
their Projects and activity as records. Deleted users are hidden from the Users
directory and from people pickers, and listed under **Deleted** on the Users page.
Your own page offers no deletion. See
[Delete a user](platform-admin#delete-a-user).

Being a platform admin grants no Project membership and no compute access. A
Project's Provider approval, its Platform grant and its Slurm account link are
separate checks, and the Console shows and changes each one separately. Running
work needs all of them, plus a Project role that may submit.

### Recorded and effective Provider approvals

A Provider approval in the database is a record. Whether it lets submissions
through depends on where the serving Controller takes approvals from
(`NEST_PROVIDER_APPROVALS`, see [Onboard a Project](project-onboarding)). The
admin API reports this as `policy: {source, provider, approvals_effective}`, and
the Console shows it on every Project's setup page. It labels each record with its
effect on this Controller:

| Source | Recorded approval for the Provider checked | Recorded revocation for the Provider checked |
| --- | --- | --- |
| `database` | Recorded and effective for new submissions | Recorded and effective: new submissions are refused |
| `environment` | Recorded only, not effective: the Controller's environment allow-list decides until the cutover | Recorded and effective: new submissions are refused, even for a listed Project |
| `unknown` (not reported) | Recorded only, not effective | Recorded only |

A record for a Provider other than the one the Controller checks is always
*recorded only*. When recorded approvals are not effective, the approval dialog
says plainly that recording one will not enable submissions on this Controller,
and why, before you confirm. The message after a change comes from the
policy in the server's answer, never from the click alone.

## Architecture

```text
browser ──HTTPS──▶ TLS reverse proxy ──HTTP──▶ Controller auth listener (NEST_AUTH_HTTP_BIND)
                                                ├─ GET /console, /console/_app/* (the built app)
                                                ├─ GET /console/favicon.svg, /console/favicon.ico (Nest's mark)
                                                ├─ GET /console/cerulean-mark.png (Cerulean's mark)
                                                ├─ /auth/google/login, callback, /auth/session*
                                                └─ /api/projects, /api/invitations, /api/connect, /api/admin
```

- **Same origin, no BFF.** The Console page, the sign-in routes and the API are
  all served by the auth listener, on the origin of `NEST_GOOGLE_REDIRECT_URL`.
  The Console needs no extra origin, no extra service and no new setting. It is
  served wherever sign-in already is.
- **A static app, built ahead.** The Console is a SvelteKit app in `console/`
  (Svelte 5, Tailwind 4, on Cerulean's shared `@cerulean-works/ui` library), built with
  `adapter-static` into `nest/auth/console_assets/app/` and committed, so the
  `nest` package and the Controller image need no Node at run time. Pages live in
  the address's hash (`/console#/projects/<id>`), so the server needs no route per
  page. The listener serves `index.html` at `/console` and only the files found in
  the build at import under `/console/_app/`, hashed ones with `immutable`
  caching. A page's address without its hash, such as `/console/connect`, is
  redirected (303) to `/console#/connect`; a path with a dot, under `_app/`, or with
  any character other than letters, digits, `-`, `_` and `/` stays 404. It loads no third-party code, font or CDN; Host Grotesk and Geist are
  self-hosted.
- **Sign-in.** **Sign in with Google** opens `GET /auth/google/login?next=console`.
  That route sets a short-lived `nest_console_return` cookie (HttpOnly, scoped to
  the callback path). After Google's callback, the listener answers
  `303 Location: /console`. A sign-in started anywhere else ends on the usual
  "Signed in" page.
- **Sessions.** The Console uses the existing browser session cookies and never
  reads them: they are `HttpOnly`. The access cookie is `__Host-nest_session`, or
  `nest_session` on `http://localhost`, with `Path=/` and `SameSite=Lax`. The
  refresh cookie is `__Secure-nest_refresh`, or `nest_refresh`, with
  `Path=/auth/session` and `SameSite=Strict`. With an `https://` redirect URL both
  cookies are `Secure`. On a `401`, the Console makes a single
  `POST /auth/session/refresh` and retries the request once. If the refresh also
  fails, because the session was revoked, the user was disabled or the session
  reached its maximum lifetime, the Console returns to its sign-in page. **Sign out**
  calls `POST /auth/session/logout`, which revokes the whole session family.
- **CSRF.** Every change is a `POST` with `Content-Type: application/json`. The
  listener refuses any other content type (`415`), so a cross-site HTML form,
  which can't send JSON, can't make a change. It also refuses a browser-session
  `POST` whose `Origin` is missing or isn't the listener's own origin, or whose
  `Sec-Fetch-Site` isn't `same-origin` (`403 cross_origin`). The refresh and logout
  routes check the origin too.
- **CORS.** None. The listener sends no `Access-Control-*` header, so another site
  can't read an answer, and a preflight gets no permission.
- **CSP.** The Console's responses carry
  `default-src 'none'; script-src 'self' <hashes>; style-src 'self';
  style-src-attr 'unsafe-hashes' <hash>; font-src 'self'; connect-src 'self';
  img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`.
  The hashes admit exactly the page's two inline scripts (the theme, applied
  before the first paint, and SvelteKit's start) and the one fixed style attribute
  of SvelteKit's route announcer; they are computed from the committed build at
  import, so a rebuild can't drift from the policy. Styles the app sets while it
  runs go through the CSSOM, which the policy allows. The responses also carry `Referrer-Policy: same-origin`, `Cross-Origin-Opener-Policy:
  same-origin`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff` and
  `Cache-Control: no-store`. Every other route keeps its own policy:
  `default-src 'none'; frame-ancestors 'none'` for the JSON API. The sign-in
  result, CLI approval and invitation pages load the Console's own built
  stylesheet, its self-hosted fonts and the mark under `default-src 'none';
  style-src 'self'; font-src 'self'; img-src 'self'; base-uri 'none'; form-action
  'self'; frame-ancestors 'none'` (the invitation page adds the hash of its one
  script); none of them runs a same-origin script.
  `Referrer-Policy: same-origin` is needed because a same-origin `fetch` POST from
  a `no-referrer` page sends `Origin: null`, which the CSRF check refuses.
- **No secrets in the browser.** The Console holds no client secret, database URL,
  SSH key or HPC credential. The API never returns one (see
  [Security](security)). Invitation and Invite Link URLs are shown once, when
  they are created, as the API returns them, and they aren't stored. When you paste
  an invitation link into the Console, its token stays in page memory only.

## Design system

The Console is built from `@cerulean-works/ui`, the component library Cerulean's
apps share. `console/src/routes/layout.css` imports the library's theme and sets
one variable, Nest's accent (Nest blue `#8db8e4`); every colour, the type scale,
the fonts and the focus ring come from the library. The shell is the Console's
own: a resizable sidebar, a 44px breadcrumb header, Light, Dark and System themes.

- **Components.** Buttons, dialogs, menus, fields, `Section`, `DataTable` (a
  table with j/k keys), `ConfirmDialog`, `EmptyState`, `StateMark`, `CopyBlock`,
  `CopyButton`, hover hints (`hint`), toasts (`toast`, the messages after a
  change), the command palette and the keyboard shortcuts all come from the
  library. The Console keeps only what is its own in
  `console/src/lib/components`: the shell (`Sidebar`, `AccountMenu`,
  `CommandMenu`, which fills the palette with Nest's places), `Page` (the
  library's page with the tab title), `Table` (the library's table, leaving out
  columns that don't fit its own width), `Notice` (a warning or note in the
  page's flow), `ActionDialog` (a change with its fields and reason) and
  `PersonPicker` (search people on the server by name or email).
- **The listener's own pages.** CLI approval, sign-in results and invitations link
  the same built stylesheet; `console/src/lib/listener.css` styles them from the
  library's tokens. They run no script, so it repeats the library's dark tokens
  under the operating system's setting, and `tests/test_listener_pages.py` fails
  when the two differ: copy the library's `.dark` blocks again after an upgrade
  that changes them.
- **Keys.** The Console declares its places once, in `CommandMenu`: the palette's
  *Go to* rows, the `G` then letter jumps and the `?` sheet of shortcuts all read
  them.
- **Patterns.** One title per page in the header; a polite live region for
  outcomes; empty, denied, not-available and failure states on every page;
  destructive changes go through a confirmation that says what changes; a refused
  change keeps the dialog open with the server's reason in plain words. Every input
  has a visible label and a placeholder that is an example, never an instruction to
  paste an ID. Content is inserted as text only.

When adding a page, build it from the library's components, use its type scale
(`text-micro|small|body|large|title|display`) and never insert markup from data.
A component the library lacks is proposed there, not copied here.

## Console languages

The Console speaks English and Traditional Chinese (Taiwan), and offers both by default.
An operator who wants English only sets one setting:

```bash
NEST_CONSOLE_LANGUAGES=en   # or languages = ["en"] under [console] in nest.toml
```

- **On (the default, `en,zh-TW`).** The account menu, the command palette (*Language*)
  and the sign-in page offer the languages. A choice is saved in the person's profile,
  so it follows them to another browser, and in a `nest-locale` cookie; without one, the
  listener picks the first offered language in `Accept-Language` (`zh-TW`, `zh-Hant`,
  `zh-HK` and `zh-MO` choose Traditional Chinese; `zh-CN` stays English), else English.
  Dates, times and numbers follow the page's language.
- **Off (`en`).** No language switcher, the browser's `Accept-Language` and any saved
  choice are ignored, and every page is in English.
- **What is translated.** Every Console page. Commands, paths, IDs, codes and logs stay as
  written. A few labels inside the shared `@cerulean-works/ui` components stay English for
  now: the copy button's *Copied* and its copy-failure message, the dialog close button
  (*Close*), the breadcrumbs' and command palette's accessible names and empty states
  (*Search or jump to*, *Nothing matches*, *Loading*, *Levels*), the keyboard-shortcut
  sheet (*Keyboard shortcuts*, *Go to*, *General*) and *Ctrl*.
- **Errors.** The server's stable codes are shown in the page's language. A code the Console
  doesn't know yet shows the server's English message.

Turning Chinese off again needs nothing else: a saved choice that is no longer offered is
ignored, and nothing is lost if it is turned back on. Messages, the glossary and how to add
a language are in `console/messages/README.md`; `pnpm run check:messages` (run by CI) fails
on a key missing from a language, an unused key, and English written straight into a
Console source file.

## Develop the Console

The Console builds with Node.js 24, the version CI uses. pnpm comes from Node's
corepack at the version `packageManager` names in `console/package.json`: run
`corepack enable` once.

```bash
cd console
pnpm install
pnpm dev          # http://localhost:5173/console/
```

The dev server has no API proxy, so pages that read data show the load failure
there. To try the Console with data, build it and use a running auth listener,
which serves the committed build at `/console`:

```bash
pnpm check && pnpm lint && pnpm test   # types, Prettier and ESLint, unit tests
pnpm build                             # writes src/nest/auth/console_assets/app/
```

Commit the build with the source change. CI (`.github/workflows/console.yml`)
rebuilds it and fails when the committed files differ.

## Deploy

Nothing beyond [Sign in with Google](authentication) is needed:

1. Configure Google sign-in (`NEST_GOOGLE_*`, `NEST_AUTH_HTTP_BIND`) and the
   database, as for the CLI.
2. Have the TLS-terminating reverse proxy forward `/console` and `/console/*` to
   the auth listener unchanged, alongside `/auth/*`, `/api/*` and `/invitations/*`.
   A proxy that already forwards every path needs no change.
3. Optionally, publish connection settings for the *Connect* page with
   `NEST_CONSOLE_CONTROLLER_ADDRESS` and `NEST_CONSOLE_CONTROLLER_TLS` (and, only
   for the approved hosted pilot, `NEST_CONSOLE_HOSTED_PROFILE=pilot`). They change
   what the page shows, nothing else.
4. Open `https://<your Nest>/console`.

`NEST_GOOGLE_REDIRECT_URL` can't use a `/console` path. Keep the Console as private
as the rest of the listener; exposing it publicly is a separate decision. Enabling
the Console publishes nothing by itself.

## Test locally

Use the fake Google provider from the test suite. Run the Console's HTTP and
real-browser tests against a PostgreSQL server:

```bash
export NEST_TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres
uv run playwright install chromium   # once
uv run pytest tests/test_console.py tests/test_console_roles.py
```

The browser tests sign in through the Console's own button. They then manage
members, invitations and Invite Links as an Admin (adding a member by email, and
falling back to an invitation for an address with no account), join a Project from
a second account, and check that a Viewer sees no management controls and that the
same request sent from the page is refused (`403`). They also check that a revoked
session returns to sign-in and that an expired access token is refreshed. As a
platform admin, they create a Project for an Owner found by search, work through
the *Ready to run* checklist, and record and revoke Provider approvals in
`database`, `environment` and unreported policy modes, checking each label against
the admission authority the Controller would use (`DatabaseProviderApprovals` or
`AllowedProjects`). They also revoke the admin role and then the sessions while
the page is open. `tests/test_console_roles.py` finds a person by search, makes
them a platform administrator and removes the role through the confirmation
(cancelling, submitting without a reason, and the persisted result and audit
history), and checks the refusals the page shows: the person disabled meanwhile,
the admin's own role removed meanwhile, one's own page, and a self change sent
around the Console. The Connect tests check the eligibility reasons as each grant is
added and revoked, that no account name is returned, profile gating, duplicate
names, a Project named with markup and shell metacharacters, and the exact
clipboard contents. They fail on any script error or CSP violation, and on any
`POST` without the page's own `Origin`. `NEST_TEST_EVIDENCE_DIR` names a directory
for the screenshots they take.

To try the Console by hand, start a Controller with a database and Google sign-in
on `http://localhost` (see [Sign in with Google](authentication)) and open
`http://localhost:<port>/console`.
