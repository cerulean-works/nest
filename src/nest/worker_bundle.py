"""
The worker bundle: the Nest code and Slurm scripts a Controller delivers to its
Platforms (see `docs/source/deploy.md`, "Worker bundle").

A bundle is a directory:

- `scripts/`: the batch scripts the Controller submits (`worker.sbatch`,
  `environment-smoke.sbatch`).
- `site/`: `nest` and its locked runtime dependencies, installed for the compute
  nodes' platform. Jobs put it on `PYTHONPATH` and run the runtime image's Python,
  so the cluster needs no access to GitHub or PyPI for Nest's own code.
- `platform`: one line, `<machine> <python cache tag>`, for example
  `x86_64 cpython-314`; the worker refuses to run on another machine.
- `bundle.json`: the bundle format, Nest version and the same platform, for people
  and diagnostics.
- `site/**/__pycache__/*.pyc`: bytecode of `site/`, when sealed with `--compile`.
  Jobs set `PYTHONDONTWRITEBYTECODE=1`, so without it every container start would
  recompile `nest` and its dependencies (slow on a throttled CPU). The files are
  `unchecked-hash` pycs, which carry no timestamp and are never revalidated, and are
  listed in `SHA256SUMS` like any other file.
- `SHA256SUMS`: `sha256sum` lines for every other file, sorted by path.

The bundle ID is the sha256 of `SHA256SUMS`, so it covers every file. On the
cluster, a bundle lives at `<workdir>/releases/<bundle ID>/`; jobs run scripts and
code from there, so jobs already queued keep their bundle when a new Controller
rolls out.

Run `python -m nest.worker_bundle seal DIR --machine x86_64 --python cpython-314`
to seal a directory that holds `scripts/` and `site/` (add `--compile` to precompile
`site/` with the running interpreter, which must be the runtime image's Python),
`python -m nest.worker_bundle verify DIR` to print a sealed bundle's ID, and
`python -m nest.worker_bundle status [--stage]` where the Controller runs to report
(or stage) its Platform's copy.
"""

from __future__ import annotations

import argparse
import compileall
import gzip
import hashlib
import io
import json
import os
import py_compile
import re
import shutil
import stat
import sys
import tarfile
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

BUNDLE_FORMAT = 1
SUMS = "SHA256SUMS"
MANIFEST = "bundle.json"
PLATFORM = "platform"
SCRIPTS = ("worker.sbatch", "environment-smoke.sbatch")
RELEASES = "releases"
"""The directory under the Platform's work directory that holds staged bundles."""

KEEP_PREVIOUS = 3
"""Staged bundles kept besides the current one, most recently used first, for rollback."""

CONTROLLER_USER = "nest"
"""The user the Controller image's entrypoint runs the Controller as."""

_ID = re.compile(r"[0-9a-f]{64}")
# Paths every shell, `sha256sum` and tar handle without quoting or escaping.
_PATH = re.compile(r"[A-Za-z0-9_+-][A-Za-z0-9._+-]*(/[A-Za-z0-9_+-][A-Za-z0-9._+-]*)*")
_MACHINE = re.compile(r"[a-z0-9_]{1,32}")
_PYTHON = re.compile(r"[a-z]+-[0-9]{2,4}")


class BundleError(ValueError):
    """A worker bundle is missing, malformed or does not match its checksums."""


def is_bundle_id(value: str) -> bool:
    """Whether `value` is a bundle ID: 64 lowercase hexadecimal characters."""
    return bool(_ID.fullmatch(value))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _walk(root: Path) -> list[str]:
    """
    Lists a bundle's regular files, relative and sorted.

    Raises:
        `BundleError`: If it holds anything but regular files and directories, or a
            path that needs quoting.
    """
    files = []
    for directory, dirnames, filenames in os.walk(root):
        for name in sorted(dirnames + filenames):
            path = Path(directory, name)
            relative = path.relative_to(root).as_posix()
            mode = path.lstat().st_mode
            if not _PATH.fullmatch(relative):
                raise BundleError(f"Worker bundle path {relative!r} needs quoting")
            if stat.S_ISREG(mode):
                files.append(relative)
            elif not stat.S_ISDIR(mode):
                raise BundleError(f"Worker bundle entry {relative!r} is not a regular file")
    return sorted(files)


