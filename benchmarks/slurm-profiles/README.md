# Slurm launch-setting benchmark

A standalone harness for gathering evidence before Nest changes any Slurm launch
default (#167). It plans, runs inside `srun` tasks, and reports; it never submits
jobs. Running it on real hardware needs separate operator approval.

- `nest_bench.py`: the harness (Python 3.9+, standard library only).
- `matrix.nano4-h200.json`: draft matrix for one Nano4 H200 node; the account is
  deliberately unset.
- `profiles/`: the conservative Nano4 baseline profile and a synthetic contrasting
  profile for portability tests.

See `docs/source/performance-profiles.md` for the launch-default audit, the Nano4
inventory, the profile format and the operator runbook.
