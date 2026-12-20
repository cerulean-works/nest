# Nest — changes since v0.1.0b1 (unreleased)

> **Draft for the maintainer.** Entries for the next release after `v0.1.0b1`,
> collected as pull requests merge. The next version is not chosen yet: when it
> is, the release-prep pull request renames this file to `v<version>.md`, adds the
> changes merged without an entry here (`git log --first-parent v0.1.0b1..<candidate>`),
> and adds the release's gates and status.

## Releasing

- **The `Release` workflow's `prepare` pushes `release-prep/v<version>`**, not
  `release/v<version>`, for the release pull request into `main` (#420, #421).
  The `v0.1.0b1` notes name the old branch.

## Console

- **The Release Console derives its install ref (#424).** With
  `NEST_BUILD_CHANNEL=release` (set once in the Release deployment's environment),
  the *Connect* page installs `v` plus the package version when
  `NEST_CONSOLE_INSTALL_REF` and `install_ref` are unset, so no per-release pin is
  needed; a `.dev`, local or post version logs a warning and keeps the commit pin.
  An image built from exactly a `v*` tag (checkout or `NEST_BUILD_TAG` build
  argument) records that tag too. Main and untagged builds keep `main`; the file
  and the environment still win.
- **Platform administrators read the Worker log and Environment build log with
  any Project role** (#430), as the docs said, not only when they may also read
  the run's Output. Output stays with the submitter and Project admins (`403
  role`); a missing platform role is `403 platform_admin_required`; a
  non-member, platform administrator or not, still gets `404` and joins with
  support access. The run page says why a log tab is missing.
- **Worker protocol 7: the worker log no longer holds the call's error text.**
  A function that raises, calls `sys.exit("...")` or raises any other
  `BaseException` leaves only the exception's type in the job log; the message
  and traceback go to the Output and the error record. `sys.exit()` and other
  `BaseException`s are now recorded as the call raising them. A run of an
  earlier worker (protocol 6 or older, including `v0.1.0b1`'s) logged the whole
  exception, so its Worker log also needs permission to read the Output.
  Update a legacy `project/` checkout's `scripts/worker.sbatch` and Nest code
  together; a Controller with a worker bundle runs protocol 7 itself.
