"""
The worker bundle: the Nest code a Slurm job runs, delivered by the Controller.

The Controller builds the bundle from its own files. It contains the batch
scripts, the `nest` package sources, `pyproject.toml` and `uv.lock`, plus a
`MANIFEST.sha256` that lists every other file with its SHA-256 in `sha256sum`
format. The bundle ID is the SHA-256 of the manifest, so it covers every file.

The backend stages a bundle once at `<workdir>/releases/<bundle ID>/` and every
job it submits runs the scripts and code from there. A job that is already queued
keeps its bundle when a newer Controller stages another one. See
[`backends.slurm.SlurmBackend.ensure_worker_bundle`].

User environments do not depend on the bundle: the worker gives the user's
interpreter only cloudpickle and two standalone modules, so a new bundle rebuilds no
environment (see `scripts/environment-smoke.sbatch`).
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import tarfile
from dataclasses import dataclass
from pathlib import Path

MANIFEST = "MANIFEST.sha256"
"""The bundle's file list: `<sha256>  <path>` lines, sorted by path."""

SCRIPTS = (
    "scripts/worker.sbatch",
    "scripts/environment-smoke.sbatch",
    "scripts/apptainer-smoke.sbatch",
)
"""The batch scripts, relative to the bundle root: the worker and the environment
build, which the Controller submits, and the image check an operator runs on the
cluster before rolling out a new runtime image."""

PROJECT_FILES = ("pyproject.toml", "uv.lock")
"""The files `uv sync` reads to install the worker's third-party dependencies."""

PACKAGE = "src/nest"
"""The package directory: its `.py` and `.pyi` files are in the bundle."""

_SUFFIXES = frozenset({".py", ".pyi"})

BUNDLE_ID = re.compile(r"[0-9a-f]{64}")
"""A bundle ID: 64 lowercase hexadecimal characters."""

SOURCE_VARIABLE = "NEST_WORKER_BUNDLE_SOURCE"
"""Environment variable naming the directory the Controller builds its bundle from."""

IMAGE_SOURCE = "/opt/nest/worker-bundle"
"""Where the Controller image keeps the bundle's files (see the `Dockerfile`)."""


class WorkerBundleSourceError(RuntimeError):
    """The Controller cannot find or read the files of its worker bundle."""


@dataclass(frozen=True, slots=True)
class WorkerBundle:
    """
    A worker bundle, built in memory.

    Attributes:
        bundle_id (`str`): SHA-256 of `manifest`.
        manifest (`bytes`): The `MANIFEST.sha256` file.
        files (`tuple[tuple[str, bytes], ...]`): Every file but the manifest, by
            relative path, sorted.
        source (`str`): The directory it was built from, for diagnostics.
    """

    bundle_id: str
    manifest: bytes
    files: tuple[tuple[str, bytes], ...]
    source: str

    def file(self, path: str) -> bytes:
        """
        Returns one file of the bundle.

        Raises:
            `KeyError`: If the bundle has no such file.
        """
        for name, content in self.files:
            if name == path:
                return content
        raise KeyError(path)

    @property
    def size(self) -> int:
        """Total size of the bundle's files, in bytes."""
        return len(self.manifest) + sum(len(content) for _, content in self.files)

    def archive(self) -> bytes:
        """
        Packs the bundle as an uncompressed tar archive, the same bytes for the same
        bundle: entries are sorted, owned by root, dated 1970 and have fixed modes.
        Scripts are executable; nothing is writable by the group or others.
        """
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            directories: set[str] = set()
            for name, content in ((MANIFEST, self.manifest), *self.files):
                parts = name.split("/")[:-1]
                for depth in range(1, len(parts) + 1):
                    directory = "/".join(parts[:depth])
                    if directory not in directories:
                        directories.add(directory)
                        tar.addfile(_entry(directory, tarfile.DIRTYPE, 0o755, 0))
                mode = 0o755 if name.endswith(".sbatch") else 0o644
                tar.addfile(_entry(name, tarfile.REGTYPE, mode, len(content)), io.BytesIO(content))
        return buffer.getvalue()


