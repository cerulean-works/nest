# Develop Nest and its docs

Install development dependencies:

```bash
uv sync
```

Run the local examples:

```bash
uv run python examples/hello.py
uv run python examples/serialization.py
```

Run the Controller integration tests:

```bash
uv run python -m unittest discover -s tests -v
```

The PostgreSQL tests (migrations, `nest-db`, Controller restart persistence) need a
real server and are skipped without one. Point them at any PostgreSQL 14 or newer
whose user may create databases; each test creates and drops its own database. A
throwaway server can skip the flushes that make commits durable (`fsync`,
`synchronous_commit`, `full_page_writes` off), as CI's do: no test relies on them,
and the database tests run several times faster on a slow disk. Never use these
settings for a server whose data you keep:

```bash
docker run -d --name nest-test-postgres -e POSTGRES_PASSWORD=postgres -p 127.0.0.1:5432:5432 postgres:17 \
    -c fsync=off -c synchronous_commit=off -c full_page_writes=off
export NEST_TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres
uv run pytest tests/test_database.py
```

Two groups need more than one server:

- **TLS tests** need a second, TLS-enabled server whose certificate comes from
  `tests/make_postgres_tls_certs.sh`. Set `NEST_TEST_TLS_DATABASE_URL` (host
  `localhost`), `NEST_TEST_TLS_CA_FILE` and `NEST_TEST_TLS_OTHER_CA_FILE`:

  ```bash
  bash tests/make_postgres_tls_certs.sh /tmp/nest-tls
  docker run -d --name nest-test-postgres-tls -p 127.0.0.1:5433:5432 -e POSTGRES_PASSWORD=postgres \
      -v /tmp/nest-tls:/certs:ro postgres:17 bash -c 'cp /certs/server.* /tmp/ && chown postgres /tmp/server.* && exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/tmp/server.crt -c ssl_key_file=/tmp/server.key -c fsync=off -c synchronous_commit=off -c full_page_writes=off'
  export NEST_TEST_TLS_DATABASE_URL=postgresql://postgres:postgres@localhost:5433/postgres
  export NEST_TEST_TLS_CA_FILE=/tmp/nest-tls/ca.crt NEST_TEST_TLS_OTHER_CA_FILE=/tmp/nest-tls/other-ca.crt
  ```

- **The backup and restore test** needs `pg_dump` and `pg_restore` at least as new
  as the server, on `PATH` or in `NEST_TEST_PG_BIN`.

