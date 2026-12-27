# Run Nest from GitHub Actions

A GitHub Actions job can run your `@nest.remote` functions on Slurm without
`nest login`, a browser, or a stored secret. The job proves which workflow run it
is with GitHub's short-lived OIDC token. The SDK exchanges that token for a Nest
**service session** that lasts minutes, and your calls run as a **service
principal**, a non-human Nest identity the operator set up for this pipeline.

This page has two parts:

- [For users](#for-users-set-up-your-workflow): what to ask the operator for, the
  workflow file, and what the refusals mean.
- [For operators](#for-operators-enable-ci-executions): the checklist that turns
  the feature on, verifies it and rolls it back.

[Authenticate CI workloads with GitHub Actions OIDC](workload-identity) is the
full reference: exactly how a token is checked, what a service session may call,
the audit records, and the residual risks.

## For users: set up your workflow

### Ask the operator for a service principal

Nothing here is self-service. Send the operator of the Nest deployment you use:

| You send | Example (placeholders) |
| --- | --- |
| The Project the pipeline runs in | `11111111-1111-1111-1111-111111111111` |
| The repository, by name and numeric IDs | `example-org/pipeline`, repository ID `100000001`, owner ID `200000001` |
| The branch or tag ref | `refs/heads/main` |
| The workflow file | `.github/workflows/nest.yml` |
| The triggering events | `push` (also possible: `workflow_dispatch`, `schedule`, `release`) |
| The deployment environment, if the job uses one | `production`, or none |
| The capabilities | `run.submit,run.read,run.cancel` |

Get the numeric repository and owner IDs with the GitHub CLI. They are pinned in
the trust policy, so a repository that is renamed, transferred, or deleted and
recreated no longer matches:

```bash
gh api repos/OWNER/NAME --jq '.id, .owner.id'
```

The operator sends back two values. Neither is a secret, so they can go straight
into the workflow file:

- The **service principal ID**, a UUID, for `NEST_SERVICE_PRINCIPAL_ID`.
- The **audience**, for `NEST_WORKLOAD_AUDIENCE`. It is the Controller's
  `NEST_WORKLOAD_OIDC_AUDIENCE`, such as `https://auth.nest.example.org/workload`.

You also need the deployment's sign-in origin (`NEST_AUTH_URL`) and gRPC address
(`NEST_CONTROLLER_ADDRESS`), the same ones you use on your own machine.

Each Nest deployment has its own database, audience, origin and gRPC address. A
principal made on the Main (development) deployment doesn't exist on the Release
deployment, and a token minted for one audience is refused by the other. To run
against both, ask for a principal on each and use each deployment's own values;
[Install and update Nest](installation) says which deployment each Nest version
pairs with.

### Write the workflow

The job needs `id-token: write`, so it can ask GitHub for its OIDC token, and no
stored secret at all. The SDK requests the token for `NEST_WORKLOAD_AUDIENCE`,
exchanges it in memory, and never writes or logs it:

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

Your project installs Nest as it does on your machine, through its own
`pyproject.toml` and `uv.lock`. Without `NEST_PROJECT_ID`, the SDK uses the only
Project the principal may run in, and refuses when there are none or several. The
SDK doesn't read or save Project preferences in CI, and never opens a browser.

The trust policy must match the run exactly: the repository and its numeric IDs,
the ref, the workflow file, the environment and the event. A run from another
branch, another workflow file or another event is refused, even in the same
repository.

### Which triggers can be trusted

Only events that someone outside the repository can't cause:

| Event | Allowed |
| --- | --- |
| `push` | Yes, the default. |
| `workflow_dispatch` | Yes. |
| `schedule` | Yes. |
| `release` | Yes. |
| `pull_request`, `pull_request_target`, `workflow_run`, `issue_comment`, any other | No. |

Pull requests can't be trusted. A `pull_request` run checks out code the
pull request's author wrote, on a `refs/pull/...` ref. And GitHub runs
`pull_request_target`, `workflow_run` and `issue_comment` workflows in the base
repository's context, on its default branch: a run a fork's pull request triggers
carries exactly the `ref` and `workflow_ref` of a trusted push. Only the event
tells them apart, so Nest refuses every event a fork could cause.

The event alone isn't enough, either. A trusted `push` or `workflow_dispatch` run
that checks out and runs a pull request's code hands that code your session.
Protect the branch, review changes to the workflow, and keep the Nest step in a
workflow that runs only reviewed code.

### Limits

- **One node per call.** `ExecuteDistributed` and `SubmitDistributed` refuse a
  service session, so a CI job can't run a multi-node (`nodes=` greater than 1)
  function yet.
- **Mode A only.** Every Run uses the Controller's Mode A HPC access and the
  Project's default mapped Slurm account. A CI job can't use your own HPC
  identity (Mode B), name another Slurm account or Platform, or submit a batch
  script.
- **Admission counts per principal.** The per-owner limits count the principal's
  Runs on their own, apart from every person's. The Project and Platform limits
  count everyone's Runs together, so a busy Project can still make a pipeline
  wait or be refused. `nest limits` (with the `run.read` grant) shows both
  before the pipeline submits.
- **Own Executions only.** The principal reads and cancels only the Executions it
  submitted itself.
- **Sessions are short.** A service session lasts the deployment's
  `NEST_WORKLOAD_TOKEN_TTL` (10 minutes by default) and is never refreshed. The
  SDK exchanges a fresh OIDC token shortly before it expires, so a long job keeps
  working as long as GitHub still issues it tokens.

### Common refusals

The SDK raises `AuthenticationRequiredError` for a refused exchange, with the HTTP
status and the reason. Server answers never say which check failed, so compare
the run with what you sent the operator.

| You see | What it means |
| --- | --- |
| `give the job permissions: id-token: write` | The job can't request an OIDC token. Add `id-token: write` to the job's or workflow's `permissions`. |
| `NEST_SERVICE_PRINCIPAL_ID and NEST_WORKLOAD_AUDIENCE must be set together` | Set both, or neither. |
| `A CI service identity needs NEST_AUTH_URL` | Set `NEST_AUTH_URL` to the deployment's sign-in origin (or `NEST_PROFILE=hosted`). |
| `HTTP 404` | The deployment hasn't enabled the token exchange (`NEST_WORKLOAD_OIDC_AUDIENCE` is unset), or `NEST_AUTH_URL` names the wrong origin. |
| `Nest at … answered … with a redirect` | The SDK doesn't follow it. Check that `NEST_AUTH_URL` is the deployment's exact sign-in origin, with `https://`. |
| `HTTP 401, invalid_token` | The token failed verification: usually the wrong `NEST_WORKLOAD_AUDIENCE`, or a token that expired while the job waited. |
| `HTTP 401, replayed` | That OIDC token was already exchanged. Let the SDK request a fresh one; don't reuse a token across steps. |
| `HTTP 403, not_trusted` | No active trust policy of that principal matches this run: check the repository IDs, ref, workflow file, environment and event, and that the principal ID is right. |
| `HTTP 429, exchange_quota` or `session_quota` | The principal has too many live sessions or exchanged too often this hour. Run fewer parallel jobs, or ask the operator to raise its quotas (`nest-db service-principal set-limits`, see [Change a principal's quotas](workload-identity#change-a-principals-quotas)). |
| `PERMISSION_DENIED`, `noninteractive_auth_unavailable` | The deployment hasn't enabled CI Executions (`NEST_SERVICE_EXECUTION`), or the call is one a service session can never make (a multi-node call, `SubmitJob`, raw Slurm job operations). |
| `NOT_FOUND` | No grant in force for this Project and Platform (`run.submit`, `run.read` or `run.cancel`), or an Execution the principal didn't submit. |
| `PERMISSION_DENIED`, `provider_denied` | The Platform's Provider doesn't accept this Project. Ask the operator. |
| Refused for no or several Projects | Set `NEST_PROJECT_ID` to the Project the principal was granted. |

## For operators: enable CI Executions

CI Executions are off by default, and stay off until an operator opts in on a
Controller. Every supported Compose file (`compose.yaml`, `compose-nop.yaml`,
`compose.tailscale-shared.yaml` and `compose.dokploy.yaml`, and
`compose.tailscale.yaml` through `compose.yaml`) forwards
`NEST_WORKLOAD_OIDC_AUDIENCE`, `NEST_WORKLOAD_TOKEN_TTL` and
`NEST_SERVICE_EXECUTION` to the Controller. The audience is empty and
`NEST_SERVICE_EXECUTION` is `disabled` by default, so a redeploy changes nothing
until you set them.

On a shared deployment (Main or Release), enabling this is a change to a live
environment. Get its owner's approval first.

1. **Check the prerequisites.** The Controller needs Google sign-in (the auth
   listener serves the exchange), `NEST_DATABASE_URL`,
   `NEST_CONTROLLER_AUTH=session`, the Execution Registry (`NEST_EXECUTOR=slurm`)
   and Mode A access to the Platform. Run `nest-db upgrade` so the schema has the
   service principal tables.
2. **Review existing grants.** Grants recorded by older Nest versions may carry `run.*`
   capabilities that become HPC authority once you enable this. List and revoke
   what wasn't meant (the query is in
   [Upgrade and rollback](workload-identity#upgrade-and-rollback)).
3. **Create the principal**, one per pipeline:

   ```bash
   nest-db service-principal create nest-ci --operator ops --reason "CI for pipeline"
   nest-db service-principal show nest-ci   # its ID, for NEST_SERVICE_PRINCIPAL_ID
   ```

4. **Trust exactly one workflow**, with the values the user sent and this
   deployment's audience:

   ```bash
   nest-db service-principal trust nest-ci \
       --audience https://auth.nest.example.org/workload \
       --repository example-org/pipeline --repository-id 100000001 \
       --repository-owner-id 200000001 \
       --ref refs/heads/main --workflow .github/workflows/nest.yml --event push \
       --operator ops --reason "pushes to main only"
   ```

5. **Grant what the pipeline needs**, on the Platform this Controller serves:

   ```bash
   nest-db service-principal grant nest-ci --project-id "$PROJECT_ID" \
       --capabilities project.read --operator ops --reason "read Project metadata"
   nest-db service-principal grant nest-ci --project-id "$PROJECT_ID" \
       --platform nano --capabilities run.submit,run.read,run.cancel \
       --operator ops --reason "CI training runs"
   ```

6. **Set the audience and turn execution on** in the deployment's environment
   (Dokploy's Environment panel, or `.env` for Compose). Pick an audience unique
   to this deployment; Main and Release each use their own:

   ```bash
   NEST_WORKLOAD_OIDC_AUDIENCE=https://auth.nest.example.org/workload
   NEST_SERVICE_EXECUTION=enabled
   ```

7. **Check, then redeploy.** The doctor's `service_execution` check fails on any
   workload setting the Controller would refuse to start with:
   `NEST_SERVICE_EXECUTION` misspelt or `enabled` without an audience, an audience
   that isn't 1 to 255 printable ASCII characters, `NEST_WORKLOAD_TOKEN_TTL`
   outside 60 to 3600 seconds, or a missing `NEST_DATABASE_URL`,
   `NEST_GOOGLE_CLIENT_ID` or session authentication:

   ```bash
   python3 scripts/nest-deploy-doctor.py preflight --project APP --env-file .env
   ```

   Redeploy only when it reports `PASS service_execution` and no other check
   fails. A PASS covers the settings only: the schema, the Execution Registry,
   Mode A access and the grants are what steps 1 to 5 and step 8 check.
8. **Verify with one read-only call** from the trusted workflow, before any Run.
   An exchange followed by a Project listing touches no HPC resource. Every
   token goes through the environment or standard input, never a command's
   arguments, so other processes on a shared self-hosted runner can't read it
   from the process list:

   ```yaml
   - name: Check the Nest service session
     run: |
       oidc=$(printf 'header = "Authorization: Bearer %s"\n' "$ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
         | curl -sSf --config - "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=$NEST_WORKLOAD_AUDIENCE" \
         | jq -r .value)
       nest=$(oidc="$oidc" jq -n '{token: env.oidc, service_principal_id: env.NEST_SERVICE_PRINCIPAL_ID}' \
         | curl -sSf -H 'Content-Type: application/json' --data @- \
           "$NEST_AUTH_URL/auth/workload/token" | jq -r .access_token)
       echo "::add-mask::$nest"
       printf 'header = "Authorization: Bearer %s"\n' "$nest" \
         | curl -sSf --config - "$NEST_AUTH_URL/api/workload/projects"
   ```

   Each listed Project shows `hpc_authority: true` once execution is enabled and
   the principal holds a `run.*` grant there. Then let the user run their workflow.

**Roll back** by setting `NEST_SERVICE_EXECUTION=disabled` and redeploying. Every
execution call then refuses a service session, and nothing else changes: the
principal, its trust policies, grants and the exchange stay as they were. To stop
one pipeline without a redeploy, revoke its grant, trust policy or principal
instead; that takes effect on the next request. To turn the exchange off too,
also unset `NEST_WORKLOAD_OIDC_AUDIENCE` (see
[Upgrade and rollback](workload-identity#upgrade-and-rollback)).
