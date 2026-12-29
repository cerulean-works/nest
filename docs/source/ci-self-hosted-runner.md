# Run CI on a self-hosted runner

> **Not in use.** Trusted runs use Evergreen CI, and no workflow asks for this pool any
> more. This page and `scripts/ci-runner/` describe the pool as it was;
> `NEST_CI_SELF_HOSTED` has no effect. To choose where CI runs, see
> [Where CI runs](developing#where-ci-runs).

Nest's trusted CI can run on a dedicated self-hosted machine instead of
GitHub-hosted runners, which shortens the test shards and avoids queueing. The
repository is public, so the design keeps untrusted code off that machine. Fork pull
requests run only on GitHub-hosted runners, and so does every job that publishes or
holds a deployment credential. Three layers enforce that, described in
[Trust boundary](#trust-boundary).

This page is for the operator who sets up the machine and for maintainers who turn
the pool on or off. The routing lives in `.github/workflows/ci-route.yml`; the host
kit in `scripts/ci-runner/`.

## What runs where

One `route` job per workflow run decides, once, where that run's jobs go. Its output
is the `runs-on` of the jobs below. The route keeps the workflows in the repository
from asking for the pool on an untrusted event. It is not a security boundary on its
own: a pull request runs the workflow files of its own merge commit, so a fork could
edit them. The pool refuses such jobs (see [Trust boundary](#trust-boundary)).

| Workflow | Jobs that can use the pool | Stays on GitHub-hosted runners |
| --- | --- | --- |
| Tests | `test (3.14, shard N/4)` | `coverage`, `windows-locks` |
| Code Quality | `Lint, Format and Type Check` | |
| Console | `Check, test and build the Console` | |
| Controller container | `smoke (...)`, every group | `test` (the summary check) |
| Docs, HPC runtime image, Release | none | everything: they publish, deploy or hold `packages: write` / `id-token: write` |

A run uses the pool only when the repository variable `NEST_CI_SELF_HOSTED` allows
it and the event is trusted:

| Event | `NEST_CI_SELF_HOSTED` unset or `false` | `dispatch` | `true` |
| --- | --- | --- | --- |
| Push to `dev`, `main` or `release` | GitHub-hosted | GitHub-hosted | **pool** |
| Pull request from a branch of this repository | GitHub-hosted | GitHub-hosted | **pool** |
| Pull request from a fork | GitHub-hosted | GitHub-hosted | GitHub-hosted |
| Manual run (`workflow_dispatch`, needs write access) | GitHub-hosted | **pool** | **pool** |
| Tag push, other branches, scheduled runs, any other event | GitHub-hosted | GitHub-hosted | GitHub-hosted |

Any value other than exactly `true` or `dispatch` counts as off. A pull request
counts as a fork's when its head repository is not `cerulean-works/nest`, including
when the fork was deleted. The pool's label set is `self-hosted, linux, x64, nest-ci`;
no workflow asks for bare `self-hosted`.

`tests/test_ci_routing.py` runs the route job's own script against these cases. It
also checks that only the jobs in the table use the route, that none of them has a
write permission, an environment or a secret, that the publishing workflows never
mention the pool, and that the routed jobs bind no fixed host port or container name.

With the variable off, the only change from before is the `route / route` job
(a few seconds on a GitHub-hosted runner) and the new manual-run trigger of Tests,
Code Quality and Console.

## Turn the pool on, or fall back

Set the variable under **Settings → Secrets and variables → Actions → Variables**, or:

```bash
gh variable set NEST_CI_SELF_HOSTED --repo cerulean-works/nest --body dispatch  # try it
gh variable set NEST_CI_SELF_HOSTED --repo cerulean-works/nest --body true      # use it
gh variable set NEST_CI_SELF_HOSTED --repo cerulean-works/nest --body false     # fall back
```

**Before using it**, set `dispatch` and start each workflow by hand on the pool,
for example from a branch of this repository:

```bash
for workflow in tests.yml code-quality.yml console.yml controller-image.yml; do
  gh workflow run "$workflow" --repo cerulean-works/nest --ref dev
done
```

Compare the runs with the last GitHub-hosted runs of the same commit. Run all four
twice at the same time to check that concurrent runs don't collide. Set `true`
once they pass.

**To fall back** when the machine is down or misbehaving, set `false`. The setting
applies to runs that start afterwards. Jobs already waiting for the pool keep
waiting, so cancel those runs and re-run them; they then route to GitHub-hosted
runners.

## Trust boundary

Three required layers keep untrusted code off the machine. No single one of them
may be all that stands in the way.

1. **The pool's job check: root accepts a job only on a positive verdict.** See
   [The job check](#the-job-check).
2. **Fork pull request approval.** The repository requires approval for every
   external contributor's workflow runs. A maintainer must never approve a fork pull
   request that changes anything under `.github/`.
3. **Runner scoping.** The runners register only in an organization runner group
   limited to this repository, so no other repository's workflows can use them.
   `setup-runners.sh` refuses a group that isn't, and every runner start checks it
   again.

Set the approval policy once:

```bash
gh api -X PUT repos/cerulean-works/nest/actions/permissions/fork-pr-contributor-approval \
  -f approval_policy=all_external_contributors
```

That is **Settings → Actions → General → Approval for running fork pull request
workflows from contributors → Require approval for all external contributors**. The
runner group is described in [Install](#install).

### The job check

A job on the pool runs only if root on the host accepts it, and root accepts a job
only on a positive verdict: its own decision from GitHub's record of the job, and
then the gate's `accept`. Every way a check can fail, refuse, hang, crash, be killed or never start
ends with the container destroyed.

**What a job must be.** `check-job.sh` reads the job's event from what the runner
sets from GitHub's job message (`GITHUB_EVENT_NAME`, `GITHUB_REF`,
`GITHUB_REPOSITORY`, `GITHUB_REPOSITORY_ID` and the payload at `GITHUB_EVENT_PATH`),
and the allowed repository, by name and numeric ID, from a root-owned file next to
it. It accepts only:

- a push to `dev`, `main` or `release`, whose payload names that ref;
- a pull request whose head and base repository are `cerulean-works/nest`, by ID and
  by name, and whose head is not a fork;
- a manual run (`workflow_dispatch`), whose payload names its ref.

For each of these, the payload must exist, parse, and name this repository by ID and
name. It refuses everything else, including `pull_request_target`, `workflow_run`
and scheduled runs: the route never sends a scheduled run to the pool, so the check
refuses one on purpose.

**On the host: root holds the job until it is accepted.** Root's
`nest-ci-runner@N` unit watches its container from outside, and decides on its own:

1. **It sees the job start itself**: the runner's `Runner.Worker` process appearing
   among the container's processes, found from the host every 0.1 s. Nothing the job
   or the gate says tells it that. If root can't tell (it can't see the container's
   processes, or the search fails), it treats the job as started and not accepted,
   and kills the container.
2. **It stops the worker (`SIGSTOP`) the moment it sees it.** The runner is still
   setting up the job then. The job-started hook comes after that, and the steps
   after the hook.
3. **It decides on the job from GitHub's record alone**, which doesn't come from the
   container, so no step can change it. Among the repository's runs not yet
   completed, it finds the one in-progress job on this runner, by the registration's
   ID and name. It releases the worker (`SIGCONT`), so the hook can run, only if that
   job's run is all of:
   - not completed: `in_progress`, `queued`, `waiting`, `pending` or `requested`.
     While any job of a run still waits for a runner, GitHub lists the whole run as
     `queued`, even with the runner's job in progress, so the run's status alone
     says nothing; the job's does;
   - in `cerulean-works/nest`, by ID and name;
   - from `cerulean-works/nest` itself, by ID and name, and not from a fork. A
     fork's run, or one waiting for an approval, is never accepted. With the head in
     the repository, a pull request's branch, a push and a manual run all come from
     someone with write access to it;
   - a push to `dev`, `main` or `release`, a pull request or a manual run;
   - for a push, of a commit on that branch. A run's record names a push to a tag
     `dev` the same way as one to the branch `dev`, so root asks GitHub for the
     branch's tip and compares: the run's head must be the tip, or behind it.

   Any other job kills the container at once, and so does a lookup that fails or is
   ambiguous (more than one job on the runner, in one run or across runs).

   Root asks at once, then 2, 6 and 14 s into the hold (`ASK_DELAYS`), so at most
   four lookups for a held job. Each lookup lists the runs of each of those five statuses at
   once, together with the first 30 of the newest runs of any status: measured
   live, GitHub's lists by status leave a run out of all five for up to 17 s while it
   moves between `queued` and `in_progress`, and the newest runs kept it every time.
   It merges them by run ID, keeping those not completed (a run can move on between
   the calls; all its copies, completed ones included, must agree on everything
   root reads), then reads their jobs
   eight at a time, so it
   takes a few round trips however many runs are active. Nothing is kept from one
   lookup to the next: GitHub may list a run's new job after the run's other jobs.
   Each list of runs and each run's list of jobs must be whole and in the form
   GitHub documents. A page with fewer than 100 entries is the whole list, even
   if its `total_count` says otherwise: GitHub's count can lag behind its list. A
   full page needs the next one, five pages at most; past that, or if a page fails,
   the lookup has no answer. The newest runs are one page of 30 (`NEWEST_PER_PAGE`),
   read only to add runs the other lists may have left out, and checked the
   same way; that page is normally full, and a full one is no reason to read on. Every run must be an object with a numeric ID and every field root reads, present and of
   its type, its repository and head repository each an object with a numeric ID, a
   name and a fork flag, null only where GitHub documents it (`head_branch`, and
   `head_repository` for a fork since deleted, whose run is never trusted); and
   every job an object with numeric job and run IDs, a status, and a runner ID and
   name that are present, set or null. A job in progress must have both its runner's
   ID and name: one without them may be the runner's own job. Every entry is
   checked, whichever run is the runner's: one that isn't so makes the lookup
   inconclusive, never "no job in this run", and root asks again until the deadline
   below, and kills the container there. The journal names the list and the check
   that made a lookup inconclusive or failed (say, *the queued runs, page 1: a run
   without an event*), never the data. Everything `check-job.sh` checks is
   checked here first, so a hook that dies after the release can't let a job root
   hasn't vetted run. Every call to GitHub ends by the deadline below, and root checks
   the deadline again right before it releases the worker: a record that comes late
   releases nothing. During the hold, each try of a call is limited to 4 s
   (`HOLD_CALL_SECONDS`; the slowest list seen live took 3.5 s): a try that gets no
   answer in time, loses its connection or gets a 408 or 5xx is tried again, alone
   and on a new connection (a new curl), until the deadline, while the lists that
   already answered are kept. So one stalled call no longer uses up the hold (in the
   third live acceptance, one list never answered and the job was refused at 20 s).
   A list that never answers ends the lookup at the deadline, and the job is
   refused there. What bounds each wait in a hold: a try, name lookup and connection
   included, by curl's `--max-time` (4 s at most, and never past the deadline) and
   `timeout` a second after it; a retry's pause, a second, only after a quick
   failure and within the deadline; a rate limit by the rule below (no call, and a
   refusal if it outlasts the hold); the host's own commands by `COMMAND_SECONDS`.

   Every lookup is one line in the journal: its result (*no job on the runner yet*
   included), how long it took, and for each list how its calls went: `200`,
   `304` (unchanged, from the kept answer), `timeout` or `dropped`, joined by `+`
   when it was tried again and by `/` between pages; for example *lookup 1, 4.6 s:
   a trusted event; calls: in_progress timeout+200, queued 304, …, jobs 304*. The
   run IDs and the data stay out. Nor does root release the worker before it has recorded,
   whole, what it needs to confirm the container's end later: the container init
   process's PID, start time and cgroup (see below). It records them while it holds
   the worker, completing or replacing a partial record on each try, and at the
   deadline refuses a job it still lacks them for.
4. **The gate stops the worker again and sends `accept`** with this job's token (see
   below). Root resumes the worker, and the job's steps start, only for that
   `accept`, as the first message from the container. A refusal, a wrong, missing or
   replayed token, an `accept` before the release, or any second message kills the
   container.
5. **Bounds.** GitHub's trusted event must come within `HOLD_SECONDS` (20 s by
   default, 23 s at most) of the job's start, and the `accept` within
   `ACCEPT_SECONDS` (60 s by default) of the release. Otherwise root kills the
   container. The hold stays below 30 s because of the runner's listener (see
   below).

**GitHub's API budget.** GitHub allows 5000 calls an hour per user, across all of
that user's tokens, and the pool's token shares its user with other automation. With
8 active runs, a lookup makes 14 calls: the five lists by status and the newest
runs (6), then each run's jobs (8); a push to `dev`, `main` or `release` adds 2 (the
branch and the compare). A held job takes one lookup when GitHub already records it,
and four at most: 56 calls (64 for such a push). Registering and removing the
runner add 3. For 60 pool jobs an hour that is about 1000 calls an hour when each job
is found at once, and about 3500 at worst. Each GET asks with the ETag of GitHub's
last answer to it, kept on the host for an hour under `/run/nest-ci-runner/api-cache/`
and shared by the runners: GitHub answers 304 when nothing changed, which doesn't
count against the limit (checked live: `X-RateLimit-Used` unchanged), and root uses
the answer it kept. Only GitHub's own answers are kept, and reused only on its 304.
At most 8 of a lookup's calls run at once, 32 for four runners holding at once
(GitHub allows 100).

