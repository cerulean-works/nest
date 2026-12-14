---
name: design
description: Design, build, polish or review any Cerulean interface (flock, canopy, breadcrumbs, the nest console, granary, or anything built on @cerulean-works/ui) to the house bar, where Linear is the benchmark from layout to motion. Use it whenever a task adds or changes a page, view, panel, dashboard, table, chart, dialog, menu, form, empty state, layout or animation, or asks to redesign, overhaul, clean up, polish or review a UI, even if the user never says "design". Covers the HCI principles (Shneiderman's eight golden rules, Norman, Fitts, Hick), restraint against overdesign, the independent visual check, and opening pull requests to ui when a component is missing.
---

# Design

The Nest Console lives in `console/` and is built on `@cerulean-works/ui`. Its design rules don't live
here. They live in `cerulean-works/ui`, so every Cerulean app follows the same, current version.

Fetch the skill and the foundation it applies from `main`, then follow the skill:

```sh
gh api repos/cerulean-works/ui/contents/.claude/skills/design/SKILL.md -H 'Accept: application/vnd.github.raw'
gh api repos/cerulean-works/ui/contents/docs/design.md -H 'Accept: application/vnd.github.raw'
```

Without `gh`, the repo is public: `https://raw.githubusercontent.com/cerulean-works/ui/main/<path>`.
If neither works, say so and stop. Don't design from memory.

Note the ui commit you fetched (`gh api repos/cerulean-works/ui/commits/main --jq .sha`) in your
report, so a review can see which rules applied.

Where the shared skill says to read the app's `AGENTS.md`, read `docs/source/console.md` (the Console's scope, roles and architecture) and the "Develop the Console" section of `docs/source/developing.md`; Nest has no `AGENTS.md`.

## What comes first

The shared guidance decides how screens look and behave. It sits under this repo's own rules: its
product, security and authorization contract, its docs and agent files, and the scope of the task
you were given. It doesn't widen what the task allows, authorize changes outside it, or waive any
review, CI, release or deploy gate. When the shared skill says to open a pull request to
`cerulean-works/ui` for a missing component, do that only within the task's approved scope, and
otherwise propose it.

## In this repo

- Gates: in `console/`: `pnpm check`, `pnpm lint`, `pnpm test`, `pnpm build`. The built Console is committed under `src/nest/auth/console_assets/app/`, and CI fails on a stale build, so rebuild after a UI change.
- A missing component or panel goes to `cerulean-works/ui` as a pull request, never into this repo
  as a local copy.
