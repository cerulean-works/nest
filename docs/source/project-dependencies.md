# Use project dependencies

Nest supports project-specific Python environments managed by uv.

Given a project containing:

```text
my-project/
├── pyproject.toml
├── uv.lock
└── main.py
```

Nest finds this project for you, the same way it finds the
[source it sends](source-packaging#how-nest-finds-the-project): from the file that
defines the function, it walks up to the nearest `pyproject.toml` (or the uv
workspace that lists it). When that **source root** also has a `uv.lock`, remote
calls send its `pyproject.toml` and `uv.lock`, and the remote function runs in an
environment built from them:

```python
import nest


@nest.remote(gpu=1)
def compute():
    """Formats a number with the project's humanize dependency."""
    import humanize

    return humanize.intcomma(1234567)


print(compute.remote())
```

The source root is a **uv project directory** on your machine. It is unrelated to
the Nest Project named by `NEST_PROJECT_ID`, which decides who may run and which
Slurm account is charged; an authenticated Controller needs both when you use
dependencies.

The HPC backend prepares an isolated Python environment and caches it for reuse.

Your project's own modules are sent with the call too; see
[Send your local source code](source-packaging). Dataset and output directories and
data, media and model files are left out by default (the guide lists the rules and
how to change them): keep data on the HPC filesystem.

## Prepare the dependency files

Add dependencies and update the lockfile before making the call. For the example
above, run this in `my-project/`:

```bash
uv add humanize
```

Nest reads `pyproject.toml` and `uv.lock` from the source root when the remote
call is made. They are taken from the packaged source, so they follow its rules:
both must be regular files at the root and included in the source. A `uv.lock`
that is a symlink, listed in `.gitignore` or in `[tool.nest.source] exclude` is
not sent; a symlink that leaves the root or a file over the size limit refuses
the call before anything is sent (see
[Send your local source code](source-packaging)).

Both files are sent as written, like the rest of the source; Nest does not scan
them for secrets. Keep credentials out of them, for example out of index URLs:
environment builds on the HPC use no host or operator credentials anyway. To use another directory, name it with `source=` (for example
`@nest.remote(source="~/my-project")`); its dependency files and its source are
sent together.

If the source root has a `pyproject.toml` but no `uv.lock` (or one that is not
sent, as above), the call runs without a project environment, in the standard Nest
runtime, and Nest prints a one-line hint once: run `uv lock` there to use the
dependencies. A source root without a `pyproject.toml` builds no environment.

### uv workspaces and local path dependencies

The environment is built from `pyproject.toml` and `uv.lock` alone, without the
rest of your project, so it cannot install a package from a local directory.

**Virtual workspace members build.** A workspace member that uv does not
install as a package (`[tool.uv] package = false`, or no `[build-system]` and not
a dependency of the root) is locked as `virtual = "packages/a"`. uv installs nothing for it, so a
`uv.lock` whose only local sources are virtual members and the root itself (`.`)
builds an environment like any other: the remote function runs with the root's
dependencies. Only the root's dependencies are installed, with the project
itself left out. A member's own third-party dependencies are **not** installed,
unless the root depends on that member, in which case uv installs them as part
of the root's dependencies. Members import from the sent source, like the rest
of your project.

**Other local packages refuse the call.** When the source root's `uv.lock`
installs a package from a local directory or file (a workspace member that is a
package, which uv locks as `editable = "packages/a"`, or a `path`/`directory`
dependency), the environment cannot be built. A remote call then fails before
anything is sent, with `nest.source.SourcePackagingError` naming those packages,
rather than running without the environment it asked for. A local call is never
affected. There are three ways out:

- **Run with the source alone, as before.** Leave `uv.lock` out of the source in
  the source root's `pyproject.toml`:

  ```toml
  [tool.nest.source]
  exclude = ["uv.lock"]
  ```

  The call runs in the standard Nest runtime, Nest prints the one-line hint for a
  `uv.lock` that is not sent, and the whole workspace is still sent as source:
  each local package inside the source root imports on the worker from that
  source, ahead of the root (see [Send your local source code](source-packaging)).
  They are not installed: no entry points, no compiled extensions, and no
  third-party dependencies beyond the standard runtime.
- **Make the members virtual.** Set `[tool.uv] package = false` in each listed
  member's `pyproject.toml` and run `uv lock`, if the root does not need them
  installed. The environment then builds as above.
- **Depend on the package from an index or Git** instead of a local path.

The deprecated `project=` still sends such a lock, as before, with a warning; the
build then fails on the HPC.

## Run without the project environment

`@nest.remote(source=False)` sends neither the source nor the dependency files:
the call runs in the standard Nest runtime, with the modules the runtime itself
provides. Use it for a self-contained function, or when the project's lockfile is
not meant for the HPC (for example a `requires-python` that excludes your client's
Python; see below). A directory without a `pyproject.toml` sends neither as well.
The deprecated `project=` is the one exception: it still sends its own files.

## Migrate from `project=`

Earlier releases took the dependency files only from `project=`, such as
`@nest.remote(project=".")`. `project=` is **deprecated** and will be removed in a
future release; remove it. Until then:

- It still sends that directory's `pyproject.toml` and `uv.lock`, also with
  `source=False`, and decorating a function with it emits a `DeprecationWarning`
  that names the discovered source root. When it names the source root, the
  packaged files are sent if the source holds both, else that directory's files
  as before, with a warning on stderr. Those must be regular files (a symlink to
  one is followed) of at most 16 MiB each.
- When a source root is discovered and `project=` names another directory, the
  remote call is refused with `nest.client.ProjectConflictError`, a `ValueError`,
  before anything is sent. Remove `project=`, or choose the root with `source=`.
- The environment is identified by the bytes of the dependency files, so the same
  `pyproject.toml` and `uv.lock` give the same environment ID with or without
  `project=`: an environment already built is reused, not rebuilt.

Import optional dependencies inside the remote function, as in the example.
The user environment is created from the lockfile without installing the project
itself or its development dependencies. The Slurm backend caches environments
using the dependency files and the container runtime identity.

Dependencies pinned to a public Git repository, such as
`uv add "six @ git+https://github.com/benjaminp/six@<commit>"`, are installed
from the lockfile like PyPI packages, provided the host's runtime image includes
Git and compute nodes can reach the repository. Private Git repositories are not
supported yet: builds use no host or operator credentials. See
[Build and roll out the HPC runtime image](runtime-image#git-dependencies-supported-scope).

### `nest` itself is supplied by the worker

The Nest distribution that your `uv.lock` pins is never installed in the remote
environment, whatever its source or name: `nest` from Git, as in
`uv add "nest @ git+https://github.com/cerulean-works/nest@<commit>"` or a release
tag, or `cerulean-nest`, from PyPI or Git. The build installs every other locked package, including `nest`'s own
dependencies, so a Git-pinned `nest` needs no Git on the HPC. In the call, `import
nest` loads the Nest version the Platform's worker runs; `nest.__version__` there
reads `0+unknown`. That `nest` imports against the packages your lock installed,
so the environment must meet its requirements: before running the call, the
worker checks them and, if one is missing or at a version it excludes (a lock made
for an older `nest`, after the Platform upgraded), fails it without running, as a
`RemoteExecutionError` with `remote_type`
`nest.errors.SuppliedNestRequirementsError` that names each unmet requirement.
Update the lock to the Nest the Platform runs (`uv lock --upgrade-package <name>`,
with the distribution name the message gives, or pin its commit) and call again. A lock without either name is not checked. Any
other Git dependency is still installed from Git and needs the runtime image's
Git, as below; without it the build fails and names those packages.

Environment preparation applies to Slurm execution. A local Controller executes
in its own Python environment and does not install the supplied project
dependencies.

Environment creation and queueing count toward the client's RPC deadline. See
[Environment variables and defaults](configuration) for the current limits.

## Installed files are read-only

Do not edit installed packages from your function. On a host that shares their files
between environments to save disk, they are read-only, and writing into one raises
`PermissionError`. Copy what you need to change, for example into the working
directory. See [Environment disk use](deploy#environment-disk-use).

## Python version

Nest ships the function and its arguments with cloudpickle, which only loads in
the Python minor version that pickled them. The remote environment must therefore
run the same Python minor version as your client (Python 3.14 today):

- The HPC backend builds the environment with the runtime image's own Python. It
  never uses a Python that uv would download or one installed earlier under the
  HPC account's home directory.
- The project's `requires-python`, in `pyproject.toml` and in `uv.lock`, must
  allow your client's Python version. Otherwise `.remote()` and `.submit()` raise
  `nest.errors.PythonVersionMismatchError`, a `ValueError`, before anything is
  sent. Allow the version (for example `requires-python = ">=3.14"`), run
  `uv lock`, and call again.
- Before the function is unpickled, the worker compares the remote interpreter's
  version with the one your client recorded when it submitted the call. If they
  differ, the call does not run and raises `RemoteExecutionError` with
  `remote_type` `nest.errors.PythonVersionMismatchError`
  (`nest.errors.PythonVersionUnverifiedError` when the version cannot be
  verified). See
  [Handle remote errors](remote-errors#python-version-mismatch).

This check does not change environment IDs, so an existing environment is not
rebuilt.