A try that stalls or fails adds calls. One stalled call, tried again, adds one. In
the worst case, GitHub fails every call at once with a 5xx for the whole hold:
each of at most 8 calls in flight is then tried about once a second, so a held job
can take up to about 160 calls in 20 s (about 185 at 23 s), against 64 when GitHub
answers. If GitHub counts such failures against the limit, an hour of them for 60
jobs would be far more than the 5000 the pool shares: the pool would then be
rate-limited and refuse jobs (the rule below), never release one.

A rate-limited answer (429, or 403 with `X-RateLimit-Remaining: 0`, a
`Retry-After`, or a message saying so) is its own case: root never retries it, and
records until when (from `Retry-After`, else `X-RateLimit-Reset`, else a minute; an
hour at most) in `/run/nest-ci-runner/rate-limited-until`. Until then no runner
calls GitHub. A held job whose limit ends past the hold's bound is refused at once
(*GitHub rate-limits the credential, until …, past the hold's 20 s*); one that ends
within it is asked again then. A runner doesn't register while the limit lasts: it
waits a minute at most, stops and is started again. A registration it couldn't
delete waits too, without counting a try. No answer, 408 and 5xx are asked again,
three tries at most outside a hold, within the deadline; during a hold, as often as
the deadline allows (above).

**Why the hold stays below 30 s.** In the live acceptance, three held jobs ended
30.5 s after root stopped their workers: the listener removed its registration and
exited 0, and GitHub kept each job in progress with no runner; four other jobs were
held for 60 s without it. The runner's logs were lost with the containers, so the
cause is not confirmed. The likely one, from the runner's source (`JobDispatcher`
in actions/runner 2.339.1): the listener starts the worker, then sends it the job
over a pipe, and gives up if the send doesn't finish within 30 s
(`GITHUB_ACTIONS_RUNNER_CHANNEL_TIMEOUT`, 30 to 300 s). It then kills the worker and,
since the job never ran, reports no result. A worker stopped before it read its job
can't finish that send; one that read it first can be held longer, which would
explain the jobs that weren't affected. Either way, `HOLD_SECONDS` ends the hold
first, and a lookup takes a few seconds. It is at most 23: a call that hangs ends up
to a second past the hold's bound (`timeout --kill-after=1`), so the hold lasts
about 24 s at most, below 25 s and well below the listener's 30 s.

