# Approve CI access requests

Project Owners and Admins request CI access for a GitHub Actions workflow in the
Console ([Request CI access for a Project](ci-access)). This page is for platform
administrators who review those requests, and for operators who turn the feature
on.

## Turn it on

CI access needs both of these on the Controller. Without either, the Console
says *CI access isn't enabled on this Nest*, and no request can be made or
approved:

| Setting | Why |
| --- | --- |
| `NEST_WORKLOAD_OIDC_AUDIENCE` | The token exchange GitHub Actions signs in with. See [Set up a service principal](workload-identity#set-up-a-service-principal). |
| `NEST_SERVICE_EXECUTION=enabled` | Lets a service principal's runs execute. See [Run CI Executions on Slurm](workload-identity#run-ci-executions-on-slurm). |

Turning either off later stops new requests and approvals. Rejecting, withdrawing
and revoking keep working, so access can always be taken away.

To find each repository's numeric IDs, the Controller asks GitHub's public API
(`https://api.github.com/repos/OWNER/NAME`) without credentials. It waits at most
3 seconds, makes at most 30 calls a minute, and caches each answer, found or not,
for 10 minutes. If GitHub doesn't answer, requesters are shown the `gh api`
command and paste the IDs themselves. An answer that disagrees with pasted IDs
refuses the request; it never replaces them. A Controller that can't reach
`api.github.com` works the same way, with pasted IDs.

## Review a request

Open **Platform → CI access** (`/console#/admin/ci-access`). It lists the requests
waiting for a decision across every Project; **All** shows every request. Choose
**Approve** to see all of it before you decide:

- **Repository and its IDs.** The IDs are what Nest trusts. Check they're the
  repository the Project means, for example with
  `gh api repos/OWNER/NAME --jq '.id, .owner.id'`.
- **Branch or tag, and workflow file.** Whoever can change that file on that ref
  controls the principal's runs. Ask whether the branch is protected and the
  workflow runs only reviewed code. A `push` or `workflow_dispatch` run that
  checks out code from a pull request hands that code the session.
- **Events.** Only events a fork can't cause are accepted.
- **Capabilities and Platform.** `run.submit` runs work as the Controller's
  Mode A HPC account on that Platform. Approve no more than the pipeline needs.

Approving needs a reason, which goes into the security audit log with your name.
Approval doesn't check that the requester is still an Owner or Admin: the
request is the Project's, and you decide it. If the person who asked has left
the Project, reject it, or ask the Project's managers first.

**All** shows the latest 200 requests. An older approved request can still be
revoked from its Project's *CI access* page, or with
`nest-db service-principal revoke`.

## What approval does

Approval runs in one database transaction, through the same code as
`nest-db service-principal`, and either all of it happens or none of it does:

1. A service principal named `ci-` and the request ID without dashes (such as
   `ci-0f8c…`), with the default [session limit](#session-limit). The request's
   page in the Console shows its ID.
2. A trust policy for this deployment's audience, the repository's IDs, the one
   ref, the one workflow file and the events requested.
3. One grant on the Project with the capabilities requested, on the Platform
   requested when there is one.

The Controller still checks every token against these rows, never against the
request. The request is only the record of who asked and who decided. A
platform administrator approves; nobody else can, through the Console or its
API. A request can't be approved once it expired, and a Platform no longer
granted to the Project can't be approved for it.

You can see the result with `nest-db service-principal show` and the principal's
name or ID, and manage it with the same commands as any principal.

## Reject or revoke

**Reject** a waiting request, with a reason. Nothing is created, and the Project
can make a new request.

**Revoke** an approved one, with a reason. Here it revokes the whole service
principal, and with it every trust policy, grant and session it holds, in one
transaction, including any grant an operator added for another Project. The
workflow's next request is refused. Runs already on the cluster keep running;
stop them with `scancel` if needed.

The Project's Owners and Admins can revoke their own Project's access too, but
only that: their revocation ends the request's grant on their Project, and the
principal as a whole only when it holds no other active grant. The principal is
locked while this is checked, so a grant an operator adds at the same moment is
never lost or revoked by it.

Revoking the principal, its trust policy or its grant with
`nest-db service-principal` has the same effect on access, and the Console then
shows the request as *Approved, not active* and says which. A request also shows
*not active* while CI access is off on this Nest.

Rejection, revocation and expiry are final: to allow the workflow again, the
Project makes a new request.

## Session limit

A service principal holds at most `max_active_sessions` unexpired sessions at
once (default 4). A session lasts `NEST_WORKLOAD_TOKEN_TTL` (ten minutes by
default), so a sign-in beyond the limit is refused with `session_quota`.

The Project's Owners and Admins change it under **Service principals** on their
*CI access* page, or with `POST
/api/projects/<id>/ci-access/principals/<principal id>/limits` and
`{"max_active_sessions": 8, "reason": "..."}` (a browser session, `reason`
optional). `GET /api/projects/<id>/ci-access` lists the principals, their limits
and `session_limit_max`.

- The value is 1 to `NEST_SERVICE_SESSION_LIMIT_MAX` (default 20, at most 100). A
  limit the operator set higher can be kept or lowered, not raised.
- A principal that also holds an active grant on another live Project is shown,
  but only the operator changes it, with
  `nest-db service-principal set-limits`.
- It applies from the next exchange. No live session ends.
- `max_exchanges_per_hour` (default 60) stays the operator's.

Each change is in the [security audit log](audit-log) as
`service_principal.limits_changed`, with the old and new values, the User, the
operator `console:<their user ID>` and the reason in `note`. A Member, Viewer or
non-member is refused, and the refusal is recorded as
`service_principal.limits_change`.

## Audit and API

Every change is in the [security audit log](audit-log):

| Event | When | Actor |
| --- | --- | --- |
| `ci_access.requested` | A Project's Owner or Admin asks | The requester |
| `ci_access.approved` | A platform administrator approves | The approver, with operator `console:<their user ID>` |
| `ci_access.rejected` | A platform administrator rejects | The approver |
| `ci_access.withdrawn` | The Project withdraws a waiting request | The person who withdrew it |
| `ci_access.expired` | A waiting request passes 14 days | None (recorded when the Console next reads it) |
| `ci_access.revoked` | Anyone allowed revokes it | The person who revoked it |

Each records the Project, the repository's IDs, the events, the capabilities, the
Platform and, once approved, the principal, policy and grant. The reason is in
`note`. Approval also records `service_principal.created`,
`workload_policy.created` and `service_grant.created`. No token is recorded.

The Console calls these routes on the privileged management API. They accept a
browser session only, and a cross-site request is refused:

| Method | Route | Does |
| --- | --- | --- |
| `GET` | `/api/admin/ci-access?status=pending&limit=50` | Requests across Projects; `status=all` for every one, `limit` 1 to 200 |
| `GET` | `/api/admin/ci-access/<id>` | One request |
| `POST` | `/api/admin/ci-access/<id>/approve` | `{"reason"}` |
| `POST` | `/api/admin/ci-access/<id>/reject` | `{"reason"}` |
| `POST` | `/api/admin/ci-access/<id>/revoke` | `{"reason"}` |

## Upgrade and rollback

CI access requests are stored by migration `0027_ci_access_requests`. See
[Migration order and schema ownership](database#migration-order-and-schema-ownership).
