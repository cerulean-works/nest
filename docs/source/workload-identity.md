# Authenticate CI workloads with GitHub Actions OIDC

This page is for operators who set up CI access to Nest, and for pipeline authors
who want to know what a CI job may do.

A CI pipeline can call protected Nest APIs without a browser. It doesn't need a
Nest User, a Google account or a long-lived secret. A **service principal** is a
non-human Nest caller, such as one pipeline. A GitHub Actions job proves which
workflow run it is with a short-lived GitHub OIDC token, and the Controller's auth
listener exchanges that token for a **service session**. A service session is an
opaque bearer token that lasts minutes and can't be refreshed.

A granted service principal can also run Executions on Slurm (see [Run CI Executions on Slurm](#run-ci-executions-on-slurm)):

- **Off until the operator turns it on.** A Controller honours `run.*` grants
  only with `NEST_SERVICE_EXECUTION=enabled`. Without it, every execution RPC
  refuses a service session, whatever was granted.
- **Only what a grant allows, only in Mode A.** A service principal with
  `run.submit` on a Project and the Controller's Platform may call `Execute` and
  `SubmitExecution` for that Project. With `run.read` it may read its own
  Executions (`GetExecution`, `GetExecutionResult`, `GetExecutionLog`), and with `run.cancel` cancel
  them (`CancelExecution`). Each Run uses the Controller's Mode A access and the
  Project's mapped Slurm account, never a person's HPC identity, Mode B, or a
  fallback to another account. `SubmitJob`, `GetJobStatus` and `CancelJob` still
  refuse every service session with `PERMISSION_DENIED` and `nest-error-kind:
  noninteractive_auth_unavailable`.
- **Human sign-in is unchanged.** Google, browser and CLI sessions, Project roles
  and Mode A work exactly as before. A service token is never accepted as a
  browser or CLI session, and a User's token is never accepted as a service
  session.
- **Don't store long-lived credentials in CI variables.** That covers Nest
  sessions, Google sessions, HPC passwords, SSH private keys and MFA secrets. The
  job's only credential is the GitHub OIDC token, which GitHub issues for that run.

## How a token is accepted

The exchange (`POST /auth/workload/token`) accepts a GitHub Actions OIDC token only
when every check below passes. Any failure is refused and nothing is issued.

| Check | Requirement |
| --- | --- |
| Signature | RS256, with a key from GitHub's published JWKS (`https://token.actions.githubusercontent.com/.well-known/jwks`). `alg: none`, HMAC and unknown keys are refused. |
| Issuer | Exactly `https://token.actions.githubusercontent.com`. |
| Audience | Exactly `NEST_WORKLOAD_OIDC_AUDIENCE`, a single audience. The trust policy must name the same value. |
| Time | `exp`, `iat` and `nbf` are present and hold, with 60 seconds of clock skew. The token lives at most an hour. |
| Deadline | Checked again with the wall clock once the exchange holds its locks, and by the database when the token's use is recorded. A token whose `exp` plus skew passed while the exchange waited is refused as `invalid_token` and leaves no record. |
| Replay | The token's `jti` has never been exchanged before, for any principal. Concurrent exchanges of one token issue at most one session. A used `jti` is kept at least until the token's `exp` plus the 60 seconds of skew, and 60 seconds more, so pruning can never make it acceptable again. |
| Trust policy | One active policy of the named principal matches exactly: `repository`, `repository_id`, `repository_owner_id`, `ref`, the workflow file in `workflow_ref` (which must name the same repository and ref), `environment` and `event_name`. |
| Principal | Active, and within its quotas: unexpired sessions at once (`max_active_sessions`, default 4) and exchanges in any rolling hour (`max_exchanges_per_hour`, default 60). |

Trust policies have no wildcards, prefixes or patterns. The numeric repository and
owner IDs are pinned, so a repository that is deleted and recreated, renamed, or
moved to another owner doesn't match. With no environment listed, only jobs
without a deployment environment match. With some listed, the job's environment
must be one of them.

A ref and workflow file alone don't keep fork pull requests out. Pull request refs
(`refs/pull/...`) can't be trusted at all, but GitHub runs `pull_request_target`,
`workflow_run` and `issue_comment` workflows in the base repository's context, on
its default branch, so a run that a fork's pull request triggers carries exactly
the `ref` and `workflow_ref` of a trusted push. Each trust policy therefore also
lists the triggering events it accepts, `push` by default, and only events a fork
cannot cause can be listed: `push`, `workflow_dispatch`, `schedule` and `release`.
A token whose `event_name` is anything else, or missing, never matches.

The answer is a `nest_svc_...` token valid for `NEST_WORKLOAD_TOKEN_TTL` seconds
(default 600, at most 3600). Only its SHA-256 digest is stored. Revoking the
session, its trust policy or its principal takes effect on the next request.

## Set up a service principal

The steps below create the principal, trust a workflow and grant capabilities,
then enable the exchange and use it from GitHub Actions.

A Project's Owner or Admin can instead ask for this in the Console, and a
platform administrator approves it there. Approval creates the same principal,
trust policy and grant, through the same code, in one transaction. See
[Request CI access for a Project](ci-access) and
[Approve CI access requests](ci-access-approval).

1. As an operator, create the principal, trust one workflow, and grant it
   capabilities. Every change needs `--operator` and `--reason` and is recorded in
   the [security audit log](audit-log). Get the numeric IDs from
   `gh api repos/OWNER/NAME --jq '.id, .owner.id'`.

   ```bash
   nest-db service-principal create nest-ci --operator ops --reason "CI for pipeline"
   nest-db service-principal trust nest-ci \
       --audience https://auth.nest.example.org/workload \
       --repository example-org/pipeline --repository-id 100000001 \
       --repository-owner-id 200000001 \
       --ref refs/heads/main --workflow .github/workflows/nest.yml --event push \
       --operator ops --reason "pushes to main only"
   nest-db service-principal grant nest-ci --project-id "$PROJECT_ID" \
       --capabilities project.read --operator ops --reason "read Project metadata"
   ```

   Trust only a workflow file that untrusted code can't run in. Nest refuses
   tokens from fork-triggerable events, but a trusted `push` or
   `workflow_dispatch` run that checks out and runs code from a pull request, or
   that a pull request can change before it merges, hands that code the session.
   Protect the branch, and keep the token step in a workflow that runs only
   reviewed code.

2. Enable the exchange on the Controller. It needs Google sign-in (the auth
   listener serves the exchange), `NEST_DATABASE_URL` and
   `NEST_CONTROLLER_AUTH=session`:

   ```bash
   NEST_WORKLOAD_OIDC_AUDIENCE=https://auth.nest.example.org/workload
   ```

   Every supported Compose file (`compose.yaml`, `compose-nop.yaml`,
   `compose.tailscale-shared.yaml` and `compose.dokploy.yaml`) forwards
   `NEST_WORKLOAD_OIDC_AUDIENCE` and `NEST_WORKLOAD_TOKEN_TTL` to the Controller,
   empty by default, and `NEST_SERVICE_EXECUTION`, `disabled` by default. With
   Dokploy or Compose, set them in the deployment's environment and redeploy.
   Leaving the audience unset keeps the exchange off, and nothing else enables
   it. [Run Nest from GitHub Actions](github-actions#for-operators-enable-ci-executions)
   has the operator checklist.

   Pick an audience unique to this deployment. GitHub lets any workflow request a
   token for any audience, so the audience together with the trust policy is what
   ties a token to this Nest.

3. Exchange the token in the workflow. The job needs `id-token: write` and nothing
   else:

   ```yaml
   permissions:
     contents: read
     id-token: write
   steps:
     - name: Get a Nest service session
       run: |
         oidc=$(curl -sSf -H "Authorization: Bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
           "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=https://auth.nest.example.org/workload" \
           | jq -r .value)
         nest=$(jq -n --arg t "$oidc" --arg p "$NEST_SERVICE_PRINCIPAL_ID" \
             '{token: $t, service_principal_id: $p}' \
           | curl -sSf -H 'Content-Type: application/json' --data @- \
             https://auth.nest.example.org/auth/workload/token | jq -r .access_token)
         echo "::add-mask::$nest"
         curl -sSf -H "Authorization: Bearer $nest" \
           https://auth.nest.example.org/api/workload/projects
   ```

   `NEST_SERVICE_PRINCIPAL_ID` is the principal's ID from `nest-db service-principal
   show nest-ci`. It's an identifier, not a secret.

## What a service session may call

| Route | Answer |
| --- | --- |
| `GET /auth/workload/session` | The session: principal ID, session ID, expiry. |
| `POST /auth/workload/logout` | Revokes the session. |
| `GET /api/workload/projects` | Projects where the principal holds `project.read`, with its grants. |
| `GET /api/workload/projects/<id>` | One of them. Any other Project is `404`, so a principal can't probe for Projects. |
| Any other `/api/...` route | `403` with `reason: service_principal`. No User API (Projects, invitations, Console, administration) accepts a service session. |
| `Execute`, `SubmitExecution` | With `run.submit` on the Project and this Controller's Platform, through the Execution Registry only. See [Run CI Executions on Slurm](#run-ci-executions-on-slurm). |
| `GetExecution`, `GetExecutionResult`, `GetExecutionLog` | Its own Executions, with `run.read`. Each allowed log read is recorded. |
| `CancelExecution` | Its own Executions, with `run.cancel`. |
| `ListExecutions` | Its own Executions in the `x-nest-project-id` Project on this Platform, with `run.read`. |
| `GetProjectLimits` | The limits of the `x-nest-project-id` Project on this Platform and its live use, with `run.read`. The use is the Project's total, every owner's Runs included; no Run or owner is named. See [Read the limits and current use](admission-limits#read-the-limits-and-current-use). |
| `ListEligibleProjects` | Projects where it holds `run.submit` on this Platform, the Provider accepts the Project and a mapped Mode A account resolves. The role is `service`. |
| `GetCapabilities` | The Controller's request features, with no grant needed. The SDK asks before it sends `time` or `nodes`. It reveals nothing about Projects or Platforms. |
| `SubmitJob`, `GetJobStatus`, `CancelJob` | `PERMISSION_DENIED`, `noninteractive_auth_unavailable`, whatever is granted. |
| `ExecuteDistributed`, `SubmitDistributed` | `PERMISSION_DENIED`, `noninteractive_auth_unavailable`, whatever is granted. A CI workload can't run a distributed (multi-node) call yet. |

A service principal is never a Project member and has no Project, Organization or
platform role. It can do only what a grant in force allows. A grant is in force
when it is active, on a live Project, and for a Platform capability, on an active
Platform still granted to that Project. Grants are read on every request, never
cached.

| Capability | Scope | Effect |
| --- | --- | --- |
| `project.read` | Project | Read the Project's name and the principal's grants. |
| `platform.read` | Project and Platform | Recorded; shown with the grant. |
| `run.submit` | Project and Platform | Submit Executions in the Project on that Platform. |
| `run.read` | Project and Platform | Read the status and result of the principal's own Executions there, and list them; read the Project's limits and total use. |
| `run.cancel` | Project and Platform | Cancel the principal's own Executions there. |

## Run CI Executions on Slurm

A service principal runs Executions much as a member does with `jobs:run`, with
these differences:

- **The operator opts in per Controller.** Set `NEST_SERVICE_EXECUTION=enabled`
  on the Controller that serves the Platform, next to `NEST_WORKLOAD_OIDC_AUDIENCE`.
  It defaults to `disabled`. Earlier releases accepted `run.*` grants as
  "recorded only", so a grant may predate this feature. Review the grants first (see
  [Upgrade and rollback](#upgrade-and-rollback)). While it is off, `Execute`,
  `SubmitExecution`, `GetExecution`, `GetExecutionResult`, `GetExecutionLog`, `CancelExecution`,
  `ListEligibleProjects`, `ListExecutions`, `GetProjectLimits` and `GetCapabilities` all refuse a service session with `PERMISSION_DENIED`
  and `noninteractive_auth_unavailable`, recorded in the audit log, and
  `hpc_authority` in `/api/workload/projects` is `false`. Every supported Compose
  file forwards it as `disabled` unless the deployment's environment sets it, and
  `nest-deploy-doctor.py preflight` fails (`service_execution`) when it is
  `enabled` without `NEST_WORKLOAD_OIDC_AUDIENCE`.
- **Grants decide, on every request.** `run.submit` is checked when the call
  arrives and again in the database transaction that records the attempt, which
  also locks the principal, its trust policy, its session and the grant. Revoking
  the grant, the trust policy, the session or the principal, an expired session,
  a deleted Project, a deactivated Platform or a Platform withdrawn from the
  Project refuses the next call. A revocation that races an admission waits for
  that attempt to commit, then refuses every later one. The database also refuses
  a service attempt that isn't `controller_owned` or whose grant isn't in force,
  whatever wrote it.
- **Its own Executions only.** A principal reads and cancels only the Executions
  it submitted, in Projects and on the Platform where it still holds `run.read` or
  `run.cancel`. Another principal's or a User's Execution is `NOT_FOUND`, the same
  answer as for an ID that doesn't exist. Project Owners and Admins may read a
  principal's Executions in their Project, like any member's. Nobody but the
  principal may cancel them.
- **Mode A, the mapped account, nothing else.** The Run uses the Controller's
  Mode A access to the served Platform and the Project's default mapped Slurm
  account. Naming another account, another Platform, `user_owned` authority or a
  batch script is refused. Nothing falls back to Mode B, to a person's binding,
  or to another account. The Controller needs the Execution Registry
  (`NEST_EXECUTOR=slurm`); a Controller without it refuses service Executions.
- **Attributed to the principal.** The Execution, its reservation and any
  cancellation name the service principal (`owner_service_principal_id`,
  `cancel_requested_by_service_principal_id`), never a User. Audit events leave
  `actor_user_id` empty, name the service session in `session_id`, and carry
  `principal_type: service` and `service_principal_id` in `details`. Allowed
  submissions (`run.submit`, `execution.admit`) and cancellations (`run.cancel`,
  `execution.cancel`) are recorded, as is every refusal, including refused reads
  (`run.read`), and every allowed log read (`GetExecutionLog`, `run.read` with
  `read: output`). The whole worker job log (`stream: worker`) is for Platform
  administrators, which a service principal never is (`platform_admin_required`). Allowed reads of an Execution's state or result
  (`GetExecution`, `GetExecutionResult`) are not, as for a User's.
- **Admission limits count per principal.** The per-owner limits
  (`NEST_LIMIT_ACTIVE_PER_USER` and the per-minute submission limit) count each principal's
  Executions on their own, apart from every User's. A pipeline's Runs never use a
  person's allowance, and a person's never block a pipeline. The Project and
  Platform limits count everyone's Runs together, principals included.

### From GitHub Actions

[Run Nest from GitHub Actions](github-actions) is the step-by-step guide for
users and operators. In short, the SDK authenticates as the principal when the job sets either
`NEST_SERVICE_TOKEN` (a service session an earlier step exchanged) or
`NEST_SERVICE_PRINCIPAL_ID` with `NEST_WORKLOAD_AUDIENCE`. With the second, the SDK
requests the job's GitHub OIDC token itself and exchanges it in memory. Either way
it needs `NEST_AUTH_URL` (or `NEST_PROFILE=hosted`): the token is sent only to the
Controller that origin pairs with, never written to a file and never logged. The
browser is never opened. Without `NEST_PROJECT_ID`, the SDK uses the only Project
the principal may run in, and refuses when there are none or several. It doesn't
read or save Project preferences.

```yaml
name: nest
on:
  push:
    branches: [main]
permissions:
  contents: read
  id-token: write   # the job's only credential: no secret is stored
jobs:
  train:
    runs-on: ubuntu-latest
    env:
      NEST_AUTH_URL: https://auth.nest.example.org
      NEST_CONTROLLER_ADDRESS: grpc.nest.example.org:443
      NEST_CONTROLLER_TLS: "true"
      NEST_SERVICE_PRINCIPAL_ID: 00000000-0000-0000-0000-000000000000  # not a secret
      NEST_WORKLOAD_AUDIENCE: https://auth.nest.example.org/workload
      NEST_PROJECT_ID: 11111111-1111-1111-1111-111111111111
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v6
      - run: uv run python train.py   # calls a @nest.remote function
```

Grant the principal what the pipeline needs, on the Platform the Controller
serves, and set `NEST_SERVICE_EXECUTION=enabled` on that Controller:

```bash
nest-db service-principal grant nest-ci --project-id "$PROJECT_ID" \
    --platform nano --capabilities run.submit,run.read,run.cancel \
    --operator ops --reason "CI training runs"
```

### Residual risks

- Whoever controls the trusted workflow file controls the principal's Runs, and
  those Runs execute as the Controller's Mode A HPC account. Protect the branch,
  review the workflow, and grant only the Projects the pipeline needs.
- A session stays valid until it expires (`NEST_WORKLOAD_TOKEN_TTL`, default 10
  minutes) unless revoked. A leaked token can submit within its grants until
  then. Revoke the session, policy or principal to stop it at once.
- Allowed state and result reads aren't audited. If a session leaks, the log
  shows what it submitted and cancelled, which job logs it read, and every
  refused call, but not which of its own Executions' states or results it read
  before it expired or was revoked.
- A principal's Executions that are already running keep running after a
  revocation, which stops new submissions, reads and cancels. No Project role
  may cancel them, so an operator stops them with `scancel` if needed.
- Per-principal limits mean several principals in one Project can together
  exceed what one User could run. The Project and Platform limits still bound
  the total.

## Revoke and audit

```bash
nest-db service-principal show nest-ci                  # policies, grants, live sessions
nest-db service-principal revoke-session SESSION_ID --operator ops --reason "leaked log"
nest-db service-principal revoke-grant GRANT_ID --operator ops --reason "project closed"
nest-db service-principal revoke-policy POLICY_ID --operator ops --reason "branch retired"
nest-db service-principal revoke nest-ci --operator ops --reason "pipeline removed"
nest-db service-principal prune                         # forget expired token uses
```

Revocation is final and nothing is deleted. Revoking a trust policy revokes the
sessions it issued. Revoking a principal revokes its policies, grants and sessions
in the same transaction. Principals, policies and grants are immutable apart from
revocation and a principal's two quotas, so to change anything else, revoke it and
create another. The database itself refuses changes that don't name an operator.

### Change a principal's quotas

A principal's quotas can be changed in place, for example when several workflow
runs of one repository overlap and the fifth is refused with `HTTP 429
session_quota`:

```bash
nest-db service-principal set-limits nest-ci --max-active-sessions 8 \
    --operator ops --reason "pull request runs overlap with pushes and the watcher"
nest-db service-principal set-limits nest-ci --max-exchanges-per-hour 120 \
    --operator ops --reason "hourly watcher plus CI"
```

`--max-active-sessions` is 1 to 100 and `--max-exchanges-per-hour` 1 to 10000; give
either or both. The change applies from the principal's next token exchange. A
lower limit ends no live session: sessions already issued run until they expire
or are revoked, and new exchanges are refused until the count drops below the
limit. A revoked principal's quotas can't change. Each change is recorded in the
security audit log as `service_principal.limits_changed`, with the old and new
values. A session quota bounds concurrent CI sessions only; what those sessions
may run on Slurm is still bounded by the Project's usage limits and the Platform's
ceilings.

A Project's Owners and Admins can also change `max_active_sessions`, up to
`NEST_SERVICE_SESSION_LIMIT_MAX`, in the Console for a principal that acts only in
their Project (see [Session limit](ci-access-approval#session-limit)).

The security audit log records each principal, policy and grant change
(`service_principal.*`, `workload_policy.*`, `service_grant.*`), each session
issued and revoked (`service_session.*`), each refused exchange of a token from a
trusted repository (`workload.exchange`, with the failed checks by name), each
refused request of a service session, each allowed submission, cancellation and
Project listing or read, and each allowed Execution log read (`run.read` with
`read: output`). Allowed state and result reads (`GetExecution`,
`GetExecutionResult`) aren't recorded, as for Users. These records leave `actor_user_id`
empty, because no User acted. They name the service session in `session_id` and
the principal in `details`. Tokens and claim values are never recorded. A
token that fails verification, or whose repository no policy of the principal
trusts, is only logged. Anyone can mint a validly signed GitHub token for a
repository of their own, so such tokens must not be able to fill the database.

## Upgrade and rollback

`nest-db upgrade` applies `0020_service_principals`. It only adds tables, changes
no existing row, and creates no principal, so nothing changes until an operator
creates one and sets `NEST_WORKLOAD_OIDC_AUDIENCE`.

`0029_service_principal_limits` lets an operator change a principal's
`max_active_sessions` and `max_exchanges_per_hour` with `nest-db service-principal
set-limits`; every other column stays immutable. It changes no row. Once it is
applied, the previous version refuses to start, so deploy the new version right
after the upgrade; rolling back means restoring the backup taken before it, as
for [0028](database#0028-slurm-account-partitions).

`0026_service_principal_executions` lets an Execution, its
reservation and a cancellation name a service principal instead of a User, with
exactly one owner per Execution, and adds the database check on service
attempts. Every existing row names a User and is unchanged.

Upgrading alone runs nothing as a principal. Earlier releases already accepted
`run.submit`, `run.read` and `run.cancel` grants and documented them as
"recorded only", so a database may hold such grants from before service
Executions existed. They give no HPC authority until
an operator sets `NEST_SERVICE_EXECUTION=enabled` on the Controller. Before you
enable it, list the active grants that carry a `run.*` capability, and revoke any
that weren't meant as Mode A authority on that Platform:

```sql
SELECT g.id, p.name AS principal, g.project_id, g.platform_id, g.capabilities,
       g.created_at
FROM service_principal_grants g
JOIN service_principals p ON p.id = g.service_principal_id
WHERE g.status = 'active' AND p.revoked_at IS NULL
  AND g.capabilities && ARRAY['run.submit', 'run.read', 'run.cancel']::text[]
ORDER BY g.created_at;
```

To stop CI Executions without a rollback, set `NEST_SERVICE_EXECUTION=disabled`
(or unset it) and redeploy, or revoke the grants.

- **Turn the exchange off** by unsetting `NEST_WORKLOAD_OIDC_AUDIENCE` and
  redeploying. `/auth/workload/token` then answers `404` and every service token
  is refused as unknown, sessions that haven't expired yet included: `401` over
  HTTP and `UNAUTHENTICATED` over gRPC, with nothing written to the database.
  Revoke the principals
  as well if they shouldn't come back when the exchange is enabled again.
- **Roll the Controller back** as for any migration: restore the backup taken
  before `nest-db upgrade` and deploy the previous image (see
  [Store Controller records in PostgreSQL](database)). Nest has no down-migrations,
  and an older Controller refuses to start on a schema with a migration it lacks.