- **The email tests** (`tests/test_email.py`) need `openssl` on `PATH` to create
  throwaway certificates for the in-process fake SMTP server in
  `tests/fake_smtp.py`; they never contact a real mail provider. Their outbox and
  Controller delivery cases use `NEST_TEST_DATABASE_URL`. See
  [Send email with SMTP](email#test-email-delivery).

CI sets `NEST_TEST_DATABASE_REQUIRED=1`, which turns all of these skips into
failures.

The real-browser tests (`tests/test_cli_login_browser.py`) also need
`NEST_TEST_DATABASE_URL`, and a Chromium for Playwright; without one they are
skipped. CI installs it and sets `NEST_TEST_BROWSER_REQUIRED=1`:

```bash
uv run playwright install chromium
uv run pytest tests/test_cli_login_browser.py
```

### Run the tests in parallel

The development dependencies include `pytest-xdist`. Without options pytest runs the
suite serially; `--numprocesses` (`-n`) spreads tests over worker processes:

```bash
uv run pytest                          # serial
uv run pytest --numprocesses 4         # 4 workers, as each GitHub-hosted CI shard
uv run pytest --numprocesses 8 --cov=src/nest --durations 20
```

Coverage from every worker is combined into one report. The suite is worker-safe:
each PostgreSQL test creates its own randomly named database (and any login role it
needs), servers listen on free ports, and temporary files go to per-test directories.
Checks that read server-wide views, such as `pg_locks`, filter to the test's own
database (`ADVISORY_LOCK_COUNT` in `tests/postgres_fixture.py`), so other workers'
databases never leak in. Keep new tests that way; a test that genuinely cannot share
the server belongs in its own group rather than behind retries or longer timeouts.

Most tests wait on subprocesses, servers and PostgreSQL rather than the CPU, so more
workers than cores still help. Measured on a 4-vCPU machine, the same commit and test
set (852 tests) with coverage:

| Workers | Wall time |
| ------- | --------- |
| serial  | 409 s     |
| 2       | 226 s     |
| 4       | 136 s     |
| 6       | 96 s      |
| 8       | 88 s      |
| 12      | 84 s      |

Many more workers than cores leave timing-sensitive tests short of CPU. Trusted CI runs
are one job on an 8-vCPU [Evergreen runner](#where-ci-runs), with 12 workers. Measured
there with the whole suite (8,713 tests) and coverage (12 workers: mean of three runs;
16: of two; the others ran once):

| Runner  | Workers | Test time | Whole job | vCPU-minutes |
| ------- | ------- | --------- | --------- | ------------ |
| 8 vCPU  | 8       | 636 s     | 709 s     | 95           |
| 8 vCPU  | 12      | 455 s     | 536 s     | 72           |
| 16 vCPU | 16      | 357 s     | 433 s     | 115          |
| 16 vCPU | 24      | 325 s     | 395 s     | 105          |

Fork pull requests run on 4-vCPU GitHub-hosted runners, where one job would exceed its time limit,
so there CI splits the suite into four disjoint shards. `NEST_TEST_SHARD` selects one shard
locally the same way (`tests/sharding.py`): tests are grouped by unittest class,
or by module for plain test functions, and the groups are balanced by the durations
recorded in `tests/test_durations.json`. A group the file does not list yet counts as
its number of tests times the median measured per-test duration. Unset, every test
runs.

```bash
NEST_TEST_SHARD=2/4 uv run pytest --numprocesses 4   # the second of four shards
```

When `NEST_TEST_DURATIONS_OUT` names a file, pytest writes each group's measured
seconds (setup, call and teardown) to it. Every CI run uploads
them, merged if it was sharded, as its `test-durations` artifact. When the shards' test step times
drift apart, replace `tests/test_durations.json` with that artifact from a recent `dev`
run. A stale file only unbalances the shards; it never changes which tests run.

### CI topology

Each pull request runs the workflows its files can affect; a push to `dev` or `main`
runs every one of them, except that `Docs` skips `dev`. A new commit cancels the pull
request's superseded runs; runs for pushes to `main`, tags and manual dispatches are
never cancelled. Each job's `runs-on` holds the rule for [where it runs](#where-ci-runs),
and `tests/test_ci_routing.py` checks that every copy is the same.

- **Tests**: on Evergreen one job, `test (3.14, shard 1/1)`; on GitHub-hosted runners four
  parallel shards and a `coverage` job. Each test job has PostgreSQL 17, a TLS PostgreSQL
  (both throwaway, with `fsync`, `synchronous_commit` and `full_page_writes` off), the
  PostgreSQL 17 client tools, Envoy, promtool and Chromium, and runs its part of the suite
  with coverage. Every shard provisions every fixture, since any
  test can land in any shard. The one job reports its own coverage; the `coverage` job
  combines the shards' and merges their durations.
- **Windows locks**: only the tests of the stored login's lock, on Windows; it fails if one
  is skipped. A pull request runs it only when it changes the lock, the stored login,
  those tests or what they import; every push to `dev` or `main` runs it.
- **Code Quality**: ruff lint, ruff format and ty.
- **Controller container** (`smoke (controller)`): Compose file validation, the
  in-image unittest suite, wheel selection with the image's own uv, and
  `smoke_compose.sh`. It skips pull requests that change only `docs/` or `console/`.
- **Deployment smokes**: nine smoke tests of the Compose and Dokploy deployments, in one
  job on one Controller image (`tests/run_deployment_smoke.sh` lists them): first
  `two-environments`, whose doctor checks look at the whole host, then the others side
  by side. Pull requests run them when they change a deployment file, the database, the
  configuration or how the Controller serves gRPC (the workflow's `paths`). A failed
  one never stops the others, and each has its own log group. They share a Docker
  daemon, so each needs its own names (`tests/smoke_isolation.sh`) and fixed subnets.
  Their PostgreSQL keeps the deployment's own Compose settings, durable commits
  included: they test that deployment.
- **Console**: type check, lint, unit tests and the committed build, on pull requests
  that change `console/` or that build.
- **Deploy images**: builds and checks all five deploy images side by side in one job,
  on pull requests that change what they are built from; see
  [Deploy prebuilt images](deploy-images).
- **Docs**: one job builds the Release text and, on pull requests, the Main rendering.
- **HPC runtime image**: builds the `hpc-runtime` target once as an OCI archive,
  runs `smoke_hpc_runtime.sh` against that exact image and records its manifest.
  Only pushes to `main` and release tags publish to GHCR, from separate jobs; see
  [Published images](runtime-image#published-images).

To build and test the Compose deployment, with Docker Engine running:

```bash
docker build -t nest-controller:test .
bash tests/smoke_compose.sh
```

The smoke test uses local execution and temporary SSH fixtures. It checks the
health check, non-root execution, credential copying, remote calls and errors,
and clean container shutdown. It does not submit real Slurm jobs.

`bash tests/smoke_compose_postgres.sh` checks the database deployments: the
default Compose deployment starts no database, the `local-db` profile starts
PostgreSQL with a file-based password, data survives `down` and `up`, the
Controller and database run independently, and the documented backup and restore
commands work. `bash tests/smoke_compose_postgres_upgrade.sh` runs the documented
PostgreSQL 17 to 18 upgrade and its rollback, and checks that records and the
schema history survive both.

### Where CI runs

Pushes to `dev`, `main` and `release`, pull requests from a branch of this repository
and manual runs use Evergreen CI (`evergreen-ci-*`). Pull requests from forks, tags and
every job that publishes stay on GitHub-hosted runners. The repository variable
`NEST_CI_EVERGREEN` changes that for the trusted events:

| `NEST_CI_EVERGREEN` | Trusted events run on |
| --- | --- |
| unset or `true` | Evergreen |
| `dispatch` | Evergreen for manual runs, GitHub-hosted runners for the rest |
| `false` | GitHub-hosted runners |

**To fall back** when Evergreen is down:

1. Run `gh variable set NEST_CI_EVERGREEN --repo cerulean-works/nest --body false`.
2. Cancel the runs that wait for Evergreen.
3. Re-run **all** their jobs, so that every job gets a new runner.

**Approving a fork's CI run.** A fork can edit the workflows and ask for Evergreen itself,
so the maintainer's approval is what keeps its code off those machines. Read the whole
diff first, check the latest commit again after every push, and never approve a fork's
change to `.github/`. The full rule is in
[Evergreen's docs](https://docs.cerulean.works/infra/main/guide/github-runners/#public).

## Develop the Console

The Management Console is a SvelteKit app in `console/`, whose static build is
committed under `src/nest/auth/console_assets/app/`. It builds with Node.js 24 and
the pnpm that `corepack enable` provides. Run `pnpm dev` in `console/`
for the pages alone, and `pnpm build` before committing a change, since CI fails on
a stale build. See [Manage Projects in the browser](console#develop-the-console).

The listener's own pages (CLI sign-in approval, sign-in results and errors, and
invitations) are rendered by the server in `src/nest/auth/web.py` and link the
Console's built stylesheet. Their classes are styled in
`console/src/lib/listener.css`, from the Console's tokens, so rebuild the Console
after changing either file. `tests/test_listener_pages.py` fails if a template
uses a class the stylesheet lacks.

## Regenerate Protobuf Code

```bash
uv run python -m grpc_tools.protoc \
    -I src \
    --python_out=src \
    --pyi_out=src \
    --grpc_python_out=src \
    src/nest/proto/execution.proto
```

## Documentation layout

Documentation lives in `docs/source/`. Put complete workflows in Guide and API
contracts or settings in Reference. Add every Markdown page exactly once to
`_toctree.yml`, using a path relative to that folder without the `.md` extension.

Guide sections separate audiences: *Get started* and *User guide* for people who
call `.remote()`, the *Operator guide* sections for hosts who deploy and onboard,
and *Contributing*. Keep deployment, recovery and security runbooks out of the
Quickstart. A page's URL depends only on its file name and on Guide versus
Reference, not on its section, so moving a page between Guide sections keeps its
links working; renaming it does not. `tests/test_docs_quickstart.py` runs the
Quickstart's `main.py` and checks the navigation.

API pages use `[[autodoc]]` markers to render Python docstrings. Keep each
documented object on one Reference page so cross-references have one target.

## Preview and validate docs

Install doc-builder into the development environment after `uv sync`:

```bash
uv pip install "git+https://github.com/cerulean-works/doc-builder"
.venv/bin/doc-builder preview nest docs/source
```

The preview requires Node.js 20 or newer and pnpm. It opens at
`http://localhost:5173/nest/main/guide/`.

Check links and build the full HTML site:

```bash
.venv/bin/doc-builder check-links docs/source --package_name nest
.venv/bin/doc-builder build nest docs/source --version main --build_dir build --html
```

That builds the committed Release text. To see the `main` channel as published,
render a copy first; the script edits the directory it is given in place:

```bash
mkdir -p build && rm -rf build/main-source && cp -r docs/source build/main-source
.venv/bin/python scripts/render_docs_channel.py main build/main-source
.venv/bin/doc-builder build nest build/main-source --version main --build_dir build --html
```

Do not use `--not_python_module`: Reference pages import Nest to read its
docstrings. A later `uv sync` can remove doc-builder because it is installed as
an extra development tool; reinstall it before previewing again.

## Publishing

The `Docs` workflow builds and publishes on pushes to `main`, `release` or a `v*`
tag. It can also be run manually from GitHub Actions. The repository needs access to
`DOC_BUILDER_R2_ACCESS_KEY_ID`, `DOC_BUILDER_R2_SECRET_ACCESS_KEY`, and
`CLOUDFLARE_ACCOUNT_ID`.

Every push publishes publicly, to one of three channels:

| Trigger | Published at | Matches |
| --- | --- | --- |
| Push to `main` | [docs.cerulean.works/nest/main/guide/](https://docs.cerulean.works/nest/main/guide/) | The Main (staging) deployment. Moves with every merge. Once `NEST_DOCS_MAIN_CHANNEL` is `true`, its Quickstart has Main's settings and it has a Main-only connection page, rendered at build time (see [Turn on the Main docs channel](releasing#turn-on-the-main-docs-channel)) |
| Push to `release` | [docs.cerulean.works/nest/release/guide/](https://docs.cerulean.works/nest/release/guide/) | The `release` branch head, which the Release deployment deploys when the operator presses Deploy in Dokploy; a push does not deploy by itself (see [Release branch docs](releasing#release-branch-docs)). Moves with every push to `release` |
| Push of a `v*` tag | `docs.cerulean.works/nest/<tag>/guide/` | The tagged commit. Not moved by later pushes; see below for how it can still be republished |

The workflow passes `version: release` to both the build and the publish job for
the `release` branch. Without it, doc-builder's default would publish that branch
over `/nest/main/`.

A manual run (or a re-run) publishes by the ref it runs on: on `main`, `/nest/main/`
with Main's values once the Main channel is on; on `release`, `/nest/release/`; on a tag, it **republishes**
`/nest/<tag>/`; on any other branch, `/nest/main/`, with the committed Release
text and without Main's values. A tag's docs are therefore stable by convention, not
enforced: a manual run or re-run on a tag rebuilds them from the tagged commit's own
sources, but with the current `doc-builder@main`, and replaces what was published.
Do not dispatch on a tag to refresh `/nest/main/`. See the
[doc-builder publishing guide](https://github.com/cerulean-works/doc-builder/blob/main/docs/source/publishing.md)
for reusable workflow details.
