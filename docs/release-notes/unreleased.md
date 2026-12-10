# Nest — changes since v0.1.0a5 (unreleased)

> **Draft for the maintainer.** Entries for the next release after `v0.1.0a5`,
> collected as pull requests merge. The next version is not chosen yet: when it
> is, the release-prep pull request renames this file to `v<version>.md`, adds the
> changes merged without an entry here (`git log --first-parent v0.1.0a5..<candidate>`),
> and adds the release's gates and status.

## SDK

- **`nest --version`, `nest version` and `nest.__version__`** print the installed
  SDK version, read from the package metadata. They need no settings or network.
  `v0.1.0a5` and earlier have neither: use
  `python -c "import importlib.metadata as m; print(m.version('nest'))"` there
  (#262, #264).
- **`nest projects current` on a terminal** with several eligible Projects and no
  choice yet now says to choose with `nest projects select` or
  `nest projects use <ID>`, instead of saying there is no terminal. It still exits 1
  and never prompts. Without a terminal, and for a CI service identity, the
  message is unchanged (#262, #264).
- **pytest and pytest-cov are no longer installed with Nest.** They moved from
  the package's dependencies to the `test` dependency group (included in `dev`).
  An application that used pytest only because Nest pulled it in must now depend
  on it itself (#262, #264).
- **A blocking `.remote()` shows its progress on stderr** while it waits: the
  execution ID once the Controller admits the call, the environment build (or that
  the environment was cached), the Slurm queue with the job ID and partition, the
  run, and how long it took. A failure names the phase it failed in and the
  Console run page. On a terminal one status line updates in place with a spinner
  and the elapsed time; elsewhere, such as CI, plain lines with no control codes.
  Nothing goes to stdout. `NEST_PROGRESS=plain` or `off` changes it. The SDK
  reads the call's state with `GetExecution` every few seconds until it starts
  running. The build and cache lines need a Controller with this release
  (`ExecutionStatus.stage`); with an older one they are left out (#289).

## Console

- **The run page no longer says a log is still coming for a run that ended.** A run
  that ended before Slurm had a job says it never had a log; an ended job with no
  log file says the job wrote none or the file was removed since (#278, #281).

## Documentation

- The Quickstart shows the `nest projects use` step inline for users with several
  Projects (#262, #264).

## Operators

- `GetExecution` (`ExecutionStatus`) now also reports `stage` (field 22, where a
  `PREPARING` execution is, as `ListExecutions` already did) and `partition`
  (field 23, the attempt's resolved Slurm partition). Both are additive. A
  blocking call now reads `GetExecution` while it is preparing or queued: every
  5 s while preparing, every 10 s while queued, every 30 s after 5 minutes, at
  most one read every 5 s per process however many calls wait, and never after
  it is seen running or after a read is refused (`RESOURCE_EXHAUSTED` included).
  These reads count against `NEST_GRPC_RATE_LIMIT_PER_USER` and `..._PER_PEER`
  (at most 12 a minute per process). A read of a queued job is one more Slurm
  status query from the Controller (#289).

- The Controller image is unchanged in behavior and no longer contains pytest.
  The `smoke (controller)` CI job installs the locked `test` group, hash-checked,
  outside the image's environment to run the test suite (#264).
