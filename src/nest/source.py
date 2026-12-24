"""
Automatic local source discovery and safe source packaging (E02).

A remote call carries the caller's **local Python source project**, so modules
next to the caller (`from models.model import Model`) import on the HPC worker as
they do locally. Nothing here runs for a local call.

Discovery ([`source.discover`]) starts from the first of these that exists and is
not part of a Python installation (`site-packages`, a virtual environment, the
interpreter's own prefix, or the installed `nest` package): the file that defines
the function, the `__main__` script, then the working directory (a notebook or
REPL). From there it walks up to the nearest `pyproject.toml`; when an ancestor's
`pyproject.toml` declares a uv workspace (`[tool.uv.workspace]`) that lists it as
a member, the workspace root is used instead. Without a `pyproject.toml` nothing
is packaged and the call runs as before. A root that contains the running `nest`
package itself (Nest's own repository) is never packaged either: the worker
brings its own Nest.

Packaging ([`source.package`]) takes the files Git would track (`git ls-files
--cached --others --exclude-standard`, so `.gitignore` applies; inside a Git work
tree a missing or failing Git is an error) or, outside a Git work tree, every file
under the root, then always drops version-control and
virtual-environment directories, caches and files with common credential names
(by name only, not content: `EXCLUDED_DIRS`,
`EXCLUDED_FILES`, and non-Python files named like secrets, `SECRET_WORDS`), any
pattern listed in the project's `[tool.nest.source] exclude`, and by default data:
dataset and output directories (`DATA_DIRS`) and data, media, archive and model
files (`DATA_FILES`), which `[tool.nest.source] include` can bring back. A symlink
that leaves the root is refused,
as are oversized files and archives over the limits below. The archive is a gzip
of a deterministic tar (sorted names, no timestamps or owners, normalized modes),
identified by `sha256:` of the uncompressed tar.

The Controller verifies the archive ([`source.verify`]) before anything is
recorded, staged or deserialized, and the worker verifies it again and extracts
it into its job directory ([`source.extract`]) before the call is unpickled.

This module needs only the standard library.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import os
import posixpath
import shutil
import stat
import subprocess
import sys
import sysconfig
import tarfile
import tomllib
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath, PureWindowsPath

logger = logging.getLogger(__name__)

MAX_FILES = 2000
"""Most files (and symlinks) one source archive holds."""

MAX_FILE_BYTES = 16 * 1024 * 1024
"""Largest single file in a source archive."""

MAX_TOTAL_BYTES = 32 * 1024 * 1024
"""Most bytes of file content in one source archive, before compression."""

MAX_ARCHIVE_BYTES = 3 * 1024 * 1024
"""Largest compressed archive: the request must fit the 4 MiB gRPC message limit."""

MAX_PATH_BYTES = 1024
"""Longest member name, in UTF-8 bytes."""

MAX_PYTHON_PATHS = 64
"""Most archive directories put on `sys.path`."""

ARCHIVE_FILE = "source.tar.gz"
"""The staged archive, in the attempt's artifact directory."""

MANIFEST_FILE = "source.json"
"""The Controller's record of the staged archive's digest and `sys.path` entries."""

SOURCE_DIR = "source"
"""The directory the worker extracts the archive into, beside `input.pkl`."""

EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".eggs",
        ".ipynb_checkpoints",
        "node_modules",
        ".idea",
        ".vscode",
        ".cache",
        "build",
        "dist",
        "site-packages",
        "dist-packages",
        ".ssh",
        ".aws",
        ".azure",
        ".gnupg",
        ".kube",
        ".docker",
        ".nest",
    }
)
"""Directory names never packaged. Any directory holding `pyvenv.cfg`, and
`*.egg-info`, are skipped too."""

EXCLUDED_FILES = (
    ".env",
    ".env.*",
    ".envrc",
    ".vault-token",
    "vault-token",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "*.ppk",
    "*.gpg",
    "*.asc",
    "*.ovpn",
    ".netrc",
    ".pypirc",
    ".npmrc",
    ".pgpass",
    ".htpasswd",
    ".boto",
    ".s3cfg",
    ".dockercfg",
    ".git-credentials",
    "credentials.json",
    "client_secret*.json",
    "service-account*.json",
    "service_account*.json",
    "*serviceaccount*.json",
    "token.json",
    "*.token",
    "kubeconfig",
    "*.kubeconfig",
    "*.tfvars",
    "*.tfvars.json",
    "*.tfstate",
    "*.tfstate.*",
    "*.pyc",
    "*.pyo",
    ".DS_Store",
)
"""File names (shell patterns, matched case-insensitively) never packaged:
credentials, bytecode and clutter."""