Killing the container destroys it. The unit then deletes the runner's registration
and starts a fresh runner. If GitHub doesn't delete a registration (any answer but
204, or 404 for one already gone), the journal gives the HTTP status, and the
runner's later starts try again, at most once a minute and five times in all. They
only ever delete the registrations that runner made itself, recorded under
`/run/nest-ci-runner/N/stale/`, never another runner. If the container ends while
root still holds its worker, the journal says so (*the container ended … while root
held its worker*). An accepted job's container goes the same way when the
job ends, success or failure: once its worker has ended, root destroys the container
if the runner hasn't left within 10 s. If the unit's own process dies, systemd's stop removes the
container too.

**In the container: the gate.** The runner runs `job-started.sh` as its job-started
hook, before any step or service container. A hook that fails, or dies, still lets
the runner go on to the job's `if: always()` steps, so the hook doesn't decide
anything. It hands over at once, through the runner image's one sudo rule, to
`job-gate.sh`, which runs as the container's root. The gate:

1. stops the runner's worker (`SIGSTOP`) before anything else. A stopped worker
   starts nothing, whatever then happens to the hook, the gate or the check, and the
   job's user can't signal the gate, which runs as root;
2. refuses unless it runs for the first time in the container, was started by the
   worker through the hook, and the job's user runs nothing but the runner itself
   (a process list that can't be read, or is empty, refuses too);
3. runs `check-job.sh` as the job's user, for 20 s at most;
4. if the check accepts the job, sends root on the host `accept` with the job's
   token and returns, leaving the worker for root to resume;
5. on anything else, tells root on the host to kill the container, kills every
   other process in the container after 2 s at most (the timer starts before it
   writes to root), and blocks.

If sudo fails, or ends without the gate's `accept`, the hook refuses the same way
with what the job's user can do.

The token is new for every job. Root puts it in the container's environment, and
the entrypoint moves it, before anything else runs, to a file only the container's
root can read. Before the job's steps, nothing of the job's user can read it. Once a
step runs, the job's user can become the container's root through the container's
Docker daemon, so the token only matters before then. Root's trust in a job rests
on GitHub's record, and an `accept` after the first counts for nothing.

The channel is a FIFO, `/run/nest-ci-runner/N/verdict` on the host: root-owned, mode
0602, in a directory only root can enter. No host user can reach it through that
directory. Inside the container it is the only writable host object. Root holds it
open, and if root's reader fails, it kills the container.

**What is left.** A job root hasn't vetted on GitHub's record runs no step: root
holds its worker before the hook, and never releases it. One race remains: root finds the
worker by polling every 0.1 s. A runner that got through setting up a job, its hook
and the start of a step within that interval after starting the worker would run
that step unheld. Setting up a job takes the runner far longer than that (among
other things, it downloads the job's actions). For a job root vetted, a hook that
dies before its gate's stop lets the steps run before the `accept`, which is then
defence in depth; root still destroys the container at the bound.

Every Docker and `pgrep` call root makes for a job is bounded to 10 s, and a check
that times out kills the job. Two cases remain, both accepted:

- With Docker that slow and a hook that dies before its gate, an unheld job has up
  to 10 s before root's check times out and kills it.
- After `docker kill` or `docker rm` (the unit's stop, and the start of the next
  job, remove the container), root never takes Docker's word: whatever Docker
  returns (success, "No such container", a removal already in progress, an error,
  or nothing within 10 s, twice) is logged for diagnosis only. The host's evidence
  decides, recorded by root itself while the container ran, before it released any
  job: the container init process's PID, its start time, and its actual cgroup v2
  path, read from `/proc/<pid>/cgroup` rather than from where Docker's cgroups are
  expected to be. The container is gone when all three were recorded, the cgroup v2
  hierarchy is still mounted and readable, that cgroup is gone or holds no process
  in it or below it (`populated 0`), and that process is gone: no process with its
  PID, or one that started at another time (a reused PID). Root checks for up to
  `CONFIRM_SECONDS` (10 s), since a container started with `--rm` can still be
  ending.
- Confirmed gone, the runner stays in service. Otherwise root kills the container
  without Docker: it writes to the container's `cgroup.kill` (cgroup v2), found
  from the container ID `docker run` recorded or at the cgroup recorded for its init
  process, or else sends `SIGKILL` to that init process, and checks again for up to
  `CONFIRM_SECONDS`. Confirmed then, the runner stays in service. If not, or if the
  evidence is missing or unreadable, the container may go on running: root logs an
  `ALERT` to the unit's journal (stderr), retires the runner and, for a job, exits
  non-zero.
- A container never started since the last start (no recorded container ID) needs
  no evidence; only a `docker rm` that never answers then retires the runner.

The check can't run before the runner starts: with JIT registration, GitHub gives a
runner its job only after the runner connects, so nothing on the host knows the job
in advance.

`tests/test_ci_routing.py` tests each part:

- `check-job.sh`, against fixture payloads. Among them: a fork pull request whose
  edited workflow asks for `runs-on: [self-hosted, nest-ci]`, the right name on
  another repository ID, and a missing, broken or mismatched payload for every
  accepted event.
- Root's decision, with the container simulated. Root holds the worker from the
  job's start.
  - These cases destroy the container without ever releasing the worker: a fork's
    job, a job GitHub doesn't list for the runner, an `accept` while the worker is
    held, and a job root can't tell has started.
  - With the hook killed the moment root releases the worker, only vetted jobs (a
    push to `dev`, a pull request from a branch, a manual run) were ever released.
    Never released: a fork's pull request, a fork with the repository's ID, a push
    to another branch, a scheduled run, another repository, another runner's job,
    two jobs on the runner, no job, and a failed lookup.
  - Never released either: a push of a tag named `dev` (its head is ahead of the
    branch, or has diverged from it, or the compare fails), and a trusted record
    that GitHub sends 6 s into a 2 s bound.
  - With twelve runs in progress and GitHub answering each job list after 1 s, the
    lookup reads them concurrently and releases a trusted job within a 6 s bound;
    answers 4 s late (with the runs listed as in progress or as queued), or a job on
    the runner in two runs, still kill it.
  - Four runners looking up at once, with ten runs active across statuses (some
    listed under two of them) and every answer 1 s late: each decides within 6 s,
    and reads each list once.
  - A run in none of the lists by status but among the newest runs is found; one
    completed, waiting for an approval or from a fork there is never trusted. A
    full page of the newest runs is not read on from, while a full list by status
    still is.
  - With the real curl against a local HTTPS stand-in for GitHub: each of the six
    lists, a run's jobs, and a push's branch and compare calls in turn get no
    answer the first time; the call is tried again alone, on a new connection,
    after about 4 s, the other lists are asked once, and the job is released well
    inside the hold. A list that never answers ends the lookup at the deadline,
    each try on a new connection, and the run's journal names the list.
  - After an update, `setup-runners.sh` reports each running runner as on the code
    from before it, on the new code, or one it can't tell about, and changes none.
  - Lookups captured live (`tests/fixtures/github-actions/`): a `total_count` that
    differs from a short list, a run listed as `queued` with the runner's job in
    progress, and a run that had just moved on and was in no list by status.
  - The runner's job in a run listed under any of the five statuses is trusted; a
    run listed twice is read once, and two copies that differ in event, head or
    head repository make the lookup inconclusive, even when one of them is
    completed. A short page whose
    `total_count` lags is whole; a full page reads the next, and full pages past
    the limit, or a failing next page, are no answer. Each inconclusive lookup
    names its list and check, and never the data.
  - A hold past `HOLD_SECONDS` is refused even with a longer `ACCEPT_SECONDS`, and
    a container that ends during the hold is logged as such.
  - A rate-limited answer (429; 403 with the primary limit spent, a `Retry-After`
    or a secondary-limit message) is never retried and is recorded with its end;
    until then no call is made, a held job is refused at once if the limit
    outlasts the hold or waits for it otherwise, and a runner doesn't register. A
    403 for a missing permission, 404, 408 and 5xx are not rate limits. A GET asks
    with the kept ETag, and a 304 reuses GitHub's kept answer. A hold's lookups
    come at 0, 2, 6 and 14 s.
  - A registration GitHub doesn't delete is logged with its HTTP status and
    retried later, a limited number of times; only that runner's own recorded
    registrations are ever deleted.
  - A list of runs or of a run's jobs with one entry not in the form expected
    (`null`, `{}`, a field missing or of another type, a repository `{}` or without
    its name or fork flag, a job in progress without its whole runner assignment,
    beside the runner's own job or in another run), or not whole, is inconclusive:
    root asks again, releases the job if GitHub then answers in full, and otherwise
    kills it at the bound.
  - GitHub's real answers, captured for this repository mid-CI and sanitized
    (`tests/fixtures/github-actions/`): seven active pull request runs, jobs on
    GitHub-hosted runners in progress and done, reusable-workflow jobs, plus jobs on
    no runner yet (queued, waiting, requested, pending) and runs from a fork or a
    deleted fork. Nothing in them makes the lookup inconclusive, and the runner's job
    among them is trusted; a malformed entry put beside it makes it inconclusive.
  - The init PID, start time or cgroup that root can't record (a write or a read
    that fails): the worker is never released, and the job is refused at the bound.
    A record that fails once, or a partial record of an earlier try, is completed on
    a later try and the job runs.
  - After `docker kill` or `docker rm`, whatever Docker returned (success, "No
    such container", a removal in progress, an error, no answer), the runner stays
    in service only when the host's evidence shows the container gone: the recorded
    cgroup gone or unpopulated, and the recorded process ended, or its PID reused by
    a process that started later, within the window or after root kills it through
    its recorded cgroup (also one outside the layouts Docker is expected to use). A
    live recorded process, evidence never recorded or only in part, a hierarchy no
    longer mounted, or an unreadable cgroup raises the `ALERT` (on stderr, a socket
    as under systemd) and retires the runner, also at the unit's stop during a job.
    A container never started needs no evidence.
  - Every call to GitHub gets only the time left before the deadline, retries
    included, and none once it is past.
  - Root's GitHub check against every field it reads: the repository's and head's
    ID and name, the fork flag, the run's and job's status, the runner's name, each
    event, and the compare of a push's head with its branch.
  - These destroy it after the release, without resuming the worker for steps: no
    message (the hook or gate was killed, crashed, hung or never started), an
    `accept` after the bound, a refusal, and a forged or token-less `accept`.
  - A replayed `accept` after the acceptance kills the container too.
  - An accepted, trusted job runs to its end, and root deletes the registration file
    once the container exists. When the job's worker ends and the runner stays,
    root destroys the container.
- `docker kill` and `docker rm` against a real Docker daemon, on containers started
  as the pool starts its runners' (`--rm --init`, with a cidfile): a normal kill, the
  race between a kill and `--rm`'s own removal (`NEST_TEST_DOCKER_REPEAT` times), a
  removal of a container that is gone, and a container that survives a failed
  command (an `ALERT` and a retired runner when the test can't write its
  `cgroup.kill`, as a non-root user can't).
- Root's detection and signals on a real process named `Runner.Worker`, in a
  container's own PID namespace, including a namespace that is gone, which counts as
  "can't tell".
- The gate, in a disposable container with the runner image's sudo rule and a
  stand-in for the worker that starts the job's steps the moment the hook returns.
  The test plays root, resuming the worker only for the job's `accept`.
  - An accepted job sends its token and runs its steps.
  - A refused job runs no step.
  - With the hook and gate killed before the verdict (as by an OOM kill or a crash),
    the worker stays stopped and nothing is sent.
  - The job's user can't kill the gate.
  - A hook whose sudo fails refuses the job.
  - A step can't start the gate again, and can't read the token.

A run with a real runner is part of the operator's [acceptance](#acceptance).

## How jobs are isolated

Each job runs in a **disposable runner container**, one per job:

- `nest-ci-runner@N.service`, a root-owned systemd unit, mints a single-use
  registration, then starts runner N's container from the runner image. The runner
  takes one job and exits; the container is removed with everything in it, and the
  unit starts the next one.
- The container runs on the **sysbox-runc** runtime. It has a user namespace of its
  own: its root is an unprivileged user on the host. Inside, it runs a Docker
  daemon of its own for the job's service containers, Compose projects and image
  builds. It is not `--privileged`, has no added capabilities, no host devices, and
  no Docker socket or other directory of the host. It gets only the read-only
  entrypoint, hook, gate and job check, and its FIFO to root.
- The job runs as the image's unprivileged `runner` user. Its one sudo rule starts
  the job gate, with no arguments. That user is in the container's `docker` group
  and can therefore become the container's root once its job runs; the boundary is
  the container, not that user. The gate's work is done before any step starts.
- Runner N has CPUs (N−1)×C … N×C−1 (`nproc`, and with it pytest's worker count,
  is `CPUS_PER_RUNNER`), `MEMORY_GB_PER_RUNNER` of memory with no swap, and at most
  `PIDS_PER_RUNNER` processes. Its container has a Docker network of its own, so
  runner containers can't reach each other.
- Its traffic leaves through the host's Docker networking, so the host's egress
  rules apply to it and to its inner containers.

This design gets the job a Docker daemon of its own without giving it the host's,
which a job could use to become root on the host, and starts every job from the
same image, with nothing of an earlier job. The fallback, a rootless Docker daemon
per job under an unprivileged host user, keeps the job's files on the host between
setup and cleanup, which root then has to handle with care, and needs unprivileged
user namespaces opened up on the host.

**Nothing carries over.** A job's files, its Docker images and containers, the runner
binaries it ran, any `.env` it wrote, processes and anything else it changed are in
its container or the container's inner Docker storage, and are removed with it.
These outlive a job, and no job can write them:

| Shared component | Why a job can't change it |
| --- | --- |
| The runner image | Root builds it on the host from pinned inputs (`scripts/ci-runner/image/Dockerfile`); every container starts from it, and a job's changes stay in that container's own layer. |
| `/opt/nest-ci-runner/container` (entrypoint, hook, gate, job check, repository) | Root-owned on the host, mounted read-only. |
| The registry mirror | A public pull-through cache of Docker Hub; jobs can only pull from it. The `tests.yml` images are pinned by digest, so Docker verifies them whatever serves them. |
| The host's kernel, Docker and sysbox | Shared by every container. This is what the container isolation relies on; keep them updated. |

**Docker Hub's pull limit.** Every job pulls its images again: about 3 per test shard
and up to 5 per smoke group, some 40 for one push. Docker Hub allows about 100
anonymous pulls per 6 hours from one address, so each job's Docker daemon pulls
through `REGISTRY_MIRROR`, `https://mirror.gcr.io` by default. That leaves the
host's anonymous Docker Hub budget for images the mirror doesn't have, and for
`REGISTRY_MIRROR=` (empty), which pulls from Docker Hub directly. The images
`tests.yml` pulls are pinned by digest. The ones the smoke tests take from the
Compose files and the Controller's Dockerfile (`python`, `postgres`, `traefik`,
`envoy`, `tailscale`) are deployment defaults and still go by tag; pinning them is
tracked in [#467](https://github.com/cerulean-works/nest/issues/467). If jobs fail with `toomanyrequests`, fall back, then check
`REGISTRY_MIRROR`.

**Names per run.** Each smoke job sets `NEST_SMOKE_ID` to `<run id>-<attempt>-<group>`.
`tests/smoke_isolation.sh` appends it to every Compose project, network, container,
label and image name, and the Controller image is tagged
`nest-controller:ci-<run id>-<attempt>-<group>`. The test shards name their containers
`nest-ci-<run id>-<attempt>-shard-<N>-...`, and they publish on ports Docker picks.
Each job has a Docker daemon of its own anyway, on the pool as on GitHub-hosted
runners; the names keep jobs apart on any shared daemon.

## Host requirements

- A dedicated x64 machine used only for Nest CI, running Ubuntu 24.04 or later, with
  a kernel sysbox supports. The defaults (4 runners × 8 vCPU × 12 GB, 12 GB for the
  host) fit a 32 vCPU / 64 GB machine.
- Docker Engine, with its data root on a disk with room for the runner image and,
  through sysbox's storage (`SYSBOX_DATA_ROOT`), every running job's images.
  `provision-host.sh` installs Docker if it is missing, and leaves an existing
  installation's data root, log rotation and prune timers as they are. The runner
  image is the only image the kit adds outside containers; the host's own prune
  timer removes old ones after an upgrade.
- **Egress rules on the host** that stop the host and its containers from opening
  connections to private, CGNAT and link-local addresses (IPv4 and IPv6), loaded
  before Docker. The jobs need outbound HTTPS to GitHub and the package and image
  registries they use (the registry mirror, Docker Hub, PyPI, the npm registry,
  Ubuntu and PostgreSQL apt mirrors, the Playwright browser downloads), and nothing
  private. The kit never changes the firewall, but `setup-runners.sh` refuses to
  start runners unless the rules hold (see [Install](#install)).
- **No secrets or deployment credentials.** Nothing on it may reach a Nest
  deployment, Dokploy or an HPC cluster: no SSH keys, cloud credentials, Tailnet
  membership, database passwords or tokens other than the one registration token
  described below. Allow no inbound access except the operator's administration
  path.
- No host user runs jobs, and none needs the `docker` group: the units are root's,
  and the jobs run in the containers. A dedicated unprivileged runner account
  prepared for the rootless fallback can stay; the kit doesn't use it or its
  directories.

## The registration token

GitHub registration tokens expire after one hour, and every job gets a runner of its
own. So the host keeps one credential that can only register runners. Before each
job, root uses it to create a just-in-time (JIT) runner configuration for the runner
group, valid for one runner and one job. A container gets only its own JIT
configuration, never the credential. The credential stays in a root-only file on the
host, outside anything a container mounts, and only root on the host calls GitHub
with it. A job's inner Docker daemon runs inside its container, so it reaches only
the container's files.

The JIT configuration goes to `docker run` through a root-only file, which root
deletes once the container exists. In the container, the runner reads it from its
environment and removes it from the environment it passes on, so the job's steps
don't inherit it. The runner does keep it for as long as the job runs: in the
environment its own processes started with, and in the credential files it writes
to its directory. Both are readable by the job's user once a step runs: **a running
job can read its own runner's single-use credentials until the job ends.** Only a
job root vetted on GitHub's record gets that far. When the job ends, success or
failure, root destroys the container, and the unit deletes the registration.

### What the token is

- A **fine-grained personal access token** with resource owner `cerulean-works`,
  **Repository access: Public repositories (read-only)**, and only the
  organization permission **Self-hosted runners: Read and write**. No repository
  permissions. The read-only access to public repositories is what lets root read
  GitHub's record of each job (the Actions runs and jobs of `cerulean-works/nest`).
- **Expiry:** 90 days at most, or the organization's policy if shorter. An
  organization owner approves it if the organization requires that.
- **Where it lives:** `/etc/nest-ci-runner/credential` on the host, owned by root,
  mode 0400, as a curl config header. `setup-runners.sh --credential` reads it from a
  root-only file or from the terminal with echo off. Only the root-owned unit's
  scripts read it, outside any container. It is never printed, logged, put on a
  command line or in the environment.

### What it can reach

It can list, register and remove self-hosted runners and read runner groups across
the organization, and read what anyone can read of public repositories. It can't read or change code, settings, branch protection,
rulesets, secrets or collaborators of any repository.

What a stolen token could still do is register a runner, with any labels, in any
runner group of the organization, and so attract jobs that ask for those labels in
repositories that group serves. So no other repository of the organization may run
jobs that hold secrets on self-hosted labels, and any new runner group needs the same
care. It could also remove the pool's runners, which stops CI on the pool until you
fall back.

Two things keep it away from jobs:

- **Root-only on the host, used only by root.** A job's container doesn't contain
  it, can't mount it, and has no way to the host's root: its own root is an
  unprivileged user on the host.
- **Nothing for a job to plant.** Root never reads or runs anything a job wrote
  (the FIFO's content is never read, only that it was written). It starts each
  container from the root-built image and removes it afterwards.

Rotate it before it expires, and at once if the machine may be compromised:

1. Create a new token with the same single permission.
2. `sudo scripts/ci-runner/setup-runners.sh --credential` (or `--credential FILE`
   with a root-only file you delete afterwards). It checks that the new token can
   list the organization's runners before it replaces the old one. Running jobs
   aren't interrupted.
3. Revoke the old token under **Settings → Developer settings → Personal access
   tokens**.
4. If the machine may be compromised: also review the organization's runners and
   runner groups, and remove runners you don't expect.

An expired or revoked token shows as `GitHub refused the registration` in
`journalctl -u 'nest-ci-runner@*'`, once a minute per runner. The runners stop
taking jobs, and jobs routed to the pool wait. Fall back first if that happens
during working hours.

A **GitHub App** installed on the organization with only the organization permission
**Self-hosted runners: Read and write** is an acceptable alternative with the same
reach and no expiry to manage, at the cost of minting an installation token from the
App's private key before each registration. The kit doesn't implement it.

## Install

An organization owner creates the runner group once, under **Organization settings
→ Actions → Runner groups → New runner group**: name it as `RUNNER_GROUP` (`nest-ci`
by default), set **Repository access** to *Selected repositories* with only `nest`,
and turn on **Allow public repositories**.

Then, on the machine, as root, from a checkout of this repository:

```bash
sudo install -d -m 0755 /etc/nest-ci-runner
sudo install -m 0644 scripts/ci-runner/runner.conf.example /etc/nest-ci-runner/runner.conf
sudoedit /etc/nest-ci-runner/runner.conf   # RUNNER_VERSION, RUNNER_SHA256, sizes
sudo bash scripts/ci-runner/provision-host.sh
sudo bash scripts/ci-runner/setup-runners.sh
```

`provision-host.sh` installs Docker Engine if it is missing, and the sysbox release
pinned in `runner.conf` from its upstream `.deb`, after checking the `.deb`'s
SHA-256. The sysbox installer adds the `sysbox-runc` runtime to
`/etc/docker/daemon.json`, adds a `bip` and `default-address-pools` there if those
aren't set, and restarts Docker only if no container exists; otherwise, restart Docker
when it is idle. With `SYSBOX_DATA_ROOT`, it points sysbox's storage at that
directory. It refuses to change sysbox while runner containers are running.

`setup-runners.sh` does the following, touching only root-owned paths and its own
Docker objects:

- checks that `RUNNER_COUNT` runners fit the host's CPUs and memory with
  `HOST_RESERVE_GB` to spare, and stops and disables runners above `RUNNER_COUNT`
  left from a larger pool (a runner above it also refuses to start);
- installs the kit's scripts in `/opt/nest-ci-runner/bin`, and the container
  entrypoint, the job-started hook, the job gate, the job check and the repository it
  accepts in `/opt/nest-ci-runner/container`;
- builds the runner image from `scripts/ci-runner/image/Dockerfile`: Ubuntu 24.04 by
  digest; the runner release you pinned, checked against its SHA-256; Docker Engine;
  Git, Python, the OpenSSH client, the PostgreSQL 17 client tools, an `en_US.UTF-8`
  locale, the shellcheck version the hosted test jobs also install, Chromium's system
  libraries at `uv.lock`'s Playwright version, and the one sudo rule that starts
  the job gate. The build ends with `image/check-tools.sh`, run as the job's user:
  it fails, naming it, when a command or locale the routed jobs need is missing.
  Add a tool a routed job starts to use to its list;
- creates a Docker network per runner;
- asks for the token if none is stored;
- runs the **preflight checks**, and starts no runner unless all pass:
  - the runner group exists, is limited to selected repositories, allows public
    repositories, and serves `cerulean-works/nest` alone;
  - a probe container's unprivileged user can signal root through its FIFO;
  - in a probe container, the runner user may start the job gate through sudo, and
    nothing else as root;
  - from a probe container on a runner's network, as a job would run, no connection
    opens to the network's gateway, to the host's private addresses on the ports it
    listens on, or to the cloud metadata address, and one to GitHub does. The targets
    are found on the host at run time; the output names each category with PASS or
    FAIL, never an address;
- starts `nest-ci-runner@1` … `nest-ci-runner@N`;
- leaves the runners that were already running alone, and prints, for each, whether
  it still runs the code (and image) from before this update, runs the new one, or
  can't be told (then it says so rather than call it up to date), and how to
  replace the old ones (below). A running runner keeps the code it started with
  until its job ends; it then comes back on the new code by itself. `--upgrade`
  prints the same.

**Replace running runners after an update.** A runner without a job keeps the old
code until it gets one, and runs that job on it. To have every runner on the new
code:

1. Set the repository variable `NEST_CI_SELF_HOSTED` to `false`.
2. Wait until no run is using or waiting for the pool, then confirm that the pool
   is idle. Both must hold:
   - every pool runner shows as idle, not busy, in the organization's runner list;
   - no `held` or `accepted` file exists under `/run/nest-ci-runner/` on the host.
     That directory is root-only, so check it as root; this prints `IDLE` only
     when the directory and every runner's directory could be read and none has
     either file:

     ```bash
     sudo sh -c 'out=$(find /run/nest-ci-runner -mindepth 2 -maxdepth 2 \( -name held -o -name accepted \) -print) && [ -z "$out" ] && echo IDLE || echo "NOT IDLE, OR CANNOT TELL"'
     ```

   If either check fails or can't be read, wait and check again; don't restart.
3. Right before restarting, repeat both checks of step 2, with the same rule.
4. Restart the units: `sudo systemctl restart 'nest-ci-runner@*'`.
5. Check that all runners are online (the organization's runner settings, or
   `systemctl status 'nest-ci-runner@*'`).
6. Set `NEST_CI_SELF_HOSTED` back on.

A runner that finishes a job already comes back on the new code by itself. A
change to `runner.conf` alone isn't detected as old code, so it needs the same
restart.

Both scripts are safe to run again. `setup-runners.sh --preflight` re-runs the
checks alone.

### Acceptance

The pool's barrier is proven by tests with simulated runners, not yet on a live
pool. Once the change is approved, the operator installs the pool and, before
setting `NEST_CI_SELF_HOSTED=true`, with `dispatch`:

1. Run one real job on the pool, and one job the check deliberately rejects (step 4
   below). The real job's journal must show root holding its worker, then
   releasing it on GitHub's trusted event well within `HOLD_SECONDS`, and the gate's
   `accept` well within `ACCEPT_SECONDS` (raise it if the runner's "Set up job"
   comes close). The rejected job's later steps, including
   `if: always()`, must not run, and the unit's journal must show the container
   killed, removed and replaced.
2. Run each routed workflow by hand twice at the same time, and compare with the last
   GitHub-hosted runs (wall times, results).
3. Check that the jobs' inner Docker works under sysbox: the smoke groups and the
   TLS, Envoy and Prometheus tests pass.
4. From a branch of a fork, open a pull request whose workflow asks for
   `runs-on: [self-hosted, linux, x64, nest-ci]` and has `if: always()` and
   `if: failure()` steps that would print a marker. Approve its run once, without
   merging. The job must stop at the job check, its marker steps must not run, and
   the unit's journal must show the container killed.
5. Confirm the registry mirror serves the jobs' pulls (`docker info` in a job shows
   it) and that Docker Hub's anonymous budget isn't drawn down.

## Operate

```bash
systemctl status 'nest-ci-runner@*'          # one unit per runner
journalctl -u nest-ci-runner@2 -e            # registration, kills, container start
docker ps --filter label=org.cerulean-works.nest-ci.runner   # the running jobs
```

**Resize the pool.** Change `RUNNER_COUNT`, `CPUS_PER_RUNNER` or
`MEMORY_GB_PER_RUNNER` and run `setup-runners.sh` again. It refuses sizes that don't
fit, and stops runners above the new count first. Running jobs finish with the size
they started with; every new job gets the new one.

**Upgrade the runner image.** Each job starts from the image, so keep
`RUNNER_VERSION` current: if GitHub requires a newer version, the runner updates
itself at the start of every job until you do. Put the new `RUNNER_VERSION` and
`RUNNER_SHA256` in `runner.conf`, or pull a new revision of this repository for a
new base image or Playwright version, and run
`sudo scripts/ci-runner/setup-runners.sh --upgrade`. It checks capacity, rebuilds the
image and re-runs the preflight checks. Running jobs finish on the old image; runners
that were waiting for a job keep it until their next job (the output lists them;
replace them as above), and runners that start afterwards use the new one. Check a manual run with
`NEST_CI_SELF_HOSTED=dispatch` if the change is large.

**Upgrade sysbox.** Set `NEST_CI_SELF_HOSTED` to `false`, wait for running jobs, stop
the runners (`sudo systemctl stop 'nest-ci-runner@*'`), put the new
`SYSBOX_VERSION` and `SYSBOX_SHA256` in `runner.conf`, run `provision-host.sh`, then
`setup-runners.sh`, and set the variable back.

**Disk full.** A job's files live in its container and sysbox's storage until the
job ends. If the data disk fills, fall back, check `docker system df` and the
host's prune timer, and reduce `RUNNER_COUNT` or add disk.

**A runner or the machine crashed.** systemd restarts a runner whose container ended
and removes any container left behind before it starts a new one, so a crash
mid-job leaves only a failed job in GitHub. After a reboot the runners come back on
their own. If a runner keeps failing to start, read its journal:

- *the container's Docker daemon did not start*: the container's own dockerd failed
  under sysbox. Check `systemctl status sysbox` and the kernel's support for
  sysbox, then restart the runner.
- *GitHub refused the registration*: the token expired or was revoked. Rotate it.
- *runner group ... must be limited to selected repositories*: someone opened the
  group to more repositories. Restore its selection; the runners don't register
  until then.
- *runner N is not configured*: a leftover unit from a larger pool. Run
  `setup-runners.sh`, which disables it.
- *no runner image yet* or *no Docker network*: run `setup-runners.sh` again.
- *GitHub records no trusted event for the job within … s*: GitHub's record came
  too late (or GitHub answered after the deadline), or the token can't read the repository's Actions runs (it needs
  **Public repositories (read-only)**). The job's worker was never released.
- *no ACCEPT within … s of releasing the worker*: if the job's log shows the gate's
  `accepted`, the runner's "Set up job" took longer than `ACCEPT_SECONDS`; raise
  it. If not, the hook or gate never reached its verdict.
- *GitHub records a job the pool does not run*: root's check refused the job, as for
  a fork. If the job should have run, compare its run with the rules under
  [The job check](#the-job-check).
- *lookup N, … s: GitHub's runs or jobs came back malformed or incomplete (…)*: an
  answer from GitHub not in its documented form, or more full pages than root
  reads. The parentheses name the list and the check. Root asks again; if it never
  comes whole, the job is killed at the bound like a late record.
- *lookup N, … s: … (the … runs, page 1: no answer in time); calls: … timeout+timeout…*:
  that list never answered within the hold, however often root asked; the job is
  refused at the bound. One `timeout` followed by `200` is a stalled call that the
  retry recovered.
- *the container ended … while root held its worker*: the runner left during the
  hold. If it is about 30 s after the hold began, see
  [why the hold stays below 30 s](#the-job-check); check that `HOLD_SECONDS` is
  at most 23.
- *GitHub did not delete its registration … (HTTP status …)*: a later start of the
  runner tries again. After five tries it gives up and says so; remove the
  offline runner in the organization's runner settings.
- *GitHub records a trusted event, but the host's record of its container is
  incomplete; holding the worker*, then *… still incomplete after … s*: root
  couldn't read or write the container's init PID, start time or cgroup under
  `/run/nest-ci-runner/N/` (check `/proc` and `/sys/fs/cgroup` on the host). The
  job is refused.
- *GitHub rate-limits the credential, until …*: the user's hourly calls are used
  up, or GitHub's secondary limits apply. Jobs held then are refused if the limit
  outlasts the hold; runners register again after it. Check what else uses the
  token's user.
- *GitHub's record of the job could not be read, or is ambiguous (…)*: the API
  call failed (check the token and the host's egress to GitHub), or GitHub listed
  more than one job on the runner; the parentheses say which. Root never releases a job it can't read.
- *ALERT: … the host does not confirm its container gone after docker … and a kill
  outside Docker*: the container may still run. Stop it by hand, from the host
  (`/run/nest-ci-runner/N/cid` has its ID), before anything else below.
- *docker kill returned status …* or *docker rm returned status …*: Docker's own
  answer, for diagnosis only; the host's evidence decides what follows.
- *its container still runs after docker …; killing it outside Docker*, then *root
  killed its container outside Docker; the host confirms it gone*: Docker left the
  container running, root killed it through its cgroup, and the runner stays in
  service. Check `systemctl status docker sysbox`.
- *no readable evidence that its container is gone*: what root recorded at the
  container's start is missing, or the cgroup v2 hierarchy can't be read. An
  `ALERT` follows.
- *marked unusable*: the host does not confirm the runner's container gone, or
  Docker didn't remove a container never started within 10 s, twice. Every Docker
  and `pgrep` call root makes for a job has that bound, and a check that times out
  kills the job. The runner's registration is deleted and it doesn't start again.
  Check `systemctl status docker sysbox`, make sure the container is gone (`docker
  ps -a`), then remove `/run/nest-ci-runner/N/unusable` and restart the unit.
- *the job ended; killing the container*: normal. The job's worker ended and the
  runner didn't leave within 10 s.
- *cannot tell whether the job started* or *cannot see the container's
  processes*: root couldn't search the container's processes. Check that the unit
  runs as root and that `docker inspect` works on the host.

A stale runner under **Organization settings → Actions → Runner groups** can be
removed there. The kit removes a runner that stopped before it took a job.

## Shards and sizing

The shard count is the single list `shard: [1, 2, 3, 4]` in `tests.yml`; the job
name and `NEST_TEST_SHARD` derive the count from it. pytest starts one worker per
CPU the runner sees (`nproc`): 4 on GitHub-hosted runners, `CPUS_PER_RUNNER` on the
pool.

Measured on GitHub-hosted runners, the last five successful `dev` pushes before this
change (#454 and the four before it) took:

| Workflow | Run wall time | Per job |
| --- | --- | --- |
| Tests | 311–425 s | shard jobs 265–338 s, of which pytest 215–256 s |
| Controller container | 225–238 s | `two-environments` 228 s, `public-grpc-networks` 203 s, `controller` 187 s; all ten groups about 21 runner-minutes together |
| Console | 80–108 s | |
| Code Quality | 17–23 s | |

A push or same-repository pull request routes 16 jobs (4 shards, 10 smoke groups,
Console, lint), about 42 runner-minutes on GitHub-hosted runners. On 4 pool runners
that becomes at least about 11 minutes of queueing, unless the pool makes the jobs
themselves at least twice as fast. Measure before settling the layout. Run the
manual runs above with `dispatch` and compare shard and smoke-group times. If the
smoke groups dominate, more runners with fewer CPUs each (for example 8 × 4) can
fit better than 4 × 8. Change `RUNNER_COUNT` and `CPUS_PER_RUNNER`, and the shard
list if the pytest step no longer dominates a shard. Record the numbers you measure
in the pull request that changes the layout.
