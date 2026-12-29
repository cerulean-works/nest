# Review the security audit log

This page is for operators who need to see who did what in Nest, and to check
that the record has not been changed.

With a database (see [Store Controller records in PostgreSQL](database)), Nest
records every security-relevant event in one append-only table,
`security_audit_events`, from every interface. It complements the Project history
in `project_audit_events` (see [Audit history](projects#audit-history)) and the
platform role history in `platform_audit_events` (see
[Bootstrap and recover platform administration](platform-admin)).

## What is recorded

| Event | Written by | When |
| --- | --- | --- |
| `run.submit` | Controller | Every `Execute` and `SubmitJob` call by an authenticated caller, allowed or refused. An allowed one is recorded and sealed into the hash chain before anything runs, and refused if its record cannot be written or sealed. A refusal because the served Platform is not eligible for the Project has reason `platform_not_authorized` and the Platform ID. |
| `run.cancel` | Controller | Every `CancelJob` call, allowed or refused (also `platform_not_authorized`); an allowed one is recorded and sealed before Slurm is asked. |
| `run.read` | Controller | A refused `GetJobStatus` call, including `platform_not_authorized`. Allowed reads are not recorded. |
| `project.*`, `member.*` | Controller | A refused Projects API action, such as `project.update` or `member.invite`. Allowed changes are in `project_audit_events`. |
| `controller.started` | Controller | Each start: which protections are on (`auth`, `tls`, `allow_plaintext`, the number of approved Projects), the executor, the default Provider, whether an inline SSH key is used, and the `execution_registry` mode (`required` or `legacy`). Never a value. |
| `execution.admit` | Controller | A registry-backed submission refused before anything was submitted, with its reason (such as `platform_not_served`, `hpc_binding_unavailable` or `ambiguous`). A limit refusal names the limit's source (`limit_source`: `project`, `platform_ceiling` or `deployment`). |
| `execution.reconciled` | `nest-db` | An operator reconciled an `unknown` execution attempt: the operator, the evidence, the outcome and the Slurm job ID. |
| `execution.settled` | Trigger | The recovery sweep settled an execution whose admission never recorded an attempt (reason `admission_abandoned`, see [Executions with no attempt](execution-registry#executions-with-no-attempt)): the execution, its Project, kind, creation and last update times and the grace period, written in the same transaction as the settlement. Nothing was submitted for it. |
| `execution.revived` | Trigger | A settled `admission_abandoned` execution became `active` again: a repeat with the same idempotency key, or an admission that lost the race with the sweep, started its first attempt. Its `finished_at` and error kind are cleared. |
| `identity.linked` | Trigger | A sign-in identity is linked to a User (the issuer only). |
| `session.created`, `session.revoked` | Trigger | A sign-in (browser or CLI, with its scope) and every revocation with its reason, such as `logout`, `refresh_reuse`, `user_disabled`, `user_deleted` or `admin_revoked`. Routine refreshes are not recorded. |
| `user.disabled`, `user.enabled`, `user.deleted` | Trigger | A User's status changes. `user.deleted` is final; a deletion through the Console names the administrator and the reason. |
| `cli_login.approved`, `cli_login.denied` | Trigger | A CLI sign-in is decided in the browser, with the approving session. |
| `invitation.created`, `.token_issued`, `.accepted`, `.declined`, `.revoked`, `.expired` | Trigger | Each step of an email invitation, with its role and actor. |
| `invitation.email_queued`, `invitation.email_requeued` | Trigger | An invitation email is queued, sent again, or a failed one queued again. |
| `invitation.email_failed` | Trigger | The outbox gave up on an invitation email (outcome `failed`), with the error class and SMTP code and whether it was permanent. |
| `invite_link.created`, `.redeemed`, `.revoked`, `.exhausted` | Trigger | Each step of an Invite Link, with its role and use limit; `exhausted` when its last use is taken. |
| `invitation.accept`, `.decline`, `.manage`, `.list`, `.preview`, `invite_link.redeem` | Controller | A refused invitation action (outcome `denied`), with the reason, such as `email_mismatch`, `expired` or `not_found`. |
| `provider.profile_changed` | Trigger | A Provider Profile is created or a setting changes (the names of the changed columns). |
| `platform.changed` | Trigger | An HPC Platform is registered or its name, operator metadata, status or default changes (the names of the changed columns). |
| `settings.imported`, `settings.changed` | Controller | A platform administrator imports a deployment runtime settings section into the database or writes a new version, with `scope`, `section`, `version`, `schema_version` and each changed field's old and new value (redacted). Refused runtime settings writes are `admin.settings.import` / `admin.settings.update` with outcome `denied` and a reason such as `invalid_settings`, `version_conflict`, `not_imported`, `invalid_request`, `invalid_reason` or `cross_origin` (a cross-origin refusal records no request values). A manual SQL insert into `config_versions` is validated on load but is not recorded by a database trigger yet. |
| `platform.login_node.changed` | Trigger | A login node is approved, changed or removed, with its endpoint, modes, priority, status and host-key pin reference. Health observations are not recorded. |
| `platform.grant.added`, `platform.grant.removed` | Trigger | A Project is granted a Platform or loses the grant. |
| `provider.approval.granted`, `provider.approval.revoked` | Trigger | A Project is approved for a Provider (`resource_id`), including by `nest-db provider import`, or the approval is revoked. |
| `hosted_pilot.access.granted`, `hosted_pilot.access.revoked` | Trigger | An operator (`nest-db pilot`) lets a User (`target_user_id`) see the hosted pilot profile in the Console, or revokes it. Visibility only; see [Hosted pilot visibility](origin-migration#hosted-pilot-visibility). |
| `project.create`, `admin.*` | Controller | A refused Project creation or [privileged management API](privileged-api) call (outcome `denied`), such as `platform_admin_required` or `browser_only`. Successful changes are recorded by the triggers above, with the administrator as actor and the reason as `note`. |
| `project.default_platform.set`, `project.default_platform.cleared` | Trigger | A Project Owner or Admin chooses or clears the Project's default Platform, or the grant it pointed to is revoked. |
| `project.limits.updated`, `project.limits.cleared` | Trigger | A Project's own usage limit is set, changed or cleared (see [Project usage limits](admission-limits#project-usage-limits-and-platform-ceilings)), with `limit`, `platform_id` (none for every Platform), `old_value`, `new_value` and `version`. A platform administrator's override has `override: true` and their reason as `note`, and a value it sets has `locked: true`. A Project admin's write to a locked value is recorded as `denied` with reason `locked_by_platform_override`. |
| `project.limits.updated`, `project.limits.cleared`, `project.limits.read` | Controller | A refused limit change or read (outcome `denied`), such as `not_project_admin`, `not_a_member`, `browser_only`, `platform_not_authorized`, `version_conflict`, `above_platform_ceiling` or `invalid_limit`. |
| `platform.limit_ceiling.updated`, `platform.limit_ceiling.cleared` | Trigger, Controller | A platform administrator sets, changes or clears a Platform's ceiling, with the same details and their reason as `note`; refused attempts are `denied` (such as `platform_admin_required`). |
| `organization.created`, `organization.renamed`, `organization.deleted` | Trigger | An Organization is created, renamed or deleted. |
| `organization.member.added`, `organization.member.role_changed`, `organization.member.removed` | Trigger | An Organization membership changes, with the old and new roles. |
| `project.platform.default.set`, `organization.*` | Controller | A refused default-Platform choice or Organization action (outcome `denied`, with the reason). |
| `slurm_account.changed` | Trigger | A Slurm account is registered, or its status, description or Mode A default changes (the names of the changed columns). |
| `slurm_account.link.added`, `slurm_account.link.changed`, `slurm_account.link.removed` | Trigger | A Project is linked to an account on a Platform, its modes or default change, or the link is removed (also when the Platform grant is revoked). |
| `slurm_account.policy.changed` | Trigger | A Project's native Slurm default permission on a Platform changes. |
| `slurm_account.resolve` | Controller | No account may be charged for a request (outcome `denied`, with a machine-readable reason). See [Map Slurm accounts to Projects](slurm-accounts). |
| `platform.list`, `platform.resolve`, `platform.endpoint.select` | Controller | A refused Platform discovery, an unauthorized Platform, an unavailable Project default, or an unapproved login node (outcome `denied`). See [Register HPC Platforms and login nodes](platforms). |

| `file_set.created`, `file_set.sealed`, `file_set.keep_changed`, `file_set.delete_requested`, `file_set.names_removed` | Controller | An allowed act on a file set of a Project (see [File sets](projects#file-sets)), made through [`authz.FileSetService`]. Each row is written in the transaction of the act and names the Project, and the file set as its resource (`file_set`, with the ID of the set): `created` has the kind; `sealed` has `kept`, `retention_days`, the kind and the four totals; `keep_changed` has `kept`; `delete_requested` has `from_state`, `remove_names` and the totals; `names_removed` has the state and the totals. `SetFileSetKept` writes `keep_changed` only when the mark changed; `DeleteFileSet` writes `delete_requested`, and `names_removed` only when the names go in that act. A deletion asked again on a file set whose deletion was asked writes no row; when its names are removed by that call, `file_set.names_removed` is written alone. No row holds the label of the set or the name of a file. |
| `file_set.create`, `file_set.read`, `file_set.page.put`, `file_set.seal`, `file_set.keep`, `file_set.delete`, `file_set.names.remove` | Controller | A refused act on a file set (outcome `denied`), with the reason: `role` or `scope` (a CLI session without `jobs:run`). The refusal of one who is not a member of the Project has reason `not_a_member`. |
| `file_set.see` | Controller | A refused read of a file set's ID, kind, state, totals or time of creation, or a refused listing of the sets of a Project (outcome `denied`), with the reason `not_a_member` or `scope` (a CLI session without `projects:read`). |
| `project.file_settings.updated` | Controller | A change of the days of a Project, made through [`authz.FileSetService.set_days`] in a browser session by an Owner or an Admin. The row is written in the transaction of the change and holds the days after it (`retention_days`) and the days before it (`was`); the word `"default"` stands for the days of the deployment, as a row holds no null value. The resource is the Project, and no ID of a file set is held. Asking for the days the Project already has changes nothing and writes no row. |
| `file_set.listed` | Controller | `GetFileSetFiles`, which reads the file list of one file set that is `ready`, one page of the manifest at a time (see [File sets](projects#file-sets)), made through [`authz.FileSetService`]. The row is written in the transaction of the call and holds the number of the `page` and how many `files` it lists. No row holds a path. Three calls of the protocol on file sets write no row when they are allowed: `ListFileSets`, since listing the sets of a Project shows no file name; `GetFileSetPages`, since the hash of a page holds no name either; and `GetProjectFileDays`, since reading the days of a Project changes nothing. |
| `file_set.links.issued` | Controller | A call that gives links for a page of a file set that the Controller accepted (see [File sets](projects#file-sets)), made through [`authz.FileSetService`]. The row is written in the transaction of the call and holds `direction`, the number of the `page`, how many links were signed for the page, and the `bytes` of their files together. The row counts those links on each call: a page answered in two pieces, or from a place on, is recorded in full each time. No row holds a link, a key or the path of a file. `upload` is for upload links, given while the file set is `uploading`; that call marks activity on the file set. `download` is for download links, given by `GetFileSetDownloadLinks` while the file set is `ready`; that call marks no activity. |
| `file_set.used` | Not written yet | Nothing writes it: no run uses a file set today. Part 6 of #527 writes it and removes this mark. |
| `file_set.artifacts_retried` | Not written yet | Nothing writes it: no collection of artifacts starts again today. Part 7 of #527 writes it and removes this mark. |
| `file_set.deleted` | Not written yet | Nothing writes it: no sweep deletes a file set today. Part 9 of #527 writes it and removes this mark. |

An allowed act on a file set also says where its call came from, as a refusal
does. Over gRPC its row holds `grpc` in `interface`, the ID of the request and,
in its details, the address of the client. An act the Controller does on its own
says `controller` without anything more. The line on `nest.audit` is written
after the transaction of the act commits, never when the act is rolled back. The
act writes it itself once its transaction has ended without an error, whatever
connection the transaction ran on. An act whose transaction is not open when its
block ends, because a statement failed and the error was caught, because the
transaction was rolled back by hand or because the connection was lost, ends with an
error: nothing of it is committed and no line is written.

The days of a Project (`project_file_settings.retention_days`) are not recorded
when they are changed with plain SQL: only a change made through the service of
the Controller records `project.file_settings.updated`.

Calls with no accepted Nest session (`auth.failed`) are logged only, never written
to the database, so an unauthenticated caller cannot fill it.

Each record has the event, its `outcome` (`succeeded`, `denied` or `failed`), the
`interface` (`grpc`, `http`, `controller` or `database`), the acting User and
session, the operator name and PostgreSQL role, the Project and target User, the
resource (such as `job:<execution ID>` or `slurm_job:<job ID>`), the request ID
from the Controller log, a machine-readable `reason` such as `not_a_member`, an
operator's free-text note, and a few scalar `details`. Operators set the actor
and note for changes made with plain SQL as for
[platform administration](platform-admin).

## What is never recorded

No record contains an access token, refresh secret, invitation or Invite Link
token, any of their hashes, a device or user code, the CLI's self-reported client
name, an email address, a message body, an SMTP setting, an SSH key, a database
URL or any other HPC credential. Triggers name rows by ID only. Details written by
the Controller pass through [`audit.redact_details`], which keeps only short
scalar values and replaces anything that looks like a token, key, password, email
address or registered secret with `***`. Every record is also logged as one
`Audit {...}` JSON line on the `nest.audit` logger, with the same content.

## Tamper evidence

Records cannot be updated, deleted or truncated through Nest or plain SQL. After
each write, the Controller seals new records into a SHA-256 hash chain: each
sealed record's hash covers its content and the previous record's hash. Someone
with the table owner's credentials can disable the triggers, but a changed,
removed or reordered sealed record then breaks the chain:

```bash
nest-db audit verify
```

```text
Audit chain intact: 1042 sealed records
```

It seals any records written since, then checks every link; it exits 1 and names
the first broken `chain_seq` otherwise. Records written by triggers are sealed by
the next Controller write or `nest-db audit verify`. For stronger guarantees, copy
the `nest.audit` log lines or regular database backups to storage the database
operator cannot change, and compare.

## Read the log

```bash
nest-db audit list --limit 20
nest-db audit list --event run.submit --project-id 6f1c...   # one Project's submissions
nest-db audit list --user-id 0b7e...                          # one User's actions
```

```text
2026-11-20T10:02:11.481+00:00 run.submit outcome=denied interface=grpc actor=0b7e... session=91aa... project=6f1c... reason=provider_denied request_id=5d2f... db_role=nest details={"cpu": 0, "gpu": 1, "provider": "nano4", "rpc": "Execute", "session_kind": "cli"}
```

Use the `request_id` to find the matching Controller log lines. From Python, see
[`audit.AuditLog.events`].