@dataclass(frozen=True)
class WorkerBundle:
    """
    A sealed worker bundle on the Controller's filesystem.

    Attributes:
        path (`Path`): The bundle directory.
        bundle_id (`str`): sha256 of `SHA256SUMS`.
        files (`tuple[str, ...]`): Every file listed in `SHA256SUMS`, sorted.
        version (`str`): The Nest version it carries.
        machine (`str`): The compute nodes' machine (`uname -m`) it was built for.
        python (`str`): The Python cache tag its compiled dependencies need.
    """

    path: Path
    bundle_id: str
    files: tuple[str, ...]
    version: str
    machine: str
    python: str
    digests: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    """Each file's sha256, as `SHA256SUMS` lists it and `load` verified it."""

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> WorkerBundle:
        """
        Reads a sealed bundle and verifies every file against `SHA256SUMS`.

        Raises:
            `BundleError`: If the directory is missing, incomplete, holds files that
                `SHA256SUMS` does not list, or any checksum does not match.
        """
        root = Path(path)
        if not root.is_dir():
            raise BundleError(f"Worker bundle {str(root)!r} is not a directory")
        try:
            sums = (root / SUMS).read_bytes()
            manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
            platform = (root / PLATFORM).read_text(encoding="ascii").split()
        except (OSError, ValueError) as exc:
            raise BundleError(f"Worker bundle {str(root)!r} is incomplete: {exc}") from None
        listed = {}
        for line in sums.decode("ascii", errors="replace").splitlines():
            digest, sep, name = line.partition("  ")
            if not sep or not _ID.fullmatch(digest) or not _PATH.fullmatch(name):
                raise BundleError(f"Worker bundle {str(root)!r} has a malformed {SUMS}")
            listed[name] = digest
        present = set(_walk(root)) - {SUMS}
        if present != set(listed):
            extra = sorted(present - set(listed))[:3]
            missing = sorted(set(listed) - present)[:3]
            raise BundleError(
                f"Worker bundle {str(root)!r} does not match {SUMS}: "
                f"unlisted {extra}, missing {missing}"
            )
        for name, digest in listed.items():
            if _sha256(root / name) != digest:
                raise BundleError(f"Worker bundle file {name!r} does not match its checksum")
        if manifest.get("format") != BUNDLE_FORMAT:
            raise BundleError(f"Worker bundle format {manifest.get('format')!r} is unsupported")
        if len(platform) != 2 or [manifest.get("machine"), manifest.get("python")] != platform:
            raise BundleError(f"Worker bundle {str(root)!r} has inconsistent platform files")
        for script in SCRIPTS:
            if f"scripts/{script}" not in listed:
                raise BundleError(f"Worker bundle {str(root)!r} has no scripts/{script}")
        if "site/nest/worker.py" not in listed:
            raise BundleError(f"Worker bundle {str(root)!r} has no site/nest/worker.py")
        return cls(
            path=root,
            bundle_id=hashlib.sha256(sums).hexdigest(),
            files=tuple(sorted(listed)),
            version=str(manifest.get("version", "")),
            machine=platform[0],
            python=platform[1],
            digests=listed,
        )

    def script(self, name: str) -> str:
        """A script's path relative to the Platform's work directory."""
        if name not in SCRIPTS:
            raise ValueError(f"Unknown worker bundle script {name!r}")
        return f"{RELEASES}/{self.bundle_id}/scripts/{name}"

    def read_script(self, name: str) -> str:
        """A script's text, read from the Controller's copy."""
        if name not in SCRIPTS:
            raise ValueError(f"Unknown worker bundle script {name!r}")
        return (self.path / "scripts" / name).read_text(encoding="utf-8")

    def file_sha256(self, name: str) -> str:
        """The sha256 of one of the bundle's files, as sealed in `SHA256SUMS` (which
        the bundle ID covers), never re-read from the Controller's copy."""
        if name not in self.digests:
            raise ValueError(f"{name!r} is not in the worker bundle")
        return self.digests[name]

    def archive(self) -> bytes:
        """
        A reproducible gzip tar of the bundle, as staging uploads it.

        Entries are sorted, owned by 0:0 with mtime 0, and carry modes 0644 (0755 for
        directories and executable files). The cluster verifies the extracted files
        against `SHA256SUMS`, not the archive.
        """
        buffer = io.BytesIO()
        with (
            gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=6, mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as tar,
        ):
            directories = sorted({str(Path(name).parent) for name in self.files} - {"."})
            parents = set()
            for directory in directories:
                parts = Path(directory).parts
                parents.update("/".join(parts[: i + 1]) for i in range(len(parts)))
            for directory in sorted(parents):
                info = tarfile.TarInfo(directory)
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            for name in (*self.files, SUMS):
                path = self.path / name
                info = tarfile.TarInfo(name)
                info.size = path.stat().st_size
                info.mode = 0o755 if path.stat().st_mode & stat.S_IXUSR else 0o644
                with open(path, "rb") as handle:
                    tar.addfile(info, handle)
        return buffer.getvalue()

    def describe(self) -> str:
        """One line for logs and diagnostics."""
        return (
            f"worker bundle {self.bundle_id[:12]} (Nest {self.version or 'unknown'}, "
            f"{self.machine} {self.python}, {len(self.files)} files)"
        )


