# Use project dependencies

Nest supports project-specific Python environments managed by uv.

Given a project containing:

```text
my-project/
├── pyproject.toml
├── uv.lock
└── main.py
```

Use the `project` parameter:

```python
import nest


@nest.remote(gpu=1, project=".")
def compute():
    """Formats a number with the project's humanize dependency."""
    import humanize

    return humanize.intcomma(1234567)


print(compute.remote())
```

Nest transfers the project's `pyproject.toml` and `uv.lock` to the Controller.

`project=` names a **uv project directory** on your machine. It is unrelated to
the Nest Project named by `NEST_PROJECT_ID`, which decides who may run and which
Slurm account is charged; an authenticated Controller needs both settings when
you use dependencies.

The HPC backend prepares an isolated Python environment and caches it for reuse.

Your project's own modules are sent separately and automatically; see
[Send your local source code](source-packaging). Dataset and output directories and
data, media and model files are left out by default (the guide lists the rules and
how to change them): keep data on the HPC filesystem.

## Prepare the dependency files

Add dependencies and update the lockfile before making the call. For the example
above, run this in `my-project/`:

```bash
uv add humanize
```

Run your script from that directory when using `project="."`, or pass an explicit
project path. Nest resolves the path when the function is decorated and reads
`pyproject.toml` and `uv.lock` when the remote call is made. Both files must exist
and be nonempty.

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