SECRET_WORDS = (
    "*secret*",
    "*credential*",
    "*password*",
    "*passwd*",
    "*api_key*",
    "*apikey*",
    "*api-key*",
)
"""Name patterns (case-insensitive) never packaged unless the file is Python
source: `secrets.yaml`, `.streamlit/secrets.toml`, `db_password.txt`. A module
such as `secret_sharing.py` is still packaged, so it stays importable."""

DATA_DIRS = frozenset(
    {
        "data",
        "dataset",
        "datasets",
        "output",
        "outputs",
        "checkpoints",
        "logs",
        "runs",
        "wandb",
        "mlruns",
        "lightning_logs",
    }
)
"""Directory names (case-insensitive) holding datasets, outputs and run logs,
never packaged unless the directory is a Python package (holds `__init__.py`); its
data files are still dropped by `DATA_FILES`. `[tool.nest.source] include` brings
files back."""

DATA_FILES = (
    "*.csv",
    "*.tsv",
    "*.jsonl",
    "*.ndjson",
    "*.pkl",
    "*.pickle",
    "*.joblib",
    "*.xls",
    "*.xlsx",
    "*.mat",
    "*.nc",
    "*.avro",
    "*.orc",
    "*.msgpack",
    "*.bin",
    "*.log",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.bmp",
    "*.tif",
    "*.tiff",
    "*.webp",
    "*.wav",
    "*.mp3",
    "*.flac",
    "*.ogg",
    "*.m4a",
    "*.mp4",
    "*.avi",
    "*.mov",
    "*.mkv",
    "*.webm",
    "*.gz",
    "*.bz2",
    "*.xz",
    "*.zst",
    "*.rar",
    "*.pt",
    "*.pth",
    "*.ckpt",
    "*.safetensors",
    "*.onnx",
    "*.npy",
    "*.npz",
    "*.h5",
    "*.hdf5",
    "*.parquet",
    "*.arrow",
    "*.feather",
    "*.tfrecord",
    "*.lmdb",
    "*.sqlite",
    "*.sqlite3",
    "*.db",
    "*.zip",
    "*.tar",
    "*.tar.gz",
    "*.tgz",
    "*.7z",
)
"""Data, media, archive and model files (case-insensitive) never packaged: keep
them on the HPC filesystem. `[tool.nest.source] include` brings files back."""

SOURCE_SUFFIXES = frozenset({".py", ".pyi"})
"""Python source, never dropped by `SECRET_WORDS`."""

_TAR_OVERHEAD = MAX_FILES * 4096 + 10240
"""Bound on tar headers and padding in an archive of `MAX_FILES` members."""


class SourcePackagingError(ValueError):
    """The caller's source project cannot be packaged safely; nothing was sent."""


class InvalidSourceError(ValueError):
    """A source archive is malformed, unsafe, over a limit, or not the one described."""


@dataclass(frozen=True)
class SourceRoot:
    """
    A discovered source project.

    Attributes:
        root (`Path`): The resolved project root.
        python_paths (`tuple[str, ...]`): Directories relative to `root` (POSIX,
            `"."` for the root) that hold the caller's importable modules.
    """

    root: Path
    python_paths: tuple[str, ...]


@dataclass(frozen=True)
class SourcePackage:
    """
    A packaged source project, ready to send.

    Attributes:
        root (`Path`): The project root it was taken from.
        archive (`bytes`): gzip-compressed deterministic tar.
        digest (`str`): `sha256:` of the uncompressed tar.
        python_paths (`tuple[str, ...]`): Archive directories for `sys.path`, in
            order: the import roots of the local packages the root's `uv.lock`
            installs from inside the root (see [`source.local_import_roots`]),
            whether the lock is packaged or left out of the source, then the
            discovered ones that the archive holds.
        files (`int`): Members in the archive.
        size (`int`): Bytes of file content, before compression.
        python_sources (`Mapping[str, bytes]`): The archive's regular `.py` files
            by path, as sent (see `code_files`).
    """

    root: Path
    archive: bytes
    digest: str
    python_paths: tuple[str, ...]
    files: int
    size: int
    python_sources: Mapping[str, bytes] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class VerifiedSource:
    """A source archive that passed [`source.verify`], with its uncompressed tar."""

    digest: str
    python_paths: tuple[str, ...]
    files: int
    size: int
    tar: bytes


# Discovery


def _nest_package_dir() -> Path:
    return Path(__file__).resolve().parent


