# Install Nest

Nest requires **Python 3.14 or later**. It is not published to PyPI yet: install
it from the GitHub repository. The recommended way is to add it to a
[uv](https://docs.astral.sh/uv/) project, which pins the exact commit in
`uv.lock`.

| You are | Install |
| --- | --- |
| A member of the [hosted Early Access pilot](early-access) | The pinned commit, [below](#install-for-the-hosted-early-access-pilot) |
| A user of the Release deployment once `v0.1.0a5` is published | The release tag, see [Install with uv](#install-with-uv) |
| A developer, or an operator of the Main deployment | The development build, see [Releases and `@main`](#releases-and-main) |
| A user of a self-hosted Nest | The version your operator names |

## Install for the hosted Early Access pilot

Members of the hosted Early Access pilot install one exact commit,
`5aeb74acf464f80ad6da9433dfad79c9b64af486`. The operator confirmed on 2026-11-29
that Cerulean-hosted Nest's Release deployment ran it (see
[What is available today](early-access#what-is-available-today)). The Release
Controller has since been updated (to `ad64942`), but no newer SDK has been
verified against it yet, so install exactly that commit:

```bash
uv init --python 3.14 hello-nest   # only for a new project
cd hello-nest
uv add "nest @ git+https://github.com/cerulean-works/nest@5aeb74acf464f80ad6da9433dfad79c9b64af486"
```

```toml
# pyproject.toml
[tool.uv.sources]
nest = { git = "https://github.com/cerulean-works/nest", rev = "5aeb74acf464f80ad6da9433dfad79c9b64af486" }
```

```toml
# uv.lock
[[package]]
name = "nest"
version = "0.1.0a5"
source = { git = "https://github.com/cerulean-works/nest?rev=5aeb74acf464f80ad6da9433dfad79c9b64af486#5aeb74acf464f80ad6da9433dfad79c9b64af486" }
```

A full commit hash names exactly one tree, so `uv lock --upgrade-package nest`
keeps the same commit. The package reports version `0.1.0a5`, like every commit of
`main` since the version bump, so compare the commit, not the version string.
Change the commit only when your operator announces that the Release deployment
runs a new one. Then follow the [Quickstart](quickstart) from step 2.

**What this commit includes.** Sign-in, Project selection and the blocking
`.remote()` call. It predates [detached executions](detached-executions):
`.submit()`, execution handles and SDK cancellation are not in it. The Release
Controller supports them, but they have not been validated on the live deployment.
It also predates the hosted default, so set `NEST_PROFILE=hosted` with it, as the
[Quickstart](quickstart) does.

## Install with uv

These docs also describe the planned release `v0.1.0a5`, the first pre-release that
includes sign-in. Until it is published, members of the hosted Early Access pilot
install the [pinned commit](#install-for-the-hosted-early-access-pilot) instead.
**First check** that `v0.1.0a5` is listed on the
[Releases page](https://github.com/cerulean-works/nest/releases), and do not
install it until it is: until then it is only *planned*, and the command below may
fail with `failed to fetch branch or tag v0.1.0a5`. That error means the release
is not published yet, not that your setup is wrong: install the
[pinned commit](#install-for-the-hosted-early-access-pilot) if you are in the
hosted pilot, or see [Releases and `@main`](#releases-and-main). Once it is listed,
in a new or existing uv project:

```bash
uv init --python 3.14 my-project   # only for a new project
cd my-project
uv add "nest @ git+https://github.com/cerulean-works/nest@v0.1.0a5"
```

`uv add` records the dependency in `pyproject.toml` and the resolved commit in
`uv.lock`:

```toml
# pyproject.toml
[tool.uv.sources]
nest = { git = "https://github.com/cerulean-works/nest", rev = "v0.1.0a5" }
```

```toml
# uv.lock
[[package]]
name = "nest"
version = "0.1.0a5"
source = { git = "https://github.com/cerulean-works/nest?rev=v0.1.0a5#<commit>" }
```

Run Nest and its `nest` command through the project environment:

```bash
uv run nest --help
uv run python main.py
```

From `v0.1.0a5` on, the hosted profile is the SDK's default: with no `NEST_*`
setting, Nest connects to Cerulean-hosted Nest (`grpc.nest.cerulean.works:443`,
sign-in at `https://nest.cerulean.works`) over verified TLS. For a private,
self-hosted or local Controller, set `NEST_PROFILE=local` or name it with
`NEST_CONTROLLER_ADDRESS`; see
[Connect to Cerulean-hosted Nest](hosted-connection#other-controllers-keep-working).

A tag never moves, so `uv lock --upgrade-package nest` keeps a tag pin on the same
commit. To move to a later release, change `@v0.1.0a5` in `pyproject.toml`. The
release still has to be compatible with the Controller you call: keep the SDK at
or after the commit the Controller was deployed from (see
[below](#sdk-controller-and-hpc-runtime-versions)).

### Releases and `@main`

**Early Access commit** (`5aeb74acf464f80ad6da9433dfad79c9b64af486`, see
[above](#install-for-the-hosted-early-access-pilot)) is what members of the hosted
Early Access pilot install while `v0.1.0a5` is not published.

**Release `v0.1.0a5`** (above) is what an ordinary user of the Release deployment
installs, once it is listed on the
[Releases page](https://github.com/cerulean-works/nest/releases).

**Development build (`@main`).** `main` always exists and gets every fix first,
but it moves with every merge. It is for developers and operators of the Main
deployment. Do not use it with the hosted Early Access profile:

```bash
uv add "nest @ git+https://github.com/cerulean-works/nest@main"
```

```toml
# pyproject.toml
[tool.uv.sources]
nest = { git = "https://github.com/cerulean-works/nest", rev = "main" }
```

```toml
# uv.lock
[[package]]
name = "nest"
version = "0.1.0a5"
source = { git = "https://github.com/cerulean-works/nest?rev=main#<commit>" }
```

An SDK from `@main` can be newer than, and incompatible with, the Controller of
the Release deployment, so do not use it there once the release is published.
Choosing the Main deployment's endpoint stays an explicit setting. To pin a
specific commit, replace `@main` with `@<commit>`.

**Older tags.** `v0.1.0a1` to `v0.1.0a4` predate sign-in: an SDK installed from one
of them has no `nest` command and sends no session, so an authenticated
Controller refuses it. They also all report version `0.1.0a1`. Do not use them
with a shared Controller. See [Release checklist](releasing).

### Install with pip

Without uv, install into a Python 3.14 virtual environment, again once
`v0.1.0a5` is listed on the [Releases page](https://github.com/cerulean-works/nest/releases):

```bash
pip install "git+https://github.com/cerulean-works/nest.git@v0.1.0a5"
```

The development build is `pip install "git+https://github.com/cerulean-works/nest.git@main"`,
and `pip install --upgrade --force-reinstall "git+https://github.com/cerulean-works/nest.git@main"`
updates it.

## Update the SDK

With the Early Access commit pin, update by changing the commit in
`pyproject.toml` when your operator announces a new one (see
[Install for the hosted Early Access pilot](#install-for-the-hosted-early-access-pilot)).
With a release pin, update by changing the tag in `pyproject.toml` (see
[Install with uv](#install-with-uv)). With the development build,
`rev = "main"` names a branch, but `uv.lock` pins the commit that `main` pointed
to when the lock was last resolved. `uv sync` and `uv run` keep installing that
commit, however much `main` has moved since. Refresh the pin explicitly:

```bash
uv lock --upgrade-package nest
uv sync
```

```text
Updated nest v0.1.0a5 (2b2b5f19) -> v0.1.0a5 (cd756014)
```

The version string changes only when a maintainer bumps it, so many commits of
`main` report the same version (`0.1.0a5` in the example). Compare commits, not
versions. Show the commit your environment runs:

```bash
grep -A2 '^name = "nest"' uv.lock
uv run python -c "import importlib.metadata as m, json; print(json.loads(m.distribution('nest').read_text('direct_url.json'))['vcs_info']['commit_id'])"
```

Update when your operator announces a Controller upgrade, and whenever a call is
refused in a way the [troubleshooting table](remote-errors#access-and-onboarding-errors)
does not explain. An SDK older than Nest's session authentication has no `nest`
command (`uv run nest --help` fails) and sends only `x-nest-request-id` with each
call, so an authenticated Controller answers `UNAUTHENTICATED` even after you sign
in with a newer `nest` installed elsewhere.

## SDK, Controller and HPC runtime versions

Three separately deployed pieces must be compatible:

| Piece | Who updates it | How to see its version |
| --- | --- | --- |
| **SDK** (`nest` package in your environment, including the `nest` command) | You, with `uv lock --upgrade-package nest` | The commit in `uv.lock`, as above |
| **Controller** (the gRPC service, sign-in listener and database schema) | The operator, by redeploying the Controller and running `nest-db upgrade` | Ask the operator; `nest-db status` shows the schema |
| **HPC runtime image** (`images/uv-python314.sif`) | The operator, on the cluster | [Build and roll out the HPC runtime image](runtime-image) |

The Nest code and Slurm scripts that jobs run on the cluster are not a separate
piece: each Controller delivers its own (its [worker bundle](deploy#worker-bundle)),
so redeploying the Controller upgrades them too, and no Nest checkout is
installed on the cluster.

Keep your SDK at or after the commit the Controller was deployed from. Your own
`uv.lock` only describes the environment on your machine and, with
`project=`, the dependencies installed for your function on HPC; it never
updates the Controller or the HPC runtime image.

## Next steps

- [Quickstart](quickstart): log in, write `main.py` and run it.
- [Hosted Early Access pilot](early-access): who can join, current limits and
  troubleshooting.
- [Run a local Controller](local-controller) to develop without a cluster or a
  sign-in.
- Hosts running their own Controller also need the
  [deployment prerequisites](deploy).
