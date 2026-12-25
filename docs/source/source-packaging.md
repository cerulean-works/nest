# Send your local source code

A remote call sends your **local Python source project** with it, so the modules
next to your script import on the HPC worker as they do on your machine. You do
not pass a path:

```text
my-training/
├── pyproject.toml
├── uv.lock
├── train.py
└── models/
    └── model.py
```

```python
# train.py
import nest
from models.model import Model


@nest.remote(gpu=1)
def train():
    """Builds the model from the project's own `models` package."""
    return Model().describe()


print(train.remote())
```

Run it from anywhere: `python my-training/train.py`. Local calls (`train()` and
`train.local()`) package nothing and open no connection.

This is unrelated to the **Nest Project** (`NEST_PROJECT_ID`), which decides who
may run and which Slurm account is charged.

## How Nest finds the project

Nest starts from the first of these that exists and is not part of a Python
installation (`site-packages`, a virtual environment, the interpreter's own
directories, or the installed `nest` package):

1. the file that defines the function,
2. the `__main__` script,
3. the working directory (a notebook or the REPL).

From there it walks up to the nearest directory with a `pyproject.toml`. If an
ancestor's `pyproject.toml` declares a uv workspace (`[tool.uv.workspace]`) that
lists that directory as a member, the whole workspace is sent, so path
dependencies between members work. Nest never uses its own installation path to
choose the project.

