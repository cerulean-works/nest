# Request CI access for a Project

A GitHub Actions workflow can run work in a Project as its own *service
principal*: not a person's account, and with no stored secret. GitHub signs a
token for each run, and Nest accepts it only from the repository, branch or tag,
workflow file and events you name. As a Project's Owner or Admin, you request
this in the Console. A platform administrator reviews and approves it.

This page covers the request and the workflow file the Console gives you. How the
SDK uses it in a job, and what a pipeline can and can't do, is in
[Run Nest from GitHub Actions](github-actions). How it works underneath is in
[Authenticate CI workloads with GitHub Actions OIDC](workload-identity).

## Before you start

- You need the **Owner** or **Admin** role in the Project. Members and Viewers
  don't see *CI access*, and the server refuses their requests.
- The Nest you use must have CI access turned on. If it isn't, the page says
  *CI access isn't enabled on this Nest* and names what's off. Ask its operator.
- For the workflow to submit runs, the Project needs a Platform granted. A
  platform administrator grants it.

## Request access

Open the Project in the Console and choose **CI access** in the sidebar
(`/console#/projects/<id>/ci-access`), then fill in the form:

| Field | What to enter |
| --- | --- |
| Repository | `owner/name`, as on GitHub. |
| Repository ID, Owner ID | GitHub's numeric IDs. Choose **Look up IDs** and Nest asks GitHub's public API for you. |
| Branch or tag | One exact ref: `refs/heads/main` or `refs/tags/v1.0`. No wildcards. |
| Workflow file | Its path in the repository, such as `.github/workflows/nest.yml`. |
| Runs when | `push`, `workflow_dispatch`, `schedule` and `release`. Pull requests are never allowed: code from a fork must not run with the Project's access. |
| The workflow can | `project.read`, `run.submit`, `run.read` and `run.cancel`. Choose only what the pipeline needs. |
| Platform | Where its runs go. Needed for any `run.*` capability. Only Platforms granted to the Project are offered. |
| Note for the approver | Optional: why you need it. |

Nest trusts the numeric IDs, not the name. A repository that is renamed, or a
deleted repository whose name someone else takes, keeps or loses its ID, so the
name alone could point at someone else's code. If GitHub can't be asked (the
lookup is off on this Nest, or GitHub doesn't answer), the page shows a command
to run with the [GitHub CLI](https://cli.github.com/) and paste from:

```bash
gh api repos/OWNER/NAME --jq '.id, .owner.id'
```

It prints the repository ID, then the owner ID. If GitHub does answer and its IDs
differ from the ones you pasted, Nest refuses the request rather than choose
between them.

**A pending request grants nothing.** It waits 14 days for a platform
administrator, then expires. A Project can hold up to 10 requests that are
waiting or active at once. You can withdraw a request while it waits.

## Use the workflow

Once approved, the request's status is *Active*. Open it from the list to see
its **Workflow**: a complete `.github/workflows/...` file to copy, with this Nest's
address, audience, the service principal's ID and the Project's ID filled in.
None of these is a secret. The file asks GitHub for `id-token: write`, which is
the job's only credential, and never holds a token.

Commit it at the path you requested, on the branch or tag you requested. Edit the
steps to run your own code; keep the `on:`, `permissions:` and `env:` sections as
they are, or the run won't match what was approved. If the file has a line
saying to ask your Nest operator for the gRPC gateway, this Nest doesn't publish
one the Console knows: ask for it and fill it in.

The same page lists the latest runs that signed in (when, which run, and from
which commit) and the Executions they started in this Project.

## Run several workflows at once

Each run signs in with its own session, and a principal holds 4 at once by
default. If runs are refused with `session_quota`, choose **Change** next to the
principal under **Service principals** on the *CI access* page. See
[Session limit](ci-access-approval#session-limit) for the bounds.

## Stop access

Choose **Revoke** on an active request, with a reason. Its grant on this Project
ends at once: the next request the workflow makes in this Project is refused, even
with a session it already holds. Its service principal, trust policy and sessions
end too, unless an operator also gave that principal access to another Project:
revoking from one Project never takes away access in another, which only a
platform administrator or the operator can do. Runs already queued or running on
the cluster keep running.

Revoking is final. To allow the workflow again, make a new request. To change
anything about an approved request (another branch, another capability), make a
new request and revoke the old one once the new one is approved.

A platform administrator can also reject your request, or revoke it later. Each
request's page shows who decided and why.

An approved request shows *Approved, not active* when it can't be used now, and
its page says why: its service principal, trust policy or grant was revoked with
`nest-db service-principal`, or CI access was turned off on this Nest.

The form warns about a combination GitHub never signs: `schedule` runs only on
the repository's default branch, and `release` runs on the release's tag, so a
scheduled workflow pinned to a tag, or a release workflow pinned to a branch, is
accepted but never signs in.

## What is recorded

Each request, approval, rejection, withdrawal, expiry and revocation is in the
[security audit log](audit-log) as `ci_access.<status>`, with who did it, the
reason, the repository's IDs and what was created. Approval also records the
service principal, trust policy and grant, as `service_principal.created`,
`workload_policy.created` and `service_grant.created`, exactly as when an
operator creates them with `nest-db service-principal`.
