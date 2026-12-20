# Slurm launch-setting benchmark

A standalone harness for gathering evidence before Nest changes any Slurm launch
default (#167). It plans, runs inside `srun` tasks, reconciles with `sacct`, and
reports. It submits a plan only with an unexpired operator approval record bound
to that plan's digest, Platform and budget (at most 4 nodes per job, no
`--exclusive`, a stated GPU-hour cap), one job at a time, and never retries.

- `nest_bench.py`: the harness (Python 3.9+, standard library only).
- `matrix.nano4-h200.json`: draft matrix for one Nano4 H200 node; the account is
  deliberately unset.
- `profiles/`: the conservative Nano4 baseline profile and a synthetic contrasting
  profile for portability tests.

See `docs/source/performance-profiles.md` for the launch-default audit, the Nano4
inventory, the profile format and the operator runbook.