def compile_bytecode(directory: str | os.PathLike[str], *, python: str) -> None:
    """
    Precompiles a bundle's `site/` into `unchecked-hash` `.pyc` files.

    The files are only valid for the interpreter that wrote them, so this refuses to
    run on any other Python than the bundle's.

    Args:
        directory: The bundle directory.
        python (`str`): The runtime image's Python cache tag, for example
            `cpython-314`. Must equal the running interpreter's.

    Raises:
        `BundleError`: If the running interpreter is not `python`, the bundle holds
            anything but regular files and directories, or a file does not compile.
    """
    if sys.implementation.cache_tag != python:
        raise BundleError(
            f"Cannot precompile a {python} bundle with {sys.implementation.cache_tag}; "
            f"run it with the runtime image's Python"
        )
    # Refuses symlinks (the bundle directory itself included) and other unsafe
    # entries before anything is written.
    if Path(directory).is_symlink():
        raise BundleError(f"Worker bundle {str(directory)!r} is a symlink")
    _walk(Path(directory))
    site = Path(directory) / "site"
    if not site.is_dir():
        raise BundleError(f"Worker bundle {str(directory)!r} has no site/ directory")
    # Paths are made relative to `site/` so that the output does not depend on where
    # the bundle was built; the import system rewrites them to the real source path.
    done = compileall.compile_dir(
        site,
        quiet=2,
        force=True,
        stripdir=str(site),
        prependdir="/site",
        invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        workers=1,
    )
    if not done:
        raise BundleError(f"Could not precompile {str(site)!r}")


