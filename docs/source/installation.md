# Install Nest

Nest requires **Python 3.14 or later**. From `v0.1.0b1` on, releases are published to
[PyPI](https://pypi.org/project/cerulean-nest/) as `cerulean-nest`; the earlier tags and the development build install
from the GitHub repository. The recommended way is to add it to a
[uv](https://docs.astral.sh/uv/) project, which pins the exact version (or, from Git,
the exact commit) in `uv.lock`.

| You are | Install |
| --- | --- |
| A member of the [hosted Early Access pilot](early-access), or another user of the Release deployment | The release `v0.1.0b1`, see [Install with uv](#install-with-uv) |
| A developer, or an operator of the Main deployment | The development build, see [Releases and `@main`](#releases-and-main) |
| A user of a self-hosted Nest | The version your operator names |

## Install with uv

These docs describe the release `v0.1.0b1`, the first beta and the first release on
[PyPI](https://pypi.org/project/cerulean-nest/), and the SDK the hosted Early Access pilot installs once it is there,
listed on the [Releases page](https://github.com/cerulean-works/nest/releases), and the Release Console's *Connect* page shows it
(`v0.1.0a5` was the first pre-release that includes sign-in). In a new or existing
uv project:

```bash
uv init --python 3.14 my-project   # only for a new project
cd my-project
uv add "cerulean-nest==0.1.0b1"
```

`uv add` records the dependency in `pyproject.toml` and the resolved release in
`uv.lock`:

```toml
# pyproject.toml
[project]
dependencies = ["cerulean-nest==0.1.0b1"]
```

```toml
# uv.lock
[[package]]
name = "cerulean-nest"
version = "0.1.0b1"
source = { registry = "https://pypi.org/simple" }
```

Install the version the Release deployment runs: its Console's *Connect* page
shows it. If `cerulean-nest` 0.1.0b1 is not on PyPI yet, or PyPI lists it but the
Connect page still shows `v0.1.0a5`, stay on `v0.1.0a5` from Git until Release
moves: in the same project directory, run this **instead of** the `uv add` line
above (install one or the other, never both):

```bash
uv add "nest @ git+https://github.com/cerulean-works/nest@v0.1.0a5"
```

Run Nest and its `nest` command through the project environment:

```bash
uv run nest --help
uv run python main.py
```

`uv run nest --version` (or `uv run nest version`) prints the installed SDK
version as `nest <version>`; in Python it is `nest.__version__`. Both read the
installed package's metadata. SDKs up to and including the `v0.1.0a5` tag have neither:
there, `uv run python -c "import importlib.metadata as m; print(m.version('nest'))"`
prints it. Commits after the `v0.1.0a5` tag have both, and `main` reports the
last released version (`nest 0.1.0a5`) until a maintainer bumps it, so that output
alone doesn't tell you that you installed the release.

From `v0.1.0a5` on, the hosted profile is the SDK's default: with no `NEST_*`
setting, Nest connects to Cerulean-hosted Nest (`grpc.nest.cerulean.works:443`,
sign-in at `https://nest.cerulean.works`) over verified TLS. For a private,
self-hosted or local Controller, set `NEST_PROFILE=local` or name it with
`NEST_CONTROLLER_ADDRESS`; see
[Connect to Cerulean-hosted Nest](hosted-connection#other-controllers-keep-working).

The `==` pin keeps `uv lock --upgrade-package cerulean-nest` on this release. To
move to a later release, change the version in `pyproject.toml`. The
release still has to be compatible with the Controller you call: keep the SDK at
or after the commit the Controller was deployed from (see
[below](#sdk-controller-and-hpc-runtime-versions)).

### Releases and `@main`

**Release `v0.1.0b1`** (above) is what members of the hosted Early Access pilot
and other users of the Release deployment install, once it is on [PyPI](https://pypi.org/project/cerulean-nest/),
listed on the [Releases page](https://github.com/cerulean-works/nest/releases), and the Release Console's *Connect* page shows it.
Until then they stay on `v0.1.0a5`, installed from Git (see above).

**Development build (`@main`).** `main` always exists and gets every fix first,
but it moves with every merge. It is for developers and operators of the Main
deployment. Do not use it with the hosted Early Access profile:

```bash
uv add "cerulean-nest @ git+https://github.com/cerulean-works/nest@main"
```

```toml
# pyproject.toml
[tool.uv.sources]
cerulean-nest = { git = "https://github.com/cerulean-works/nest", rev = "main" }
```

```toml
# uv.lock
[[package]]
name = "cerulean-nest"
version = "0.1.0b1"
source = { git = "https://github.com/cerulean-works/nest?rev=main#<commit>" }
```

An SDK from `@main` can be newer than, and incompatible with, the Controller of
the Release deployment, so do not use it there once the release is published.
Choosing the Main deployment's endpoint stays an explicit setting. To pin a
specific commit, replace `@main` with `@<commit>`. For the Main deployment, its
Console's *Connect* page shows that command with the exact commit Main runs
already filled in; it offers `@main` only when the Controller does not know its
commit, and says so ([Connect to a Project](console#connect-to-a-project)).

Inside a remote call that runs in your project's environment, the Platform
supplies its own `nest` in place of the one your `uv.lock` pins, so
`nest.__version__` and `importlib.metadata.version("cerulean-nest")` (`"nest"` for a
tag up to `v0.1.0a5`) there report the
version of the Platform's worker, not of your lock.

**Older tags.** `v0.1.0a1` to `v0.1.0a4` predate sign-in: an SDK installed from one
of them has no `nest` command and sends no session, so an authenticated
Controller refuses it. They also all report version `0.1.0a1`. Do not use them
with a shared Controller. See [Release checklist](releasing).

**The distribution name.** The development build is the distribution
`cerulean-nest`, the name Nest is published under on PyPI from its next release
(`nest` belongs to another PyPI project). The tags up to `v0.1.0a5` build a
distribution named `nest`, so they install as
`nest @ git+https://github.com/cerulean-works/nest@<tag>`. Both install the same
`nest` package and command, so a project that has one must remove it before adding
the other: for example `uv remove nest` before
`uv add "cerulean-nest @ git+https://github.com/cerulean-works/nest@main"` (with pip,
`pip uninstall nest`).

### Install with pip

Without uv, install the release `v0.1.0b1` from PyPI into a Python 3.14 virtual
environment once it is listed on the
[Releases page](https://github.com/cerulean-works/nest/releases) and the Release Console's *Connect* page shows it (until then,
`pip install "git+https://github.com/cerulean-works/nest.git@v0.1.0a5"`):

```bash
pip install "cerulean-nest==0.1.0b1"
```

The development build is `pip install "cerulean-nest @ git+https://github.com/cerulean-works/nest.git@main"`,
and `pip install --upgrade --force-reinstall "cerulean-nest @ git+https://github.com/cerulean-works/nest.git@main"`
updates it.

## Update the SDK

Before `v0.1.0a5`, the hosted pilot installed the Early Access commit `5aeb74a`
(no `.submit()`). To move from it, or from a Git tag up to `v0.1.0a5` (the
distribution `nest`), to a release on PyPI, remove the old distribution first, once
the release is listed on the [Releases page](https://github.com/cerulean-works/nest/releases) and the Release Console's *Connect* page shows it:

```bash
uv remove nest
uv add "cerulean-nest==0.1.0b1"
```

With a release from PyPI, update by changing the `==` version in `pyproject.toml`
(see [Install with uv](#install-with-uv)). With the development build,
`rev = "main"` names a branch, but `uv.lock` pins the commit that `main` pointed
to when the lock was last resolved. `uv sync` and `uv run` keep installing that
commit, however much `main` has moved since. Refresh the pin explicitly:

```bash
uv lock --upgrade-package cerulean-nest
uv sync
```

```text
Updated cerulean-nest v0.1.0b1 (2b2b5f19) -> v0.1.0b1 (cd756014)
```

The version string changes only when a maintainer bumps it, so many commits of
`main` report the same version (`0.1.0b1` in the example). Compare commits, not
versions. Show the commit a development build runs (a release from PyPI records
only its version, so compare that instead; a Git tag up to `v0.1.0a5` is the
distribution `nest`, not `cerulean-nest`; see
[The distribution name](#releases-and-main)):

```bash
grep -A2 '^name = "cerulean-nest"' uv.lock
uv run python -c "import importlib.metadata as m, json; print(json.loads(m.distribution('cerulean-nest').read_text('direct_url.json'))['vcs_info']['commit_id'])"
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
| **SDK** (`nest` package in your environment, including the `nest` command) | You, with `uv lock --upgrade-package cerulean-nest` for the development build; a release changes its `==` pin | The version (or, for the development build, the commit) in `uv.lock`, as above; `uv run nest --version` works on commits after the `v0.1.0a5` tag (it reports the last released version until the next bump) |
| **Controller** (the gRPC service, sign-in listener and database schema) | The operator, by redeploying the Controller and running `nest-db upgrade` | Ask the operator; `nest-db status` shows the schema |
| **HPC runtime image** (`images/uv-python314.sif`) | The operator, on the cluster | [Build and roll out the HPC runtime image](runtime-image) |

The Nest code and Slurm scripts that jobs run on the cluster are not a separate
piece: each Controller delivers its own (its [worker bundle](deploy#worker-bundle)),
so redeploying the Controller upgrades them too, and no Nest checkout is
installed on the cluster.

Keep your SDK at or after the commit the Controller was deployed from. Your own
`uv.lock` only describes the environment on your machine and, when it is in the
function's [source root](project-dependencies), the dependencies installed for your
function on HPC; it never
updates the Controller or the HPC runtime image.

## Next steps

- [Quickstart](quickstart): log in, write `main.py` and run it.
- [Hosted Early Access pilot](early-access): who can join, current limits and
  troubleshooting.
- [Run a local Controller](local-controller) to develop without a cluster or a
  sign-in.
- Hosts running their own Controller also need the
  [deployment prerequisites](deploy).
