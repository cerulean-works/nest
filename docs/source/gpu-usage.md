# See GPU usage

Nest shows how many GPU-hours its jobs used: your own, each of your Projects', and,
for a Project's Owner and Admins and for platform administrators, everyone's. The
same pages and answers carry **CPU-hours** beside the GPU-hours. It is
read-only showback. Nothing here sets a budget, enforces a quota or puts a price on
the hours; for limits on what may run at once, see [Usage limits](admission-limits).

## What is counted

The GPU-hours of one attempt are the GPUs Slurm allocated to it (`AllocTRES`:
`gres/gpu`, or the sum of its typed `gres/gpu:<type>` entries, over every node of
the allocation) times how long the allocation ran (Slurm's `End` − `Start`). They
are attributed to the execution's owner (the User who submitted it, or the CI
identity of an approved workflow) and to its Project.

- Only **Nest-submitted jobs** count, and only those whose Slurm accounting Nest
  recorded: the Controller collects it with `sacct` after each attempt ends (see
  [Slurm accounting per attempt](console-executions)). A job someone ran with their
  own HPC access, and an attempt run under a user's own HPC identity, are not
  counted.
- **Attempts that ended before Nest began recording Slurm accounting** (schema
  migration 0031) have no record and are not counted.
- A failed or cancelled attempt counts the time its allocation ran. An attempt that
  allocated no GPU counts nothing.
- **Grouping.** Where more than one Platform or GPU type was used, the figures are
  also split by both. The GPU type is the logical type the Platform's inventory maps
  Slurm's typed GRES to, else the type Slurm named. A job with GPUs of several
  types is split by each type's count: one H100 and one A100 for an hour is one
  H100-hour and one A100-hour; the job is one attempt in each type's row and one,
  not two, in the total. GPUs Slurm named no type for, or whose split its record
  doesn't tell, count under `unknown` (a type named with zero GPUs gets none), never
  under another type, so the GPU types of a range add up to its total.
- A job Slurm requeued counts only its final run, the record Nest attaches to the
  attempt; the time its earlier runs held GPUs is not counted.

### Not counted yet

So that a total is never silently low, every figure carries how many attempts it
leaves out, and the Console says so beside it: under your own figures, beside each
Project's total (counts only, no names) and beside each pair on **Platform → Usage**:

| Kind | Which attempts |
| --- | --- |
| `running` | Live now (submitted, running, or `unknown` with a Slurm job), with no accounting record yet |
| `pending` | Ended; the collector hasn't got Slurm's final record yet |
| `unavailable` | Ended; Slurm gave no final record before the collector's deadline |
| `incomplete` | Recorded without a start, an end or an `AllocTRES`, with an end before its start, or with GPUs in a form Nest doesn't read |

Each is counted in **every range its allocation may overlap**: from when it was
submitted to when Nest saw it end (or now, while it is live). An attempt that ran
from November into December and is still `pending` is flagged in both months.
They may include attempts that used no GPU: until Slurm reports the allocation,
nothing says. Every view reads its figures and what they leave out from one
database snapshot, so an attempt the collector records mid-read is counted once,
in one or the other, and each view and export reports the same counts.

The CPU-hours are left out by the same `running`, `pending` and `unavailable`
attempts. For `incomplete` each figure has its own rule: an attempt is incomplete
for the CPU-hours when its record has no `cpu=` or no start and end. The Console
knows only the counts, not which attempts they are, so when either figure leaves
an attempt out as incomplete it shows a notice for each that leaves any out, *For
the GPU-hours: …* and *For the CPU-hours: …*, with the counts of that figure.
Where both leave out the same attempts, one notice says so for both. An attempt
without `cpu=` is never counted as zero.

### Time ranges

The Console offers *This month*, *Last 30 days* (the default) and *Custom* dates.
Days are UTC. **Each attempt's allocation is clipped to the range**: a job that ran
from 23:00 to 01:00 adds one hour to the day that ends at midnight and one to the
next, so consecutive ranges add up to their total and no hour is counted twice. An
attempt counts in *Attempts* in every range it ran in.

When another range is picked, the figures stay until its answer comes, and the
page says that they are from the range shown before. A read that Nest does not
finish within 30 seconds, or whose answer is not a usage answer, leaves them
there with an error and *Try again*, which reads the range picked again. Only
the newest read counts: an answer or a failure that comes after another range
was picked, or after the range picked was read again, changes nothing. When the
page's first read ends that way, it shows the error with *Try again* and no
figure. The Console checks the shape of every answer of this page before it
draws a figure from it. A Project's usage page and the admin usage page get the
same correction: only the newest of their reads counts. They too mark figures
from an earlier range and offer *Try again* after a read that failed. On them, a
read made after the range changes ends after the same 30 seconds, and their first
read has no limit. They do not check the shape of an answer.