def _installation_dirs() -> list[Path]:
    """The interpreter's own directories: never a user's source project."""
    candidates = {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix}
    candidates.update(v for k, v in sysconfig.get_paths().items() if k != "scripts")
    dirs = []
    for value in candidates:
        try:
            dirs.append(Path(value).resolve())
        except OSError:
            continue
    return dirs


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _is_installation(path: Path, *, nest: bool = True) -> bool:
    """
    Whether `path` lies in a Python installation, a virtual environment or (unless
    `nest` is `False`) the running Nest package.
    """
    if any(part in ("site-packages", "dist-packages") for part in path.parts):
        return True
    if nest and _inside(path, _nest_package_dir()):
        return True
    for parent in (path, *path.parents):
        if (parent / "pyvenv.cfg").is_file():
            return True
    # A project may live under a prefix only when that prefix is the filesystem root.
    return any(_inside(path, d) and len(d.parts) > 1 for d in _installation_dirs())


def _defining_file(func: Callable) -> Path | None:
    import inspect

    target = inspect.unwrap(func)
    code = getattr(target, "__code__", None)
    if code is None:
        # A callable instance: the code of its class's `__call__`.
        call = inspect.getattr_static(type(target), "__call__", None)
        code = getattr(call, "__code__", None)
    if code is not None and code.co_filename and not code.co_filename.startswith("<"):
        return Path(code.co_filename)
    module = sys.modules.get(getattr(target, "__module__", "") or "")
    file = getattr(module, "__file__", None)
    return Path(file) if file else None


def _entry_points(func: Callable) -> Iterator[Path]:
    """The function's file, the `__main__` script, then the working directory."""
    defining = _defining_file(func)
    if defining is not None:
        yield defining
    main = getattr(sys.modules.get("__main__"), "__file__", None)
    if main:
        yield Path(main)
    yield Path.cwd()


def _workspace_root(project: Path) -> Path:
    """The uv workspace that lists `project` as a member, else `project`."""
    for parent in project.parents:
        pyproject = parent / "pyproject.toml"
        if not pyproject.is_file():
            continue
        try:
            config = tomllib.loads(pyproject.read_text(encoding="utf-8-sig"))
        except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError:
            continue
        workspace = config.get("tool", {}).get("uv", {}).get("workspace")
        if not isinstance(workspace, dict):
            continue
        members = [m for m in workspace.get("members", []) if isinstance(m, str)]
        excluded = [m for m in workspace.get("exclude", []) if isinstance(m, str)]
        relative = project.relative_to(parent).as_posix()
        if any(fnmatchcase(relative, m) for m in members) and not any(
            fnmatchcase(relative, m) for m in excluded
        ):
            return parent
    return project


def find_root(start: Path) -> Path | None:
    """
    The source root for an entry point: the nearest directory at or above `start`
    with a `pyproject.toml`, widened to the uv workspace that lists it as a
    member. `None` when there is none.
    """
    start = start.resolve()
    directory = start if start.is_dir() else start.parent
    for candidate in (directory, *directory.parents):
        if (candidate / "pyproject.toml").is_file():
            return _workspace_root(candidate)
    return None


def _import_root(module_name: str, file: Path) -> Path | None:
    """The `sys.path` entry from which `module_name` imports as `file`."""
    parts = module_name.split(".")
    package = file.stem == "__init__"
    directory = file.parent
    names = parts if package else parts[:-1]
    if not package and file.stem != parts[-1]:
        return None
    for name in reversed(names):
        if directory.name != name:
            return None
        directory = directory.parent
    return directory


def _excluded_parts(relative: PurePosixPath) -> bool:
    return any(part in EXCLUDED_DIRS or part.endswith(".egg-info") for part in relative.parts[:-1])


def _python_paths(root: Path) -> list[str]:
    """
    Archive directories that hold the caller's importable modules: the root, its
    `src/` directory when it is not a package, the `__main__` script's directory,
    and the import root of every loaded module that lives in the project.
    """
    found = {root}
    if (root / "src").is_dir() and not (root / "src" / "__init__.py").exists():
        found.add(root / "src")
    for name, module in list(sys.modules.items()):
        file = getattr(module, "__file__", None)
        if not file:
            continue
        try:
            path = Path(file).resolve()
        except OSError:
            continue
        if not _inside(path, root) or _is_installation(path):
            continue
        if _excluded_parts(PurePosixPath(path.relative_to(root).as_posix())):
            continue
        spec = getattr(module, "__spec__", None)
        spec_name = getattr(spec, "name", None)
        if name == "__main__" and not spec_name:
            base: Path | None = path.parent
        else:
            base = _import_root(spec_name or name, path)
        if base is not None and _inside(base, root):
            found.add(base)
    return sorted(p.relative_to(root).as_posix() or "." for p in found)