def seal(
    directory: str | os.PathLike[str], *, machine: str, python: str, precompile: bool = False
) -> WorkerBundle:
    """
    Writes `platform`, `bundle.json` and `SHA256SUMS` into a directory that holds
    `scripts/` and `site/`, then loads it.

    Args:
        directory: The bundle directory. Existing metadata files are replaced.
        machine (`str`): The compute nodes' `uname -m`, for example `x86_64`.
        python (`str`): The runtime image's Python cache tag, for example
            `cpython-314`.
        precompile (`bool`): Precompile `site/` first (see `compile_bytecode`).

    Raises:
        `BundleError`: If an argument or a path is invalid, or a script is missing.
    """
    root = Path(directory)
    if not _MACHINE.fullmatch(machine) or not _PYTHON.fullmatch(python):
        raise BundleError(f"Invalid worker bundle platform {machine!r} {python!r}")
    if precompile:
        compile_bytecode(root, python=python)
    for name in (SUMS, MANIFEST, PLATFORM):
        (root / name).unlink(missing_ok=True)
    try:
        nest_version = version("cerulean-nest")
    except PackageNotFoundError:
        nest_version = ""
    # The wheel of the `cerulean-nest` distribution installs `cerulean_nest-<version>.dist-info`.
    for dist_info in sorted((root / "site").glob("cerulean_nest-*.dist-info")):
        nest_version = dist_info.name.removeprefix("cerulean_nest-").removesuffix(".dist-info")
    (root / PLATFORM).write_text(f"{machine} {python}\n", encoding="ascii")
    manifest = {
        "format": BUNDLE_FORMAT,
        "version": nest_version,
        "machine": machine,
        "python": python,
    }
    (root / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    lines = [f"{_sha256(root / name)}  {name}\n" for name in _walk(root)]
    (root / SUMS).write_text("".join(lines), encoding="ascii")
    return WorkerBundle.load(root)


def status(*, stage: bool = False) -> int:
    """
    Reports the default Platform's copy of the Controller's worker bundle.

    Reads the Controller's settings from its configuration file and environment, so
    run it where the Controller runs, for example `docker compose exec controller python -m
    nest.worker_bundle status`. Started as root there, the command runs itself as
    the Controller's user, so it reaches the Platform with the same SSH settings.
    With `stage`, stages the bundle first, as the Controller does at startup.

    Returns:
        `int`: `0` when the bundle is staged and verifies (or no bundle is set), `1`
            otherwise.
    """
    from . import config_file
    from .config import ConfigError, load_controller_config
    from .controller import build_backend
    from .errors import InfrastructureError

    try:
        settings = config_file.resolve()
        try:
            config = load_controller_config(settings.environ)
        except ConfigError as exc:
            raise ConfigError(settings.annotate(exc.problems)) from None
        backend = build_backend(config)
    except (ConfigError, BundleError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if backend is None:
        print("error: no HPC Platform is configured (NEST_SLURM_*)", file=sys.stderr)
        return 1
    bundle = backend.config.worker_bundle
    try:
        if stage:
            backend.ensure_worker_bundle()
        state = backend.bundle_status()
    except InfrastructureError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        # Inline Mode B credentials were written to a private directory for this run.
        if config.ssh.private_key is not None or config.ssh.known_hosts_data is not None:
            for path in (backend.config.identity_file, backend.config.known_hosts_file):
                if path and Path(path).parent.name.startswith("nest-ssh-"):
                    shutil.rmtree(Path(path).parent, ignore_errors=True)
    print(f"platform: {backend.config.platform_id or 'default'}")
    print(f"bundle: {bundle.describe() if bundle else 'none'}")
    print(f"directory: {state.directory}")
    print(f"state: {state.state}")
    print(state.detail)
    return 0 if state.state in ("staged", "legacy") else 1


def _run_as_controller_user(argv: list[str]) -> None:
    """
    Re-runs `status` as the Controller's user when it starts as root in the Controller image.

    `docker compose exec` skips the image's entrypoint and runs as root, whose home
    has none of the SSH settings (the `NEST_SSH_CONFIG` or mounted host alias, keys
    and known hosts) that the entrypoint gives the Controller's user, so a Platform
    reached through such an alias would not resolve. Does nothing when not root,
    or when there is no `nest` user or `gosu`, as outside the image.
    """
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0:
        return
    import pwd

    try:
        user = pwd.getpwnam(CONTROLLER_USER)
    except KeyError:
        return
    gosu = shutil.which("gosu")
    if gosu is None or user.pw_uid == 0:
        return
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(gosu, [gosu, CONTROLLER_USER, sys.executable, "-m", "nest.worker_bundle", *argv])


def main(argv: list[str] | None = None) -> int:
    """`python -m nest.worker_bundle seal|verify DIR` or `status [--stage]`."""
    if argv is None:
        argv = sys.argv[1:]
    parser = argparse.ArgumentParser(prog="python -m nest.worker_bundle")
    commands = parser.add_subparsers(dest="command", required=True)
    reporting = commands.add_parser(
        "status", help="report the Platform's copy of the Controller's bundle"
    )
    reporting.add_argument("--stage", action="store_true", help="stage it first")
    sealing = commands.add_parser("seal", help="write the checksums of a bundle directory")
    sealing.add_argument("directory")
    sealing.add_argument("--machine", required=True, help="compute nodes' uname -m")
    sealing.add_argument("--python", required=True, help="Python cache tag, e.g. cpython-314")
    sealing.add_argument(
        "--compile", action="store_true", help="precompile site/ with this interpreter"
    )
    verifying = commands.add_parser("verify", help="verify a bundle and print its ID")
    verifying.add_argument("directory")
    args = parser.parse_args(argv)
    if args.command == "status":
        _run_as_controller_user(argv)
        return status(stage=args.stage)
    try:
        if args.command == "seal":
            bundle = seal(
                args.directory,
                machine=args.machine,
                python=args.python,
                precompile=args.compile,
            )
        else:
            bundle = WorkerBundle.load(args.directory)
    except BundleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(bundle.bundle_id)
    print(bundle.describe(), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