def _entry(name: str, kind: bytes, mode: int, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode
    info.size = size
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


def build(source: str | os.PathLike[str]) -> WorkerBundle:
    """
    Builds the worker bundle from a Nest source tree or the Controller image's copy.

    Args:
        source (`str` or `os.PathLike`): Directory containing `scripts/`, `src/nest/`,
            `pyproject.toml` and `uv.lock`.

    Returns:
        [`worker_bundle.WorkerBundle`]: The bundle.

    Raises:
        [`worker_bundle.WorkerBundleSourceError`]: If a file is missing or unreadable.
    """
    root = Path(source)
    try:
        names = [*SCRIPTS, *PROJECT_FILES]
        package = root / PACKAGE
        if not package.is_dir():
            raise FileNotFoundError(f"{package} is not a directory")
        for path in package.rglob("*"):
            if path.suffix in _SUFFIXES and "__pycache__" not in path.parts and path.is_file():
                names.append(path.relative_to(root).as_posix())
        files = tuple(sorted((name, (root / name).read_bytes()) for name in set(names)))
    except OSError as exc:
        raise WorkerBundleSourceError(
            f"Cannot build the worker bundle from {root}: {exc}. Set {SOURCE_VARIABLE} to a "
            "directory with scripts/, src/nest/, pyproject.toml and uv.lock (the Controller "
            f"image has one at {IMAGE_SOURCE})"
        ) from exc
    for name, _ in files:
        # sha256sum's manifest format cannot carry these, and no Nest file has them.
        if any(c.isspace() or c == "\\" for c in name):
            raise WorkerBundleSourceError(f"Cannot bundle {name!r}: unsupported file name")
    manifest = "".join(
        f"{hashlib.sha256(content).hexdigest()}  {name}\n" for name, content in files
    )
    data = manifest.encode()
    return WorkerBundle(hashlib.sha256(data).hexdigest(), data, files, str(root))


def default_source() -> Path:
    """
    The directory the Controller builds its bundle from: `NEST_WORKER_BUNDLE_SOURCE`
    when set, the image's copy when present, else the source checkout this package
    was imported from (development and tests).

    Raises:
        [`worker_bundle.WorkerBundleSourceError`]: If none of them has the files.
    """
    configured = os.environ.get(SOURCE_VARIABLE, "").strip()
    if configured:
        return Path(configured)
    if Path(IMAGE_SOURCE, SCRIPTS[0]).is_file():
        return Path(IMAGE_SOURCE)
    checkout = Path(__file__).resolve().parents[2]
    if (checkout / SCRIPTS[0]).is_file() and (checkout / PACKAGE / "worker.py").is_file():
        return checkout
    raise WorkerBundleSourceError(
        f"No worker bundle source: set {SOURCE_VARIABLE} to a directory with scripts/, "
        f"src/nest/, pyproject.toml and uv.lock, or run the Controller image (which has "
        f"them at {IMAGE_SOURCE})"
    )


def main(argv: list[str] | None = None) -> int:
    """
    `python -m nest.worker_bundle`: report or stage the Controller's worker bundle.

    Run it where the Controller runs, with the same environment (for example
    `docker compose exec controller python -m nest.worker_bundle status`).

    - `status`: prints the bundle ID, its source and whether `releases/<ID>/` on the
      default Platform is present and intact. Exits 0 only if it is.
    - `stage`: stages it now, as the Controller does at startup, and removes old
      bundles no queued or running job uses.

    Returns:
        `int`: The exit status.
    """
    import argparse

    from .config import ConfigError, load_controller_config
    from .controller import build_backend
    from .errors import InfrastructureError

    parser = argparse.ArgumentParser(
        prog="python -m nest.worker_bundle",
        description="Report or stage the Controller's worker bundle on its Platform.",
    )
    parser.add_argument("action", choices=("status", "stage"))
    action = parser.parse_args(argv).action
    try:
        backend = build_backend(load_controller_config())
    except ConfigError as exc:
        print(f"error: {exc}")
        return 2
    if backend is None or not backend.config.worker_workdir:
        print("error: no Slurm Platform with a work directory (NEST_SLURM_WORKDIR) is configured")
        return 2
    try:
        bundle = backend.worker_bundle
        print(f"bundle: {bundle.bundle_id}")
        print(f"source: {bundle.source} ({len(bundle.files) + 1} files, {bundle.size} bytes)")
        where = f"{backend.config.worker_workdir.rstrip('/')}/releases/{bundle.bundle_id}"
        print(f"target: {backend.config.ssh_host}:{where}")
        if action == "stage":
            print(f"state: {backend.ensure_worker_bundle(force=True)}")
            for line in backend.collect_worker_bundles():
                print(f"collected: {line}")
            return 0
        state = backend.check_worker_bundle()
        print(f"state: {state}")
        if state == "missing":
            print(
                "hint: the Controller stages it at startup and before the first call; "
                "`python -m nest.worker_bundle stage` stages it now"
            )
        return 0 if state == "present" else 1
    except (InfrastructureError, WorkerBundleSourceError) as exc:
        print(f"error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