def discover(func: Callable, root: Path | None = None) -> SourceRoot | None:
    """
    Finds the caller's source project for a remote call of `func`.

    Args:
        func (`Callable`): The function being called remotely.
        root (`Path`, *optional*): An explicit project root (`source=` on
            [`remote.remote`]), used instead of discovery.

    Returns:
        [`source.SourceRoot`] | `None`: The project, or `None` when there is no
            `pyproject.toml` above the entry point or the root contains the
            running Nest package itself.
    """
    if root is not None:
        resolved = Path(root).expanduser().resolve()
        if not resolved.is_dir():
            raise SourcePackagingError(f"source={root!s} is not a directory")
        project: Path | None = resolved
    else:
        project = None
        for entry in _entry_points(func):
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if not resolved.exists() or _is_installation(resolved):
                continue
            project = find_root(resolved)
            break
    if project is None:
        return None
    nest_dir = _nest_package_dir()
    if _inside(nest_dir, project) and not _is_installation(nest_dir, nest=False):
        return None
    return SourceRoot(project, tuple(_python_paths(project)))


LOCAL_SOURCES = ("editable", "path", "directory")
"""
`uv.lock` package source kinds whose package uv installs from a local directory or
file. A `virtual` one (a workspace member that is not a package) installs nothing,
so it is not among them (#483).
"""


def _lock_sources(uv_lock: bytes, kinds: Iterable[str]) -> set[str]:
    """The `source` values of `kinds` in `uv.lock`; an unreadable lock has none."""
    try:
        lock = tomllib.loads(uv_lock.decode("utf-8-sig"))
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        return set()
    packages = lock.get("package", [])
    if not isinstance(packages, list):
        return set()
    found = set()
    for package in packages:
        source = package.get("source") if isinstance(package, dict) else None
        if not isinstance(source, dict):
            continue
        for kind in kinds:
            value = source.get(kind)
            if isinstance(value, str) and value:
                found.add(value)
    return found


def local_packages(uv_lock: bytes) -> list[str]:
    """
    The local sources other than the root (`.`) that `uv.lock` installs packages
    from, as the lock names them: workspace members that are packages
    (`editable`) and path or directory dependencies. The Controller builds an
    environment from `pyproject.toml` and `uv.lock` alone, without them, so such a
    lock cannot be built there. A `virtual` member installs nothing and is not
    named: a lock whose only local sources are `virtual` members builds (#483). An
    unreadable lock names none.
    """
    return sorted(v for v in _lock_sources(uv_lock, LOCAL_SOURCES) if v != ".")


def local_package_dir(value: str) -> str | None:
    """
    A `uv.lock` source path (relative to the root, where uv keeps the lock),
    normalized, or `None` for the root itself or a path outside it.
    """
    if PureWindowsPath(value).is_absolute() or PurePosixPath(value).is_absolute():
        return None
    normalized = posixpath.normpath(value.replace("\\", "/"))
    if normalized == "." or normalized == ".." or normalized.startswith("../"):
        return None
    return normalized


def local_import_roots(uv_lock: bytes, directories: set[str], files: set[str]) -> list[str]:
    """
    The `sys.path` entries of the local packages `uv.lock` installs from inside
    the root (workspace members and path/directory dependencies; see
    [`source.local_packages`]): `<pkg>/src` when the archive has that directory
    and it is not a package itself, otherwise `<pkg>`. A package outside the root,
    or whose directory the archive does not hold (excluded, or a file such as a
    wheel), adds none. The paths are relative to the root, like every Python path.

    Args:
        uv_lock (`bytes`): The root's `uv.lock`, as packaged or, when the source
            leaves it out, as on disk.
        directories (`set[str]`): The archive's directories (`"."` and every parent
            of a member).
        files (`set[str]`): The archive's regular files.
    """
    found = []
    for value in sorted(_lock_sources(uv_lock, LOCAL_SOURCES)):
        package = local_package_dir(value)
        if package is None:
            continue
        src = f"{package}/src"
        if src in directories and f"{src}/__init__.py" not in files:
            found.append(src)
        elif package in directories:
            found.append(package)
    return sorted(set(found))


# Packaging


@dataclass(frozen=True)
class _Patterns:
    """`[tool.nest.source]` of the root's `pyproject.toml`."""

    exclude: tuple[str, ...] = ()
    include: tuple[str, ...] = ()


