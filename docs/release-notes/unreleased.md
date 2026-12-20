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