If there is no `pyproject.toml`, no source is sent and simple functions run in
the standard Nest runtime, as before. A project that contains the running `nest`
package itself (Nest's own repository) is not sent either: the worker uses its own
Nest.

On the worker, these directories of the project are importable: the root, `src/`
(for a src layout), the `__main__` script's directory, and the import root of
every project module your process has loaded. The function runs with the
extracted project as its working directory, so relative paths to small files in
the project work.

Local packages that the root's `uv.lock` installs from inside the project
(workspace members, `editable = "libs/mylib"`, or path/directory dependencies,
`directory = "mylib"`) are importable too, whether or not your process imported
them: their import root, `<package>/src` for a src layout or `<package>` otherwise,
comes before the root on `sys.path`, so a project directory named like its module
cannot hide the package. This holds when `uv.lock` itself is left out of the
source, which is how such a project runs (see below): Nest still reads the root's
`uv.lock` to find them, without sending it. They import from the sent source and
are not installed: they have no entry points or compiled extensions, and their own
dependencies are only there if the worker environment has them. A local package
outside the source root, or excluded from the source, is not sent. All these paths
are relative to the source root.

A `uv.lock` that installs such packages cannot build the remote environment, so a
remote call whose source holds it is refused before anything is sent (see
[uv workspaces and local path dependencies](project-dependencies#uv-workspaces-and-local-path-dependencies)).
To run with the source alone, leave the lock out:

```toml
[tool.nest.source]
exclude = ["uv.lock"]
```

Workspace members locked as `virtual` install nothing and do not count: such a
lock builds the environment.

## What is sent

In a Git work tree Nest takes the files Git would track (tracked and untracked
files that `.gitignore` does not ignore). If the project is in a Git work tree but
`git` is missing or fails, packaging stops with `SourcePackagingError` rather than
send files `.gitignore` would have left out. Outside a Git work tree it takes every
file under the root. Names are matched without regard to case. It always leaves
out these common credential and environment files (a list of known names, not a
check of what a file contains):

| Category | Examples |
| --- | --- |
| Version control and environments | `.git`, `.hg`, `.venv`, `venv`, any directory with `pyvenv.cfg`, `site-packages`, `node_modules` |
| Caches and build output | `__pycache__`, `*.pyc`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `.tox`, `build`, `dist`, `*.egg-info` |
| Credentials | `.env`, `.env.*`, `.envrc`, `.vault-token`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `.netrc`, `.pypirc`, `.pgpass`, `.htpasswd`, `.git-credentials`, `credentials.json`, `client_secret*.json`, `service-account*.json`, `token.json`, `kubeconfig`, `*.tfvars`, `*.tfstate`, `*.ovpn`, `.ssh`, `.aws`, `.kube` |
| Files named like secrets, unless they are Python source | `*secret*` (`secrets.yaml`, `.streamlit/secrets.toml`), `*credential*`, `*password*`, `*passwd*`, `*api_key*`, `*apikey*`, `*api-key*` |

It also leaves out data by default:

| Category | Examples |
| --- | --- |
| Dataset, output and run directories, unless they are Python packages (hold `__init__.py`) | `data`, `datasets`, `outputs`, `checkpoints`, `logs`, `runs`, `wandb`, `mlruns`, `lightning_logs` |
| Data and model files | `*.csv`, `*.tsv`, `*.jsonl`, `*.pkl`, `*.pickle`, `*.joblib`, `*.npy`, `*.h5`, `*.parquet`, `*.arrow`, `*.xlsx`, `*.pt`, `*.ckpt`, `*.safetensors`, `*.onnx`, `*.bin`, `*.db`, `*.log` |
| Media and archives | `*.png`, `*.jpg`, `*.wav`, `*.mp3`, `*.mp4`, `*.zip`, `*.tar`, `*.gz` |

Keep datasets and checkpoints on the HPC filesystem and read them by path. The
lists are a safety net, not a guarantee: a credential under any other name, or a
secret inside a source or config file, is sent. Keep private files out of the
project directory, or list them in `.gitignore` or in `pyproject.toml`. The SDK follows your application's Python
logging configuration; to see which files were left out (to spot one the code
needs), enable debug logging for `nest.source`, for example with
`logging.basicConfig(level=logging.DEBUG)`.

```toml
[tool.nest.source]
exclude = ["notebooks", "private/*", "*.yaml"]
# Small data files the code needs, brought back from the data rules above.
include = ["assets/*.png", "config/labels.csv"]
```

Each pattern matches a relative path or any path component. `include` only brings
back files that the data rules leave out, never files the credential,
environment or cache rules leave out; `exclude` wins over `include`.

## Limits and errors

| Limit | Value |
| --- | --- |
| Files (and symlinks) | 2,000 |
| One file | 16 MiB |
| All files, uncompressed | 32 MiB |
| Compressed archive | 3 MiB (the request must fit the 4 MiB message limit) |

A symlink is sent as a link only when its target stays inside the project; a
symlink that leaves it (for example `data -> /scratch/data`) is refused with
`nest.source.SourcePackagingError`, which names the file. So are files and
projects over a limit. Nothing is sent then; exclude the file, or pass
`source=False`.

The archive travels in the same request as the pickled arguments, and the two
together must fit the 4 MiB message limit. A call over it raises
`SourcePackagingError` with both sizes before anything is sent; pass large data by
path on the HPC filesystem instead.

## Reproducibility

The archive is deterministic: sorted names, no timestamps or owners, and only
`0644` or `0755` modes. Its identity is `sha256:` of the uncompressed tar, the same
for the same files on any machine. The Controller logs it and records it in the
submission's audit details.

## How it runs

1. The SDK packages the project when `.remote()` or `.submit()` is called and
   sends it in `ExecuteRequest.source`.
2. The Controller verifies the whole archive before anything is authorized,
   recorded, staged or deserialized: sizes, digest, only regular files and
   in-archive symlinks, unique normalized relative names. An invalid archive is
   refused with `INVALID_ARGUMENT` (`invalid_source`).
3. The Controller stages it beside the call's payload. The worker script verifies
   it again and extracts it once per job, before the call starts; the ranks of a
   distributed call share that extraction.
4. The worker puts the project on `sys.path` before it unpickles the call, in
   the Nest runtime and in a [project environment](project-dependencies) alike.

A local Controller (`NEST_EXECUTOR=local`, loopback by default; see
`NEST_CONTROLLER_LOCAL_EXECUTION`) does not use the
archive: it verifies it, logs a warning, and runs the call with the modules its
own Python environment imports, as it ignores dependency files. Start it from the
same checkout as the caller, or pass `source=False` to make that explicit.
Extracting the caller's code into the Controller's process would run it next to
the Controller's own state, so the local executor never does.

## Compatibility

- **Worker script protocol 4.** Calls with source need the Platform's
  `scripts/worker.sbatch` to declare `# nest-worker-protocol: 4`. On an older
  script the Controller refuses such a call with `WorkerProtocolError`
  (`FAILED_PRECONDITION`) before staging anything; ask the operator to update the
  Platform's legacy Nest checkout (Controllers with a
  [worker bundle](deploy#worker-bundle) deliver protocol 4 themselves), or pass
  `source=False`. Calls without source run on
  older scripts as before.
- **Older Controllers** would drop the new request field and run the call against
  their own installed code, so the SDK never sends source to one. Before a call
  with source it asks the Controller once per connection (`GetCapabilities`) and
  sends the call only if the Controller lists `source`. A Controller older than
  that RPC, or one that does not list `source`, gets nothing: the call raises
  `nest.errors.UnsupportedFeatureError` before anything is submitted, on
  `.remote()` and `.submit()` alike. **This is a behaviour change:** because
  source is sent by default, a Controller from before v0.1.0a5 now refuses every
  call from a project with a `pyproject.toml`, where it used to run it against
  its own installed code. In a mixed deployment (an SDK from this release, a
  Controller from an earlier one), pass `@nest.remote(source=False)` until the
  Controller is upgraded; a call without source makes no extra RPC and runs as
  before.
- **Dependency files come from the same root.** When the source root has a
  `uv.lock`, its `pyproject.toml` and `uv.lock`, as packaged here, build the remote
  environment (see [Use project dependencies](project-dependencies)); an excluded
  or symlinked `uv.lock` is not sent. A `uv.lock` that installs local packages
  other than `virtual` workspace members refuses the call before anything is sent,
  unless it is excluded. `source=False` sends neither.
  `project=` is deprecated: it must name the source root when one is found, and
  will be removed in a future release.

## Choose or turn off the source

```python
@nest.remote(source=False)  # send no source
def standalone(): ...


@nest.remote(source="~/work/mono")  # package this root instead of discovering one
def from_root(): ...
```