def _project_patterns(root: Path) -> _Patterns:
    """`[tool.nest.source] exclude` and `include` of the root's `pyproject.toml`."""
    try:
        config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return _Patterns()
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise SourcePackagingError(f"Cannot read {root / 'pyproject.toml'}: {exc}") from exc
    table = config.get("tool", {}).get("nest", {}).get("source", {})
    found = {}
    for key in ("exclude", "include"):
        patterns = table.get(key, [])
        if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
            raise SourcePackagingError(f"[tool.nest.source] {key} must be a list of strings")
        found[key] = tuple(p.strip("/") for p in patterns if p.strip("/"))
    return _Patterns(**found)


def _data_dir(directory: Path) -> bool:
    """A dataset or output directory that is not a Python package."""
    return directory.name.lower() in DATA_DIRS and not (directory / "__init__.py").exists()


def _in_git_work_tree(root: Path) -> bool:
    """Whether `root` or an ancestor holds `.git` (a directory, or a worktree's file)."""
    return any((directory / ".git").exists() for directory in (root, *root.parents))


def _git_files(root: Path) -> list[str] | None:
    """Files Git would track under `root`, or `None` outside a Git work tree.

    Inside a Git work tree, a Git that is missing or fails is an error rather than
    a reason to fall back to every file under the root: the fallback would ignore
    `.gitignore`, which is where most projects keep their private files.
    """
    if not _in_git_work_tree(root):
        return None
    hint = "Fix Git, or pass source=False to send no source."
    git = shutil.which("git")
    if git is None:
        raise SourcePackagingError(
            f"{root} is in a Git work tree but git is not on PATH, so .gitignore cannot "
            f"be applied. {hint}"
        )
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        result = subprocess.run(
            [git, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            env=env,
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SourcePackagingError(f"git ls-files failed in {root}: {exc}. {hint}") from exc
    if result.returncode != 0:
        detail = os.fsdecode(result.stderr).strip() or f"exit status {result.returncode}"
        raise SourcePackagingError(f"git ls-files failed in {root}: {detail}. {hint}")
    return sorted({os.fsdecode(p) for p in result.stdout.split(b"\0") if p})


def _walk_files(root: Path) -> list[str]:
    """Every file and symlink under `root`, without following symlinked directories."""
    found = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        base = Path(directory)
        kept = []
        for name in dirs:
            path = base / name
            if path.is_symlink():
                files.append(name)
            elif name not in EXCLUDED_DIRS and not (path / "pyvenv.cfg").exists():
                kept.append(name)
        dirs[:] = sorted(kept)
        found.extend((base / name).relative_to(root).as_posix() for name in files)
    return sorted(found)


def _matches(relative: str, patterns: Iterable[str]) -> bool:
    parts = relative.split("/")
    for pattern in patterns:
        if fnmatchcase(relative, pattern) or any(fnmatchcase(part, pattern) for part in parts):
            return True
        if "/" in pattern and relative.startswith(pattern + "/"):
            return True
    return False


def _excluded(relative: str, root: Path, patterns: _Patterns) -> bool:
    path = PurePosixPath(relative)
    name = path.name
    lowered = name.lower()
    # A `.git` file (a worktree's pointer) is excluded like the directory.
    if _excluded_parts(path) or name in EXCLUDED_DIRS:
        return True
    if any(fnmatchcase(lowered, p.lower()) for p in EXCLUDED_FILES):
        return True
    if path.suffix.lower() not in SOURCE_SUFFIXES and any(
        fnmatchcase(lowered, p) for p in SECRET_WORDS
    ):
        return True
    if _matches(relative, patterns.exclude):
        return True
    parents = [p for p in path.parents if p != PurePosixPath(".")]
    if any((root / parent / "pyvenv.cfg").exists() for parent in parents):
        return True
    # Data is dropped by default; `include` brings it back, never credentials.
    is_data = any(fnmatchcase(lowered, p) for p in DATA_FILES) or any(
        _data_dir(root / parent) for parent in parents
    )
    return is_data and not _matches(relative, patterns.include)


def _read_regular(path: Path, limit: int) -> tuple[bytes, int]:
    """A regular file's bytes and mode, opened without following a symlink."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise SourcePackagingError(f"{path} changed while it was being packaged")
        data = handle.read(limit + 1)
    return data, info.st_mode


def _tar_info(name: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def package(source: SourceRoot) -> SourcePackage:
    """
    Packages a discovered source project.

    Raises:
        [`source.SourcePackagingError`]: If a symlink leaves the root, a file or
            the whole project is over a limit, or the project's exclusions are
            invalid. The message names the file and how to exclude it.
    """
    root = source.root
    patterns = _project_patterns(root)
    listed = _git_files(root)
    candidates = listed if listed is not None else _walk_files(root)
    hint = (
        "Exclude it with .gitignore or [tool.nest.source] exclude in pyproject.toml, "
        "or pass source=False to send no source."
    )

    entries: list[tuple[str, bytes | None, int, str | None]] = []
    total = 0
    left_out: list[str] = []
    for relative in candidates:
        if _excluded(relative, root, patterns):
            left_out.append(relative)
            continue
        path = root / relative
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue  # Tracked by Git but deleted locally.
        if stat.S_ISLNK(info.st_mode):
            target = path.resolve()
            if not _inside(target, root):
                raise SourcePackagingError(
                    f"{relative} is a symlink that leaves the project root {root}. {hint}"
                )
            link = posixpath.relpath(
                target.relative_to(root).as_posix(), posixpath.dirname(relative) or "."
            )
            entries.append((relative, None, 0o777, link))
        elif stat.S_ISREG(info.st_mode):
            if info.st_size > MAX_FILE_BYTES:
                raise SourcePackagingError(
                    f"{relative} is {info.st_size} bytes, over the {MAX_FILE_BYTES}-byte "
                    f"limit for one source file. {hint}"
                )
            data, mode = _read_regular(path, MAX_FILE_BYTES)
            if len(data) > MAX_FILE_BYTES:
                raise SourcePackagingError(f"{relative} grew over the source file limit. {hint}")
            entries.append((relative, data, 0o755 if mode & 0o100 else 0o644, None))
            total += len(data)
        if len(entries) > MAX_FILES:
            raise SourcePackagingError(
                f"The source project {root} has more than {MAX_FILES} files to send. {hint}"
            )
        if total > MAX_TOTAL_BYTES:
            largest = sorted(
                ((len(d), n) for n, d, _, _ in entries if d is not None), reverse=True
            )[:5]
            listing = ", ".join(f"{n} ({s} bytes)" for s, n in largest)
            raise SourcePackagingError(
                f"The source project {root} has more than {MAX_TOTAL_BYTES} bytes to send; "
                f"the largest files are {listing}. {hint}"
            )

    for name, *_ in entries:
        if len(name.encode()) > MAX_PATH_BYTES:
            raise SourcePackagingError(f"{name[:80]}... has a path over {MAX_PATH_BYTES} bytes")

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, data, mode, link in sorted(entries, key=lambda e: e[0]):
            info = _tar_info(name)
            info.mode = mode
            if link is not None:
                info.type = tarfile.SYMTYPE
                info.linkname = link
                tar.addfile(info)
            else:
                assert data is not None
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    tar_bytes = buffer.getvalue()
    archive = gzip.compress(tar_bytes, compresslevel=9, mtime=0)
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise SourcePackagingError(
            f"The source project {root} compresses to {len(archive)} bytes, over the "
            f"{MAX_ARCHIVE_BYTES}-byte limit. {hint}"
        )
    directories = _directories(name for name, *_ in entries)
    lock = next((d for n, d, _, _ in entries if n == "uv.lock" and d is not None), None)
    if lock is None:
        # Left out of the source, as `[tool.nest.source] exclude` does to run a
        # workspace without an environment (#483): its local packages still import
        # from the source. Only directories the archive holds are named.
        lock = _unsent_lock(root)
    regular = {name for name, data, _, _ in entries if data is not None}
    local = local_import_roots(lock or b"", directories, regular)
    # Discovered paths keep priority for the cap; a local root is never among them,
    # so its place does not depend on what the client process imported.
    found = [p for p in source.python_paths if p in directories and p not in local]
    found = found[:MAX_PYTHON_PATHS]
    local = local[: MAX_PYTHON_PATHS - len(found)]
    # Ahead of the root, so a project directory named like its module (which would
    # import as an empty namespace package) cannot shadow the package (#366).
    python_paths = (*local, *found)
    if left_out:
        # A file the code needs may have matched a default rule: say which were left out.
        logger.debug(
            "Source files left out root=%s count=%s files=%s",
            root,
            len(left_out),
            ", ".join(left_out[:200]) + (" ..." if len(left_out) > 200 else ""),
        )
    return SourcePackage(
        root=root,
        archive=archive,
        digest="sha256:" + hashlib.sha256(tar_bytes).hexdigest(),
        python_paths=python_paths,
        files=len(entries),
        size=total,
        python_sources={
            name: data for name, data, _, _ in entries if data is not None and name.endswith(".py")
        },
    )


def _unsent_lock(root: Path) -> bytes | None:
    """
    The root's `uv.lock` when the source leaves it out, read only to find the
    import roots of its local packages, never sent: a regular file (not a symlink)
    of at most [`source.MAX_FILE_BYTES`], else `None`.
    """
    try:
        # A FIFO or device is never opened, so never waited on.
        if not stat.S_ISREG((root / "uv.lock").lstat().st_mode):
            return None
        data, _ = _read_regular(root / "uv.lock", MAX_FILE_BYTES)
    except OSError, SourcePackagingError:
        return None
    return data if len(data) <= MAX_FILE_BYTES else None


def _directories(names: Iterable[str]) -> set[str]:
    """`"."` and every directory that contains a member."""
    found = {"."}
    for name in names:
        parent = posixpath.dirname(name)
        while parent:
            found.add(parent)
            parent = posixpath.dirname(parent)
    return found


# Verification and extraction


def _check_name(name: object, what: str) -> str:
    if not isinstance(name, str) or not name:
        raise InvalidSourceError(f"The source archive has an empty {what}")
    shown = name[:120]
    if len(name.encode("utf-8", "surrogatepass")) > MAX_PATH_BYTES:
        raise InvalidSourceError(f"The source archive's {what} {shown!r} is too long")
    if "\0" in name or "\\" in name or name.startswith("/"):
        raise InvalidSourceError(f"The source archive's {what} {shown!r} is not a relative path")
    if posixpath.normpath(name) != name or any(p in ("", ".", "..") for p in name.split("/")):
        raise InvalidSourceError(f"The source archive's {what} {shown!r} is not a normalized path")
    return name


def packaged_file(package: SourcePackage, name: str) -> bytes | None:
    """
    The bytes of the regular file `name` (a POSIX path relative to the root) as
    packaged in `package`, or `None` when the package does not hold it as a
    regular file: missing, excluded from the source, or a symlink. Reading the
    package, not the disk, keeps every exclusion, symlink and size rule of
    [`source.package`] and the exact bytes sent as source.
    """
    with tarfile.open(fileobj=io.BytesIO(package.archive), mode="r:gz") as tar:
        try:
            member = tar.getmember(name)
        except KeyError:
            return None
        if not member.isfile():
            return None
        handle = tar.extractfile(member)
        return handle.read() if handle is not None else None


def unsent_local_packages(package: SourcePackage, local: Iterable[str]) -> list[str]:
    """
    The entries of `local` (`uv.lock` source paths, see [`source.local_packages`])
    that `package` does not hold: outside the root, or a directory or file the
    source left out.
    """
    with tarfile.open(fileobj=io.BytesIO(package.archive), mode="r:gz") as tar:
        names = tar.getnames()
    present = _directories(names) | set(names)
    return [v for v in local if (d := local_package_dir(v)) is None or d not in present]


def verify(archive: bytes, digest: str, python_paths: Iterable[str]) -> VerifiedSource:
    """
    Checks a source archive completely, without writing anything.

    Its compressed and uncompressed sizes stay within the limits; the SHA-256 of
    the uncompressed tar is `digest`; every member is a regular file or a symlink
    with a unique, normalized, relative name, no member lies under a symlink or a
    file, and every symlink's target stays inside the archive; and each
    `python_paths` entry is `"."` or a directory of the archive.

    Raises:
        [`source.InvalidSourceError`]: If any check fails.
    """
    if not isinstance(digest, str) or not (
        digest.startswith("sha256:")
        and len(digest) == 71
        and all(c in "0123456789abcdef" for c in digest[7:])
    ):
        raise InvalidSourceError("The source archive's digest is not sha256:<64 hex digits>")
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise InvalidSourceError(f"The source archive exceeds {MAX_ARCHIVE_BYTES} bytes")
    inflater = zlib.decompressobj(wbits=31)
    try:
        tar_bytes = inflater.decompress(archive, MAX_TOTAL_BYTES + _TAR_OVERHEAD + 1)
    except zlib.error:
        raise InvalidSourceError("The source archive is not gzip data") from None
    if len(tar_bytes) > MAX_TOTAL_BYTES + _TAR_OVERHEAD or inflater.unconsumed_tail:
        raise InvalidSourceError("The source archive is too large once decompressed")
    if not inflater.eof or inflater.unused_data:
        raise InvalidSourceError("The source archive is truncated or has trailing data")
    if "sha256:" + hashlib.sha256(tar_bytes).hexdigest() != digest:
        raise InvalidSourceError("The source archive does not match its digest")

    files: set[str] = set()
    links: set[str] = set()
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tar:
            for member in tar:
                name = _check_name(member.name, "member")
                if name in files or name in links:
                    raise InvalidSourceError(f"The source archive repeats {name[:120]!r}")
                if member.isreg():
                    if member.size > MAX_FILE_BYTES:
                        raise InvalidSourceError(f"{name[:120]!r} exceeds the source file limit")
                    total += member.size
                    files.add(name)
                elif member.issym():
                    target = member.linkname
                    if (
                        not target
                        or "\0" in target
                        or target.startswith("/")
                        or posixpath.normpath(
                            posixpath.join(posixpath.dirname(name), target)
                        ).split("/")[0]
                        == ".."
                    ):
                        raise InvalidSourceError(
                            f"The symlink {name[:120]!r} points outside the source archive"
                        )
                    links.add(name)
                else:
                    raise InvalidSourceError(
                        f"{name[:120]!r} is neither a regular file nor a symlink"
                    )
                if len(files) + len(links) > MAX_FILES:
                    raise InvalidSourceError(f"The source archive has over {MAX_FILES} members")
                if total > MAX_TOTAL_BYTES:
                    raise InvalidSourceError(f"The source archive exceeds {MAX_TOTAL_BYTES} bytes")
    except tarfile.TarError:
        raise InvalidSourceError("The source archive is not a valid tar archive") from None

    members = files | links
    for name in members:
        parent = posixpath.dirname(name)
        while parent:
            if parent in members:
                raise InvalidSourceError(
                    f"{name[:120]!r} lies under the file or symlink {parent[:120]!r}"
                )
            parent = posixpath.dirname(parent)

    paths = list(python_paths)
    if len(paths) > MAX_PYTHON_PATHS or len(set(paths)) != len(paths):
        raise InvalidSourceError("The source archive's Python paths are repeated or too many")
    directories = _directories(members)
    for path in paths:
        if path != ".":
            _check_name(path, "Python path")
        if path not in directories:
            raise InvalidSourceError(f"The Python path {path[:120]!r} is not in the archive")
    return VerifiedSource(digest, tuple(paths), len(members), total, tar_bytes)


def manifest(digest: str, python_paths: Iterable[str]) -> bytes:
    """The `source.json` the Controller stages beside a verified archive."""
    record = {"nest_source": 1, "digest": digest, "python_paths": list(python_paths)}
    return json.dumps(record, separators=(",", ":")).encode()


def _read_manifest(job_dir: Path) -> tuple[str, list[str]] | None:
    try:
        record = json.loads((job_dir / MANIFEST_FILE).read_bytes()[:65536])
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise InvalidSourceError("The staged source manifest is unreadable") from exc
    if (
        not isinstance(record, dict)
        or record.get("nest_source") != 1
        or not isinstance(record.get("digest"), str)
        or not isinstance(record.get("python_paths"), list)
        or not all(isinstance(p, str) for p in record["python_paths"])
    ):
        raise InvalidSourceError("The staged source manifest has an unexpected shape")
    return record["digest"], record["python_paths"]


def extract(job_dir: Path) -> Path | None:
    """
    Verifies the archive staged in `job_dir` against its manifest and extracts
    it into `job_dir/source`, replacing any earlier extraction. Run once per job,
    before any rank starts.

    Returns:
        `Path | None`: The extraction, or `None` when no source was staged.

    Raises:
        [`source.InvalidSourceError`]: If the staged archive fails verification.
    """
    described = _read_manifest(job_dir)
    if described is None:
        return None
    digest, python_paths = described
    verified = verify((job_dir / ARCHIVE_FILE).read_bytes(), digest, python_paths)
    target = job_dir / SOURCE_DIR
    partial = job_dir / f".{SOURCE_DIR}.{os.getpid()}.tmp"
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir()
    try:
        with tarfile.open(fileobj=io.BytesIO(verified.tar), mode="r:") as tar:
            tar.extractall(partial, filter="data")
        if target.exists():
            shutil.rmtree(target)
        os.replace(partial, target)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    return target


def python_paths(job_dir: Path) -> list[Path] | None:
    """
    The extracted source's `sys.path` entries for a job, or `None` when the job
    carries no source.

    Raises:
        [`source.InvalidSourceError`]: If source was staged but never extracted.
    """
    described = _read_manifest(job_dir)
    if described is None:
        return None
    target = job_dir / SOURCE_DIR
    if not target.is_dir():
        raise InvalidSourceError(
            f"The job's source archive was not extracted into {target}; the worker script "
            "must run `python -m nest.worker --extract-source` first"
        )
    return [target if p == "." else target / p for p in described[1]]
