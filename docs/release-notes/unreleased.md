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
- **`job.logs()`, `nest execution logs` and `GetExecutionLog` now return the
  function's own output by default**, not the worker job log. `logs(rank=N)` /
  `--rank N` reads another rank of a distributed call. `logs(stream="worker")` /
  `--worker` (`ExecutionLogRequest.stream = "worker"`) reads the whole worker job
  log and needs an active `platform_admin`. For a run whose worker predates
  protocol 5, the default read fails with `FAILED_PRECONDITION`
  (`output_not_separated`). Older SDKs, which send no `stream`, get the output
  too. Against an older Controller, `logs()` labels its only log `legacy`, and
  asking for `stream="worker"` or a `rank` raises `RuntimeError` (#287).

## Console

- **A run's Output shows only what the function printed.** The worker writes the
  function's stdout and stderr, with an uncaught exception's traceback, to its
  own file per attempt (per rank for a distributed call), and Nest's own lines
  stay in the worker job log. The run page's **Output** shows the former. A new
  **Worker log** tab shows the whole worker job log to Platform administrators
  only; everyone else gets `403 platform_admin_required` from
  `GET …/logs?stream=worker`. Runs from before this change say their output
  isn't available separately. Reads are audited as `read: output` or
  `read: worker_log` instead of `read: logs` (#287).
- **The run page no longer says a log is still coming for a run that ended.** A run
  that ended before Slurm had a job says it never had a log; an ended job with no
  log file says the job wrote none or the file was removed since (#278, #281).

## Documentation

- The Quickstart shows the `nest projects use` step inline for users with several
  Projects (#262, #264).

## Operators

- **Worker protocol 5** (`scripts/worker.sbatch`). Controllers with a worker
  bundle deliver it themselves. A Platform on the legacy `project/` checkout
  must update the script and the Nest code together; until then its runs keep
  their output only in the worker job log, which Project members can no longer
  read (#287).
- The Controller image is unchanged in behavior and no longer contains pytest.
  The `smoke (controller)` CI job installs the locked `test` group, hash-checked,
  outside the image's environment to run the test suite (#264).
