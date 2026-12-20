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

## Platforms

- **Platforms whose compute nodes have no network (#435, Phase 1).** A new
  per-Platform setting, `NEST_PLATFORM_<ID>_COMPUTE_NETWORK=full|none`
  (`NEST_SLURM_COMPUTE_NETWORK` in the single-Platform form), defaults to `full`,
  so existing Platforms are unchanged. It is validated at startup and recorded with
  the Platform: database migration `0043_platform_compute_network` adds
  `hpc_platforms.compute_network` (`full` for every existing row). On `none`, the
  Console's *Connect* and run pages say the compute nodes have no internet access,
  the Platforms API and `nest platforms` report it, the SDK warns once per session,
  environment builds run `uv sync` offline and fail fast (exit status 5, read from
  Slurm accounting) when they need downloads, and a recognised network error gets a
  hint from its recorded exception type. The build script takes a fifth argument,
  so deploy `scripts/` (the worker bundle) of the same commit. See *Run where
  compute nodes have no network*.