*This month* is the UTC month in which it was picked or tried again. An answer
that comes just after that month has ended still shows it, until another range
is picked and *This month* again.

### CPU-hours

The CPU-hours of one attempt are the CPUs Slurm allocated to it (`cpu=` in
`AllocTRES`, as Slurm reports it for the job over all its nodes) times how long the
allocation ran (`end_time` − `start_time`). They come from the same records as the
GPU-hours, on the same pages, exports and API answers, and count every recorded
attempt, with or without GPUs. On a Platform with no GPU the CPU-hours are the
figure to read; its GPU-hours show zero. Four limits:

1. **Allocation, not use.** The figure is what Slurm allocated, for the time
   between `start_time` and `end_time`. It is not the CPU time the job consumed
   (Slurm's `TotalCPU`): a job that allocated 32 CPUs for an hour and used one of
   them for ten minutes is 32 CPU-hours.
2. **Only jobs Nest recorded**, since schema migration 0031, and only the final run
   of a requeued job, as for the GPU-hours.
3. **A whole-node allocation** shows the hours of every CPU of the node, whether
   the job asked for them or not.
4. **A site fact to check (Phase 0 site check), not checked on a site here:** that
   `cpu=` in `AllocTRES` holds the job's CPUs over all its nodes as Nest reads it.
   Where a site's Slurm reports it differently, the CPU-hours there are wrong and
   are counted as allocated, not left out.
5. **The read slows as rows are recorded.** Each usage read looks through every
   recorded row to find the attempts left out of the CPU-hours. Measured with a
   30-day range: about 61 ms with 100,000 recorded rows, where the same count
   for the GPU-hours takes 34 ms, and 268 ms with 1,000,000 rows. An index on
   those rows is the known remedy: with it the read took 146 ms at 1,000,000
   rows, the same as for the GPU-hours. It is not part of this release and can
   come with a later database migration.

## Who sees what

| Who | Where | Sees |
| --- | --- | --- |
| Any signed-in User | **GPU usage** in the sidebar | Your own GPU-hours and CPU-hours, in total and in each Project you belong to, beside each Project's total; your hours in Projects you have left, together; and *Export CSV* of your own figures, built in the browser |
| Every member of a Project | The Project's **GPU usage** page | The Project's total, by Platform and GPU type, and your own. No other member's figure: the server leaves the field out of a Member's or Viewer's answer, it doesn't send zeros |
| The Project's Owner and Admins | The same page | Also each member's GPU-hours, with name, email and role (the members listing's rules, [#447](console#last-sign-in-and-last-active)), members who have left together, CI identities together, and *Export CSV* |
| A platform administrator with live support access to the Project | The same page | What its Owner and Admins see. Each read is recorded in the security audit log (`project.usage.read`, `support: true`) |
| A platform administrator | **Platform → Usage** | Every Project's and every User's total, each User × Project pair, and *Export CSV* of everything. Each read is recorded (`admin.usage.read`) |

A platform administrator with no role in a Project gets *not found* on its Project
pages, as on every other Project page; **Platform → Usage** or support access is the
way in. Audit records hold the range and the format (`json` or `csv`), never a
name, address or figure, and no figure is written to logs or metrics.

## Export

### A Project's and the platform's CSV

*Export CSV* downloads the range shown, one row per owner, Project, Platform and GPU
type, with the columns `from`, `to`, `project_id`, `project`, `owner_kind` (`user`,
`former` or `service`), `user_id`, `name`, `email`, `platform`, `gpu_type`,
`gpu_hours`, `gpu_seconds`, `attempts`, `uncounted_running`, `uncounted_pending`,
`uncounted_unavailable`, `uncounted_incomplete`, then the CPU-hours of the same
owner: `cpu_hours`, `cpu_seconds`, `cpu_attempts`, `cpu_uncounted_running`,
`cpu_uncounted_pending`, `cpu_uncounted_unavailable` and `cpu_uncounted_incomplete`.
The CPU columns hold a figure on one row per owner only: an owner with CPU-hours
or with attempts not counted yet also has one row without a Platform and GPU
type that holds them, the counts left out of the CPU-hours and the counts left
out of the GPU-hours (its GPU columns are empty), so a range with only unsettled
work doesn't export an empty file. Names and
addresses appear only for current members (Project export) or for every User
(platform export), as those viewers already see them in the Console. When only one former member exists, the `former` row is that person's usage. Control
characters are removed from every cell, and a cell whose first visible character
could start a formula (`=`, `+`, `-`, `@` or their full-width forms) is prefixed
with `'`.

### Your own CSV

On **GPU usage** (`/console#/usage`), *Export CSV* downloads your own figures for
the range whose answer is on screen. The file is built in the browser from the
successful `/api/usage` answer already drawn on the page: it makes no new
request, adds no server route, and its `from` and `to` are that answer's UTC
interval (`to` exclusive). It holds only your own figures, never another
member's, a Project's total or anyone's identity.

The columns, in order, are `from`, `to`, `row_kind`, `breakdown_by`,
`project_id`, `project`, `platform`, `gpu_type`, `gpu_hours`, `gpu_seconds`,
`attempts`, `uncounted_running`, `uncounted_pending`, `uncounted_unavailable`,
`uncounted_incomplete`, `cpu_hours`, `cpu_seconds`, `cpu_attempts`,
`cpu_uncounted_running`, `cpu_uncounted_pending`, `cpu_uncounted_unavailable`
and `cpu_uncounted_incomplete`.

`row_kind` is `total` or `breakdown`, so a total and the rows that split it are
not summed twice. Each file has exactly one `total` row: your whole own usage
for the interval, including Projects you have left. Every other row has
`row_kind` `breakdown` and names what it splits in `breakdown_by`:

- `platform_gpu_type`: your GPU-hours, GPU-seconds and attempts by Platform and
  GPU type, from the answer's `own.breakdown`. `platform` is the Platform's slug
  (empty when none was recorded) and `gpu_type` is the reported type (empty when
  none was reported).
- `platform`: your CPU-hours, CPU-seconds and CPU attempts by Platform, from
  `own.cpu_breakdown`; `gpu_type` is empty.
- `project`: your own figures in one Project you belong to, with its
  `project_id` and name; the Project's total is not exported.
- `left_projects`: your own figures in Projects you no longer belong to or that
  were deleted (the answer's `elsewhere`), present only when there is usage or
  an attempt left out there.

On a `total` row, `gpu_hours`, `gpu_seconds`, `cpu_hours` and `cpu_seconds` equal
the sums of the same columns over the `platform_gpu_type` and `platform` rows,
and `cpu_attempts` equals the sum of `cpu_attempts` in the `platform` rows. The
`platform_gpu_type` rows' `attempts` count an attempt under each GPU type it
used and can exceed the total row's `attempts`; the hours always add up. The
`total` row's usage, attempts and uncounted counts equal the sums of the
`project` rows together with `left_projects`, when present. Do not add the
`total` row to its breakdown rows.

A cell is empty when the value does not apply to that row or is missing from
the answer: for example uncounted counts on a breakdown row by Platform or GPU
type (the API does not break those out, so they are empty, not zero), CPU
columns on a GPU breakdown row, or `platform` for a row with no Platform. A
measured zero is `0`.

Hours are decimal numbers as returned (at most three decimal places); seconds
and attempt counts are whole numbers. Text cells are quoted as CSV requires,
with CRLF line endings; control characters are removed, and a text cell whose
first visible character could start a formula (`=`, `+`, `-`, `@` or their
full-width forms, after any leading whitespace or invisible formatting) is
prefixed with `'`. Numbers are never prefixed. The file is named
`nest-usage-own-<from UTC day>-<to UTC day>.csv`.

*Export CSV* stays disabled while the range picked has no successful matching
answer: while another range is being read, after its read failed, when the
page's first read failed, or while custom dates are incomplete or reversed. The
page says why in each case. The figures and the CSV are read-only showback, not
a billing statement.

## API

| Method | Route | Who |
| --- | --- | --- |
| `GET` | `/api/usage?from&to` | Any signed-in User (browser, or a CLI session with `projects:read` or `jobs:run`) |
| `GET` | `/api/projects/<id>/usage?from&to[&format=csv]` | Any member; `members` and CSV for Owners, Admins and support access through the browser |
| `GET` | `/api/admin/usage?from&to[&format=csv]` | An active `platform_admin` through the browser |
| `GET` | `/api/v1/usage` | A personal API token ([Read GPU usage from a service](usage-api)) |

`from` and `to` are dates (midnight UTC) or ISO 8601 times with an offset; `to` is
exclusive and defaults to now, `from` to 30 days earlier; a range is at most 731
days. Each figure has `gpu_hours`, `gpu_seconds`, `attempts`, `uncounted` and
`breakdown`, and `cpu_hours`, `cpu_seconds`, `cpu_attempts`, `cpu_uncounted` and
`cpu_breakdown` (by Platform only; see [CPU-hours](#cpu-hours)); each pair of the
platform answer has `uncounted` and the CPU figures too. Refusals: `404 not_found` (not a member), `403 forbidden` with
`role`, `browser_only` or `platform_admin_required`, and `400 invalid_request`.

A service reads the same figures with a personal API token from `GET /api/v1/usage`,
grouped and filtered as it asks and in pages: see [Read GPU usage from a
service](usage-api).
