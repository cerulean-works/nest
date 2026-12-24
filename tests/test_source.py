"""Automatic local source discovery and safe source packaging (E02).

Unit tests cover discovery, packaging, verification and extraction. End-to-end tests
drive the SDK through a real Controller and `FakeHpc`, so `scripts/worker.sbatch`
extracts the archive and the worker imports the caller's local modules.
"""

import gzip
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
import uuid
from pathlib import Path
from typing import cast

import cloudpickle
import grpc
import pytest
import test_detached as detached
import test_multinode as multinode
import test_registry_admission as registry
from fake_hpc import FakeHpc, nest_git_lock
from test_controller import controller_at_free_port

import nest
from nest import client, outcome, source
from nest.errors import (
    ERROR_KIND_METADATA,
    RemoteExecutionError,
    UnsupportedFeatureError,
    WorkerProtocolError,
)
from nest.proto import execution_pb2
from nest.remote import Resources
from nest.source import (
    InvalidSourceError,
    SourcePackagingError,
    SourceRoot,
    discover,
    extract,
    package,
    verify,
)

_SEND = multinode._SEND
# The scripted Controller of the capability tests.
scripted_controller = multinode.stub_controller


# Helpers


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _project(root: Path, files: dict[str, str] | None = None) -> Path:
    """A source project: `pyproject.toml` plus `files`, by relative path."""
    _write(root / "pyproject.toml", '[project]\nname = "demo"\nversion = "0"\n')
    for name, text in (files or {}).items():
        _write(root / name, text)
    return root


@pytest.fixture
def load(monkeypatch):
    """Imports a module from a file under a unique name, as a script's imports do."""

    def run(path: Path, name: str | None = None, *, root: Path | None = None):
        name = name or f"{path.stem}_{uuid.uuid4().hex[:8]}"
        target = path
        if path.stem not in (name.rsplit(".", 1)[-1], "__init__"):
            target = path.with_name(f"{name}.py")
            shutil.copyfile(path, target)
        monkeypatch.syspath_prepend(str(root or target.parent))
        spec = importlib.util.spec_from_file_location(name, target)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        return module

    return run


def _members(archive: bytes) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(archive))) as tar:
        return {m.name: m for m in tar.getmembers()}


def _crafted(*members: tuple[str, str, bytes | str]) -> tuple[bytes, str]:
    """A gzip tar of `(name, kind, data_or_target)` members and its digest."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, kind, value in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                assert isinstance(value, bytes)
                info.size = len(value)
                tar.addfile(info, io.BytesIO(value))
            else:
                info.type = {
                    "symlink": tarfile.SYMTYPE,
                    "hardlink": tarfile.LNKTYPE,
                    "dir": tarfile.DIRTYPE,
                    "fifo": tarfile.FIFOTYPE,
                }[kind]
                info.linkname = value if isinstance(value, str) else ""
                tar.addfile(info)
    data = buffer.getvalue()
    return gzip.compress(data, mtime=0), "sha256:" + hashlib.sha256(data).hexdigest()


def _function(filename: str) -> types.FunctionType:
    """A function whose code says it was defined in `filename`, which may not exist."""
    module = compile("def f():\n    return 1\n", filename, "exec")
    [code] = [c for c in module.co_consts if isinstance(c, types.CodeType)]
    return types.FunctionType(code, {})


def _call(error: BaseException) -> grpc.Call:
    return cast(grpc.Call, error)


# Discovery


def test_discovery_starts_at_the_defining_script(tmp_path, load):
    root = _project(tmp_path / "proj", {"models/model.py": "X = 1\n"})
    script = _write(root / "scripts" / "train.py", "def train():\n    return 1\n")
    module = load(script)
    found = discover(module.train)
    assert found is not None and found.root == root.resolve()
    assert "scripts" in found.python_paths and "." in found.python_paths


def test_discovery_uses_the_main_script_for_a_function_without_a_file(tmp_path, monkeypatch):
    root = _project(tmp_path / "proj")
    main = types.ModuleType("__main__")
    main.__file__ = str(_write(root / "main.py"))
    monkeypatch.setitem(sys.modules, "__main__", main)
    found = discover(_function("<string>"))
    assert found is not None and found.root == root.resolve()


def test_a_notebook_falls_back_to_the_working_directory(tmp_path, monkeypatch):
    root = _project(tmp_path / "proj")
    (root / "notebooks").mkdir()
    monkeypatch.setitem(sys.modules, "__main__", types.ModuleType("__main__"))
    monkeypatch.chdir(root / "notebooks")
    # Jupyter names cells after files that do not exist.
    found = discover(_function("/tmp/ipykernel_1/123.py"))
    assert found is not None and found.root == root.resolve()


def test_no_pyproject_sends_no_source(tmp_path, load):
    module = load(_write(tmp_path / "loose" / "job.py", "def f():\n    return 1\n"))
    assert discover(module.f) is None


def test_installed_code_never_locates_the_project(tmp_path, monkeypatch):
    root = _project(tmp_path / "proj")
    library = _write(
        tmp_path / "env" / "lib" / "site-packages" / "lib.py", "def f():\n    return 1\n"
    )
    monkeypatch.setitem(sys.modules, "__main__", types.ModuleType("__main__"))
    monkeypatch.chdir(root)
    found = discover(_function(str(library)))
    assert found is not None and found.root == root.resolve()


def test_a_virtual_environment_inside_the_project_is_not_a_project(tmp_path, monkeypatch):
    root = _project(tmp_path / "proj")
    _write(root / ".venv" / "pyvenv.cfg", "home = /usr/bin\n")
    vendored = _write(root / ".venv" / "lib" / "dep.py", "def f():\n    return 1\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setitem(sys.modules, "__main__", types.ModuleType("__main__"))
    monkeypatch.chdir(elsewhere)
    assert discover(_function(str(vendored))) is None


def test_nests_own_repository_is_never_packaged():
    def here():
        return 1

    assert discover(here) is None


def test_a_uv_workspace_member_packages_the_workspace(tmp_path, load):
    root = tmp_path / "mono"
    _write(
        root / "pyproject.toml",
        '[project]\nname = "mono"\nversion = "0"\n'
        '[tool.uv.workspace]\nmembers = ["packages/*"]\nexclude = ["packages/solo"]\n',
    )
    _project(root / "packages" / "app")
    _project(root / "packages" / "solo")
    app = load(_write(root / "packages" / "app" / "run.py", "def f():\n    return 1\n"))
    solo = load(_write(root / "packages" / "solo" / "run.py", "def f():\n    return 1\n"))
    found = discover(app.f)
    assert found is not None and found.root == root.resolve()
    assert "packages/app" in found.python_paths
    lone = discover(solo.f)
    assert lone is not None and lone.root == (root / "packages" / "solo").resolve()


def test_src_layout_and_imported_packages_are_on_the_path(tmp_path, load):
    root = _project(tmp_path / "proj")
    name = f"pkg_{uuid.uuid4().hex[:8]}"
    init = _write(root / "src" / name / "__init__.py")
    _write(root / "src" / name / "core.py", "def f():\n    return 1\n")
    load(init, name, root=root / "src")
    core = load(root / "src" / name / "core.py", f"{name}.core", root=root / "src")
    found = discover(core.f)
    assert found is not None
    assert "src" in found.python_paths
    # A package loaded from another directory adds its import root.
    other = f"lib_{uuid.uuid4().hex[:8]}"
    load(
        _write(root / "vendor" / "code" / other / "__init__.py"),
        other,
        root=root / "vendor" / "code",
    )
    found = discover(core.f)
    assert found is not None and "vendor/code" in found.python_paths


def test_an_explicit_root_replaces_discovery(tmp_path, load):
    module = load(_write(tmp_path / "loose" / "job.py", "def f():\n    return 1\n"))
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    found = discover(module.f, chosen)
    assert found is not None and found.root == chosen.resolve()
    with pytest.raises(SourcePackagingError, match="not a directory"):
        discover(module.f, tmp_path / "missing")


# Packaging


def test_packaging_excludes_vcs_environments_caches_secrets_and_data(tmp_path):
    root = _project(tmp_path / "proj", {"train.py": "print(1)\n", "conf/model.yaml": "a: 1\n"})
    excluded = [
        # A nested repository's metadata (a `.git` at the root means a Git work
        # tree, which never falls back to this walk).
        "vendor/lib/.git/config",
        ".hg/store",
        ".venv/lib/x.py",
        "myenv/pyvenv.cfg",
        "myenv/lib/y.py",
        "__pycache__/train.cpython-314.pyc",
        "pkg/__pycache__/m.pyc",
        ".env",
        ".env.local",
        "keys/id_ed25519",
        "keys/server.pem",
        "deploy.key",
        ".netrc",
        "weights/model.pt",
        "data/train.parquet",
        "node_modules/x/index.js",
        "demo.egg-info/PKG-INFO",
        ".pytest_cache/v",
        ".ssh/config",
    ]
    for name in excluded:
        _write(root / name, "secret")
    packaged = package(SourceRoot(root, (".",)))
    assert sorted(_members(packaged.archive)) == ["conf/model.yaml", "pyproject.toml", "train.py"]
    assert packaged.files == 3


def test_project_exclusions_from_pyproject(tmp_path):
    root = _project(tmp_path / "proj", {"keep.py": "", "notes/a.md": "", "out/run1/log.txt": ""})
    with (root / "pyproject.toml").open("a") as f:
        f.write('[tool.nest.source]\nexclude = ["notes", "out/*", "*.md"]\n')
    assert sorted(_members(package(SourceRoot(root, (".",))).archive)) == [
        "keep.py",
        "pyproject.toml",
    ]


def test_invalid_project_exclusions_are_refused(tmp_path):
    root = _project(tmp_path / "proj")
    with (root / "pyproject.toml").open("a") as f:
        f.write('[tool.nest.source]\nexclude = "notes"\n')
    with pytest.raises(SourcePackagingError, match="must be a list"):
        package(SourceRoot(root, (".",)))


PRIVATE_FILES = [
    ".pgpass",
    ".htpasswd",
    ".streamlit/secrets.toml",
    "secrets.yaml",
    "deploy/Secrets.YAML",
    "config/db_password.txt",
    "aws_credentials.ini",
    "service-account.json",
    "client_secret_123.json",
    "token.json",
    "prod.tfvars",
    "terraform.tfstate",
    "kubeconfig",
    "vpn.ovpn",
    ".ENV",
    ".envrc",
    ".vault-token",
    "ops/vault-token",
    "auth/api_key.txt",
    "apikey.txt",
    "conf/API-Key.json",
    "model.pkl",
    "data/train.csv",
    "datasets/raw/a.jsonl",
    "outputs/run1/metrics.txt",
    "checkpoints/epoch1.txt",
    "wandb/run/files.txt",
    "mlruns/0/meta.yaml",
    "logs/train.txt",
    "results.tsv",
    "figure.PNG",
    "audio.wav",
    "bundle.tar.gz",
]
"""Credentials and data the review reproduced (or that are like them)."""

KEPT_FILES = [
    "helpers.py",
    "secret_sharing.py",
    "api_keys.py",
    "pkg/data/__init__.py",
    "pkg/data/loader.py",
    "conf/model.yaml",
    "README.md",
]
"""Source that looks like the above but must still be sent."""


@pytest.mark.parametrize("git", [False, True], ids=["plain", "git-untracked"])
def test_credentials_and_data_are_left_out_by_default(tmp_path, git):
    if git and shutil.which("git") is None:
        pytest.skip("needs git")
    root = _project(tmp_path / "proj")
    for name in PRIVATE_FILES + KEPT_FILES:
        _write(root / name, "x" * (1_600_000 if name == "data/train.csv" else 8))
    _write(root / "pkg/data/table.csv", "1,2\n")
    if git:
        # Untracked and not ignored: `git ls-files --others` lists them all.
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    names = sorted(_members(package(SourceRoot(root, (".",))).archive))
    assert names == sorted(["pyproject.toml", *KEPT_FILES])


def test_include_brings_back_data_but_never_credentials(tmp_path):
    root = _project(
        tmp_path / "proj",
        {
            "assets/logo.png": "png",
            "data/labels.csv": "a,b\n",
            "data/big.csv": "1\n",
            "secrets.yaml": "k: v\n",
            ".env": "K=V\n",
        },
    )
    with (root / "pyproject.toml").open("a") as f:
        f.write(
            "[tool.nest.source]\n"
            'include = ["assets/*.png", "data/*.csv", "secrets.yaml", ".env"]\n'
            'exclude = ["data/big.csv"]\n'
        )
    assert sorted(_members(package(SourceRoot(root, (".",))).archive)) == [
        "assets/logo.png",
        "data/labels.csv",
        "pyproject.toml",
    ]


def test_invalid_project_includes_are_refused(tmp_path):
    root = _project(tmp_path / "proj")
    with (root / "pyproject.toml").open("a") as f:
        f.write('[tool.nest.source]\ninclude = ["ok", 1]\n')
    with pytest.raises(SourcePackagingError, match="include must be a list"):
        package(SourceRoot(root, (".",)))


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_a_git_work_tree_follows_gitignore(tmp_path):
    root = _project(
        tmp_path / "proj", {"tracked.py": "", "untracked.py": "", "scratch/big.csv": "1,2\n"}
    )
    _write(root / ".gitignore", "scratch/\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "tracked.py", ".gitignore"], cwd=root, check=True)
    names = sorted(_members(package(SourceRoot(root, (".",))).archive))
    assert names == [".gitignore", "pyproject.toml", "tracked.py", "untracked.py"]


def test_a_git_work_tree_without_git_is_refused_not_walked(tmp_path, monkeypatch):
    # Walking the tree would send what .gitignore hides, such as private notes.
    root = _project(tmp_path / "repo" / "proj", {"private.txt": "token\n"})
    _write(tmp_path / "repo" / ".gitignore", "private.txt\n")
    (tmp_path / "repo" / ".git").mkdir()
    monkeypatch.setattr(source.shutil, "which", lambda name: None)
    with pytest.raises(SourcePackagingError, match="git is not on PATH"):
        package(SourceRoot(root, (".",)))


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_a_failing_git_is_refused_not_walked(tmp_path):
    root = _project(tmp_path / "proj", {"private.txt": "token\n"})
    # A worktree pointer to a repository that no longer exists: git ls-files fails.
    _write(root / ".git", f"gitdir: {tmp_path / 'gone'}\n")
    with pytest.raises(SourcePackagingError, match="git ls-files failed"):
        package(SourceRoot(root, (".",)))


def test_outside_a_git_work_tree_every_file_is_considered(tmp_path):
    root = _project(tmp_path / "proj", {"notes.txt": "x\n"})
    assert "notes.txt" in _members(package(SourceRoot(root, (".",))).archive)


def test_a_symlink_that_leaves_the_root_is_refused(tmp_path):
    root = _project(tmp_path / "proj")
    outside = _write(tmp_path / "outside" / "shared.py", "X = 1\n")
    (root / "shared.py").symlink_to(outside)
    with pytest.raises(SourcePackagingError, match="shared.py is a symlink that leaves"):
        package(SourceRoot(root, (".",)))
    (root / "shared.py").unlink()
    (root / "up").symlink_to(tmp_path / "outside", target_is_directory=True)
    with pytest.raises(SourcePackagingError, match="up is a symlink that leaves"):
        package(SourceRoot(root, (".",)))


def test_a_symlink_inside_the_root_is_kept_as_a_relative_link(tmp_path):
    root = _project(tmp_path / "proj", {"lib/impl.py": "X = 1\n"})
    (root / "alias.py").symlink_to(root / "lib" / "impl.py")
    packaged = package(SourceRoot(root, (".",)))
    member = _members(packaged.archive)["alias.py"]
    assert member.issym() and member.linkname == "lib/impl.py"
    verify(packaged.archive, packaged.digest, packaged.python_paths)


def test_size_limits_name_the_offending_file(tmp_path, monkeypatch):
    root = _project(tmp_path / "proj", {"small.py": "x = 1\n"})
    _write(root / "huge.py", "x" * 2000)
    monkeypatch.setattr(source, "MAX_FILE_BYTES", 1000)
    with pytest.raises(SourcePackagingError, match=r"huge.py is 2000 bytes, over the 1000-byte"):
        package(SourceRoot(root, (".",)))


def test_total_and_count_limits(tmp_path, monkeypatch):
    root = _project(tmp_path / "proj")
    for i in range(5):
        _write(root / f"m{i}.py", "x" * 400)
    monkeypatch.setattr(source, "MAX_TOTAL_BYTES", 1000)
    with pytest.raises(SourcePackagingError, match="more than 1000 bytes.*largest files"):
        package(SourceRoot(root, (".",)))
    monkeypatch.setattr(source, "MAX_TOTAL_BYTES", 10**6)
    monkeypatch.setattr(source, "MAX_FILES", 3)
    with pytest.raises(SourcePackagingError, match="more than 3 files"):
        package(SourceRoot(root, (".",)))


def test_compressed_archive_limit(tmp_path, monkeypatch):
    root = _project(tmp_path / "proj")
    _write(root / "noise.py", os.urandom(4000).hex())
    monkeypatch.setattr(source, "MAX_ARCHIVE_BYTES", 1000)
    with pytest.raises(SourcePackagingError, match="compresses to .* over the 1000-byte limit"):
        package(SourceRoot(root, (".",)))


def test_the_archive_and_digest_are_deterministic(tmp_path):
    first = _project(tmp_path / "a", {"b/c.py": "C = 1\n", "a.py": "A = 1\n"})
    second = tmp_path / "b"
    second.mkdir()
    # Same content, created in another order, at other times, with other modes.
    _write(second / "a.py", "A = 1\n")
    _write(second / "b" / "c.py", "C = 1\n")
    shutil.copyfile(first / "pyproject.toml", second / "pyproject.toml")
    os.utime(second / "a.py", (1, 1))
    (second / "a.py").chmod(0o600)
    one = package(SourceRoot(first, (".",)))
    two = package(SourceRoot(second, (".",)))
    assert (one.archive, one.digest) == (two.archive, two.digest)
    assert one.digest.startswith("sha256:")
    assert {m.mtime for m in _members(one.archive).values()} == {0}
    _write(second / "a.py", "A = 2\n")
    assert package(SourceRoot(second, (".",))).digest != one.digest


def test_executable_bits_are_kept(tmp_path):
    root = _project(tmp_path / "proj", {"run.sh": "#!/bin/sh\n"})
    (root / "run.sh").chmod(0o755)
    members = _members(package(SourceRoot(root, (".",))).archive)
    assert members["run.sh"].mode == 0o755 and members["pyproject.toml"].mode == 0o644


def test_python_paths_outside_the_archive_are_dropped(tmp_path):
    root = _project(tmp_path / "proj", {"lib/m.py": ""})
    packaged = package(SourceRoot(root, (".", "lib", "ignored")))
    assert packaged.python_paths == (".", "lib")


# Verification


def test_a_packaged_archive_verifies(tmp_path):
    root = _project(tmp_path / "proj", {"pkg/m.py": ""})
    packaged = package(SourceRoot(root, (".",)))
    verified = verify(packaged.archive, packaged.digest, [".", "pkg"])
    assert (verified.files, verified.python_paths) == (2, (".", "pkg"))


@pytest.mark.parametrize(
    ("members", "message"),
    [
        ((("../escape.py", "file", b"x"),), "not a normalized path"),
        ((("/etc/passwd", "file", b"x"),), "not a relative path"),
        ((("a/./b.py", "file", b"x"),), "not a normalized path"),
        ((("a\\b.py", "file", b"x"),), "not a relative path"),
        ((("link", "symlink", "../../etc/passwd"),), "points outside"),
        ((("link", "symlink", "/etc/passwd"),), "points outside"),
        ((("link", "symlink", "."), ("link/x.py", "file", b"x")), "lies under"),
        ((("hard", "hardlink", "a.py"),), "neither a regular file nor a symlink"),
        ((("pipe", "fifo", b""),), "neither a regular file nor a symlink"),
        ((("d", "dir", b""),), "neither a regular file nor a symlink"),
        ((("a.py", "file", b"1"), ("a.py", "file", b"2")), "repeats"),
        ((("a.py", "file", b"1"), ("a.py/b.py", "file", b"2")), "lies under"),
    ],
)
def test_unsafe_archives_are_refused(members, message):
    archive, digest = _crafted(*members)
    with pytest.raises(InvalidSourceError, match=message):
        verify(archive, digest, ["."])


def test_a_tampered_archive_does_not_match_its_digest():
    archive, _ = _crafted(("a.py", "file", b"1"))
    _, other = _crafted(("a.py", "file", b"2"))
    with pytest.raises(InvalidSourceError, match="does not match its digest"):
        verify(archive, other, ["."])
    with pytest.raises(InvalidSourceError, match="digest is not"):
        verify(archive, "md5:abc", ["."])


def test_malformed_and_oversized_archives_are_refused(monkeypatch):
    archive, digest = _crafted(("a.py", "file", b"1"))
    with pytest.raises(InvalidSourceError, match="not gzip"):
        verify(b"not gzip", digest, ["."])
    with pytest.raises(InvalidSourceError, match="trailing data"):
        verify(archive + b"junk", digest, ["."])
    with pytest.raises(InvalidSourceError, match="truncated"):
        verify(archive[:-8], digest, ["."])
    bomb, bomb_digest = _crafted(("zeros.bin", "file", bytes(200_000)))
    monkeypatch.setattr(source, "MAX_TOTAL_BYTES", 1000)
    monkeypatch.setattr(source, "_TAR_OVERHEAD", 10_000)
    with pytest.raises(InvalidSourceError, match="too large once decompressed"):
        verify(bomb, bomb_digest, ["."])
    monkeypatch.setattr(source, "MAX_ARCHIVE_BYTES", 10)
    with pytest.raises(InvalidSourceError, match="exceeds 10 bytes"):
        verify(archive, digest, ["."])


def test_python_paths_must_be_archive_directories():
    archive, digest = _crafted(("pkg/m.py", "file", b""))
    verify(archive, digest, [".", "pkg"])
    for paths, message in (
        (["missing"], "not in the archive"),
        (["pkg/m.py"], "not in the archive"),
        (["../pkg"], "not a normalized path"),
        (["pkg", "pkg"], "repeated"),
    ):
        with pytest.raises(InvalidSourceError, match=message):
            verify(archive, digest, paths)


# Extraction on the worker


def _stage(job_dir: Path, packaged) -> None:
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / source.ARCHIVE_FILE).write_bytes(packaged.archive)
    (job_dir / source.MANIFEST_FILE).write_bytes(
        source.manifest(packaged.digest, packaged.python_paths)
    )


def test_extraction_verifies_and_replaces_an_earlier_one(tmp_path):
    root = _project(tmp_path / "proj", {"lib/m.py": "X = 1\n"})
    (root / "alias.py").symlink_to(root / "lib" / "m.py")
    packaged = package(SourceRoot(root, (".", "lib")))
    job = tmp_path / "job"
    _stage(job, packaged)
    _write(job / "source" / "stale.py")
    assert extract(job) == job / "source"
    assert (job / "source" / "lib" / "m.py").read_text() == "X = 1\n"
    assert (job / "source" / "alias.py").read_text() == "X = 1\n"
    assert not (job / "source" / "stale.py").exists()
    assert source.python_paths(job) == [job / "source", job / "source" / "lib"]


def test_a_job_without_source_extracts_nothing(tmp_path):
    assert extract(tmp_path) is None
    assert source.python_paths(tmp_path) is None


def test_a_corrupted_staged_archive_is_never_extracted(tmp_path):
    root = _project(tmp_path / "proj", {"m.py": ""})
    packaged = package(SourceRoot(root, (".",)))
    job = tmp_path / "job"
    _stage(job, packaged)
    (job / source.ARCHIVE_FILE).write_bytes(packaged.archive[:-20])
    with pytest.raises(InvalidSourceError):
        extract(job)
    assert not (job / "source").exists()
    with pytest.raises(InvalidSourceError, match="was not extracted"):
        source.python_paths(job)


# The SDK


def test_local_calls_never_package_or_connect(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("a local call must not package source or connect")

    monkeypatch.setattr(source, "discover", boom)
    monkeypatch.setattr(client, "_channel", boom)
    monkeypatch.setattr(grpc, "insecure_channel", boom)
    monkeypatch.setattr(grpc, "secure_channel", boom)

    @nest.remote(gpu=1)
    def double(x):
        return 2 * x

    assert double(21) == 42
    assert double.local(21) == 42


def test_the_request_carries_the_source_unless_disabled(tmp_path, load):
    root = _project(tmp_path / "proj", {"helpers.py": "def h():\n    return 1\n"})
    _write(root / "uv.lock", "version = 1\n")
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert request.HasField("source") and request.HasField("environment")
    assert "helpers.py" in _members(request.source.archive)
    verify(request.source.archive, request.source.digest, request.source.python_paths)
    with client.source_setting(False):
        assert not client.build_request(module.f, Resources(), None, (), {}).HasField("source")
    # The deprecated `project=` naming the source root sends the same request.
    both = client.build_request(module.f, Resources(), root, (), {})
    assert both.environment == request.environment and both.HasField("source")


# Dependency files from the source root (#354)

_LOCK = 'version = 1\nrequires-python = ">=3.14"\n'


def _exclude_lock(root: Path, *more: str) -> None:
    """Leaves the root's `uv.lock` (and `more`) out of the source, the way out of #483."""
    with (root / "pyproject.toml").open("a") as handle:
        handle.write(f"\n[tool.nest.source]\nexclude = {json.dumps(['uv.lock', *more])}\n")


@pytest.fixture
def hints(monkeypatch):
    """Forgets which roots were already hinted about, so each test sees its own hint."""
    monkeypatch.setattr(client, "_hinted_unlocked", set())


def test_the_source_root_lock_builds_the_environment(tmp_path, load):
    root = _project(tmp_path / "proj", {"uv.lock": _LOCK})
    module = load(_write(root / "pkg" / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert request.environment.pyproject_toml == (root / "pyproject.toml").read_bytes()
    assert request.environment.uv_lock == (root / "uv.lock").read_bytes()
    assert request.HasField("source")


_WORKSPACE_LOCK = """\
version = 1
requires-python = ">=3.14"

[manifest]
members = ["a", "ws"]

[[package]]
name = "a"
version = "0"
source = { editable = "packages/a" }

[[package]]
name = "ws"
version = "0"
source = { virtual = "." }
dependencies = [{ name = "a" }]
"""


@pytest.mark.parametrize(
    "lock, local",
    [
        (_WORKSPACE_LOCK, "packages/a"),
        (
            _WORKSPACE_LOCK.replace('editable = "packages/a"', 'directory = "../libs/a"'),
            "../libs/a",
        ),
    ],
)
def test_a_lock_with_local_packages_is_refused_before_anything_is_sent(
    tmp_path, load, hints, capsys, lock, local
):
    # #483: an environment the Controller could not build from the two files
    # alone is refused, rather than running the call without it.
    workspace = _project(tmp_path / "ws", {"uv.lock": lock})
    (workspace / "pyproject.toml").write_text(
        '[project]\nname = "ws"\nversion = "0"\n\n[tool.uv.workspace]\nmembers = ["packages/*"]\n'
    )
    member = _project(workspace / "packages" / "a")
    module = load(_write(member / "job.py", "def f():\n    return 1\n"))
    with pytest.raises(SourcePackagingError) as caught:
        client.build_request(module.f, Resources(), None, (), {})
    message = str(caught.value)
    assert f"The uv.lock of {workspace} installs local packages ({local})" in message
    assert "Nothing was sent" in message
    # The ways out, as a user can follow them.
    assert (
        f'add "uv.lock" to [tool.nest.source] exclude in {workspace / "pyproject.toml"}' in message
    )
    assert '[tool.nest.source]\n    exclude = ["uv.lock"]' in message
    assert "[tool.uv] package = false" in message and "package index or Git" in message
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "lock",
    [
        _WORKSPACE_LOCK,
        _WORKSPACE_LOCK.replace('editable = "packages/a"', 'directory = "../libs/a"'),
    ],
)
def test_excluding_the_lock_still_runs_with_the_source_alone(tmp_path, load, hints, capsys, lock):
    # The way out the refusal names: the call runs as before #483, with today's hint.
    workspace = _project(tmp_path / "ws", {"uv.lock": lock})
    (workspace / "pyproject.toml").write_text(
        '[project]\nname = "ws"\nversion = "0"\n\n[tool.uv.workspace]\nmembers = ["packages/*"]\n'
    )
    _exclude_lock(workspace)
    member = _project(workspace / "packages" / "a")
    module = load(_write(member / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert request.HasField("source") and not request.HasField("environment")
    members = _members(request.source.archive)
    assert "packages/a/job.py" in members and "uv.lock" not in members
    err = capsys.readouterr().err
    assert err == (
        f"nest: the uv.lock of {workspace} is not sent: it is excluded from the source or not "
        "a regular file; remote calls run without the project environment. Run `uv lock` "
        "there to use its dependencies.\n"
    )


_VIRTUAL_LOCK = """\
version = 1
requires-python = ">=3.14"

[manifest]
members = ["a", "b", "ws"]

[[package]]
name = "a"
version = "0"
source = { virtual = "packages/a" }

[[package]]
name = "b"
version = "0"
source = { virtual = "../b" }

[[package]]
name = "ws"
version = "0"
source = { virtual = "." }
"""


@pytest.mark.parametrize("members", ["present", "absent"])
def test_a_lock_whose_only_local_sources_are_virtual_builds(tmp_path, load, hints, capsys, members):
    # #483: a virtual member installs nothing, so the two files build alone.
    workspace = _project(tmp_path / "ws", {"uv.lock": _VIRTUAL_LOCK})
    if members == "present":
        _project(workspace / "packages" / "a")
    module = load(_write(workspace / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert request.environment.uv_lock == _VIRTUAL_LOCK.encode()
    assert request.environment.pyproject_toml == (workspace / "pyproject.toml").read_bytes()
    assert source.local_packages(_VIRTUAL_LOCK.encode()) == []
    assert capsys.readouterr().err == ""


def test_a_virtual_member_does_not_hide_another_local_package(tmp_path, load, hints):
    lock = (
        _VIRTUAL_LOCK
        + '\n[[package]]\nname = "c"\nversion = "0"\nsource = { editable = "packages/c" }\n'
    )
    workspace = _project(tmp_path / "ws", {"uv.lock": lock})
    module = load(_write(workspace / "job.py", "def f():\n    return 1\n"))
    with pytest.raises(SourcePackagingError, match=r"installs local packages \(packages/c\),"):
        client.build_request(module.f, Resources(), None, (), {})


def test_project_with_local_packages_sends_the_snapshot_and_says_why(
    tmp_path, load, capsys, monkeypatch
):
    workspace = _project(tmp_path / "ws", {"uv.lock": _WORKSPACE_LOCK})
    (workspace / "pyproject.toml").write_text(
        '[project]\nname = "ws"\nversion = "0"\n\n[tool.uv.workspace]\nmembers = ["packages/*"]\n'
    )
    member = _project(workspace / "packages" / "a")
    module = load(_write(member / "job.py", "def f():\n    return 1\n"))
    packaged = client._source_package

    def package_then_edit(found):
        result = packaged(found)
        # Edited on disk after packaging: the snapshot is what is sent.
        (workspace / "uv.lock").write_text(_WORKSPACE_LOCK + "# edited\n")
        (workspace / "pyproject.toml").write_text("# edited\n")
        return result

    monkeypatch.setattr(client, "_source_package", package_then_edit)
    request = client.build_request(module.f, Resources(), workspace, (), {})
    with tarfile.open(fileobj=io.BytesIO(request.source.archive), mode="r:gz") as tar:
        for name, sent in (
            ("uv.lock", request.environment.uv_lock),
            ("pyproject.toml", request.environment.pyproject_toml),
        ):
            handle = tar.extractfile(name)
            assert handle is not None and handle.read() == sent
    err = capsys.readouterr().err
    assert "installs local packages (packages/a)" in err and "leaves one out" not in err
    assert 'unless "uv.lock" is in [tool.nest.source] exclude' in err


@pytest.mark.parametrize("lock", ["package = 1\n", "[[package]]\nsource = 1\n", "\\xff"])
def test_a_malformed_lock_names_no_local_packages(lock):
    assert source.local_packages(lock.encode()) == []


def test_only_the_root_as_a_local_source_still_builds(tmp_path, load):
    lock = _LOCK + '\n[[package]]\nname = "demo"\nversion = "0"\nsource = { editable = "." }\n'
    root = _project(tmp_path / "proj", {"uv.lock": lock})
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert request.environment.uv_lock == lock.encode()


# Local packages import from the shipped source (#366)

GREET = 'def greet():\n    return "hello from mylib"\n'


def _local_package_project(root: Path, shape: str, layout: str) -> tuple[Path, str]:
    """
    A source root whose `uv.lock` installs `mylib` from inside it, as a uv workspace
    member (`editable = "libs/mylib"`) or a path dependency (`directory = "mylib"`),
    with a src or flat layout. Returns the root and `mylib`'s expected import root.
    """
    if shape == "workspace":
        directory, kind = "libs/mylib", "editable"
        config = '\n[tool.uv.workspace]\nmembers = ["libs/*"]\n'
    else:
        directory, kind = "mylib", "directory"
        config = '\n[tool.uv.sources]\nmylib = { path = "./mylib" }\n'
    module = "src/mylib" if layout == "src" else "mylib"
    lock = (
        _LOCK
        + f'\n[[package]]\nname = "mylib"\nversion = "0"\nsource = {{ {kind} = "{directory}" }}\n'
        + '\n[[package]]\nname = "demo"\nversion = "0"\nsource = { virtual = "." }\n'
    )
    _project(
        root,
        {
            "uv.lock": lock,
            f"{directory}/pyproject.toml": '[project]\nname = "mylib"\nversion = "0"\n',
            f"{directory}/{module}/__init__.py": GREET,
        },
    )
    with (root / "pyproject.toml").open("a") as handle:
        handle.write(config)
    return root, f"{directory}/src" if layout == "src" else directory


JOB = "def f():\n    import mylib\n\n    return mylib.greet()\n"


@pytest.mark.parametrize("layout", ["src", "flat"])
@pytest.mark.parametrize("shape", ["workspace", "path"])
def test_local_packages_import_roots_come_before_the_root(
    tmp_path, load, hints, capsys, shape, layout
):
    root, expected = _local_package_project(tmp_path / "proj", shape, layout)
    # The lock is left out of the source (#483), yet still names the import roots.
    _exclude_lock(root)
    module = load(_write(root / "job.py", JOB))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert list(request.source.python_paths) == [expected, "."]
    assert not request.HasField("environment")
    assert "uv.lock" not in _members(request.source.archive)
    assert "is not sent: it is excluded from the source" in capsys.readouterr().err


@pytest.mark.parametrize("layout", ["src", "flat"])
def test_a_locally_imported_package_still_comes_first(tmp_path, layout):
    # Case 2 of #366: the client imported mylib, so discovery already lists its root.
    root, expected = _local_package_project(tmp_path / "proj", "workspace", layout)
    packaged = package(SourceRoot(root, (".", expected)))
    assert packaged.python_paths == (expected, ".")
    assert package(SourceRoot(root, (".",))).python_paths == packaged.python_paths


def test_the_refusal_names_every_local_package_but_no_virtual_member(tmp_path, load, hints):
    root, _ = _local_package_project(tmp_path / "proj", "workspace", "src")
    with (root / "uv.lock").open("a") as handle:
        handle.write(
            '\n[[package]]\nname = "tools"\nversion = "0"\nsource = { virtual = "libs/tools" }\n'
            '\n[[package]]\nname = "far"\nversion = "0"\nsource = { directory = "../far" }\n'
        )
    _write(root / "libs/tools/pyproject.toml", '[project]\nname = "tools"\nversion = "0"\n')
    module = load(_write(root / "job.py", JOB))
    with pytest.raises(SourcePackagingError) as caught:
        client.build_request(module.f, Resources(), None, (), {})
    assert "installs local packages (../far, libs/mylib)," in str(caught.value)
    assert "libs/tools" not in str(caught.value)


def test_the_request_names_no_absolute_path(tmp_path, load, hints):
    root, _ = _local_package_project(tmp_path / "proj", "path", "src")
    _exclude_lock(root)
    module = load(_write(root / "job.py", JOB))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert all(not p.startswith("/") and ".." not in p for p in request.source.python_paths)
    serialized = request.SerializeToString()
    assert str(root).encode() not in serialized and str(tmp_path).encode() not in serialized


@pytest.mark.parametrize("layout", ["src", "flat"])
def test_a_shipped_local_package_imports_on_the_worker(tmp_path, layout):
    # The live failure (Main 65f8468): with only the root on `sys.path`, the
    # project directory `mylib/` imports as an empty namespace package.
    root, expected = _local_package_project(tmp_path / "proj", "path", layout)
    _write(root / "job.py", JOB)
    found = discover(lambda: None, root)
    assert found is not None
    packaged = package(found)
    assert packaged.python_paths == (expected, ".")
    job = tmp_path / "job"
    _stage(job, packaged)
    extract(job)
    paths = source.python_paths(job)
    assert paths is not None

    def run(entries: list[Path]) -> subprocess.CompletedProcess:
        code = (
            "import sys\n"
            f"sys.path[0:0] = {[str(p) for p in entries]!r}\n"
            "import job\n"
            "print(job.f())\n"
        )
        return subprocess.run(
            [sys.executable, "-I", "-c", code],
            cwd=job / "source",
            capture_output=True,
            text=True,
            check=False,
        )

    worked = run(paths)
    assert worked.returncode == 0, worked.stderr
    assert worked.stdout.strip() == "hello from mylib"
    if layout == "src":
        shadowed = run([job / "source"])
        assert "module 'mylib' has no attribute 'greet'" in shadowed.stderr


@pytest.mark.parametrize("value", ["../libs/mylib", "/opt/libs/mylib", "C:\\libs\\mylib", "."])
def test_a_local_package_outside_the_root_adds_no_path(tmp_path, load, hints, capsys, value):
    lock = (
        _LOCK
        + f'\n[[package]]\nname = "mylib"\nversion = "0"\nsource = {{ directory = {json.dumps(value)} }}\n'
    )
    root = _project(tmp_path / "proj", {"uv.lock": lock, "mylib/src/mylib/__init__.py": GREET})
    if value != ".":
        _exclude_lock(root)
    module = load(_write(root / "job.py", JOB))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert list(request.source.python_paths) == ["."]
    err = capsys.readouterr().err
    if value == ".":
        assert request.HasField("environment") and not err
    else:
        assert "is not sent: it is excluded from the source" in err


def test_an_excluded_local_package_adds_no_path(tmp_path, load, hints, capsys):
    root, _ = _local_package_project(tmp_path / "proj", "workspace", "src")
    _exclude_lock(root, "libs/**")
    module = load(_write(root / "job.py", JOB))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert list(request.source.python_paths) == ["."]
    assert "is not sent: it is excluded from the source" in capsys.readouterr().err


def test_a_src_package_is_not_an_import_root(tmp_path):
    lock = _LOCK + '\n[[package]]\nname = "a"\nversion = "0"\nsource = { editable = "a" }\n'
    root = _project(tmp_path / "proj", {"uv.lock": lock, "a/src/__init__.py": "", "a/x.py": ""})
    packaged = package(SourceRoot(root, (".",)))
    assert packaged.python_paths == ("a", ".")


def test_a_wheel_path_dependency_adds_no_path(tmp_path):
    lock = (
        _LOCK
        + '\n[[package]]\nname = "a"\nversion = "0"\nsource = { path = "dist/a-0-py3-none-any.whl" }\n'
    )
    root = _project(tmp_path / "proj", {"uv.lock": lock, "dist/a-0-py3-none-any.whl": "w"})
    packaged = package(SourceRoot(root, (".",)))
    assert packaged.python_paths == (".",)


def test_without_a_lock_the_call_has_no_environment_and_hints_once(tmp_path, load, hints, capsys):
    root = _project(tmp_path / "proj")
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert request.HasField("source") and not request.HasField("environment")
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert f"the uv.lock of {root} is missing" in err and "uv lock" in err
    client.build_request(module.f, Resources(), None, (), {})
    assert capsys.readouterr().err == ""


def test_the_environment_is_the_packaged_snapshot(tmp_path, load):
    root = _project(tmp_path / "proj", {"uv.lock": _LOCK})
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), None, (), {})
    with tarfile.open(fileobj=io.BytesIO(request.source.archive), mode="r:gz") as tar:
        for name, sent in (
            ("pyproject.toml", request.environment.pyproject_toml),
            ("uv.lock", request.environment.uv_lock),
        ):
            handle = tar.extractfile(name)
            assert handle is not None and handle.read() == sent


def test_a_lock_symlink_leaving_the_root_sends_nothing(tmp_path, load):
    outside = _write(tmp_path / "secret" / "uv.lock", _LOCK)
    root = _project(tmp_path / "proj")
    (root / "uv.lock").symlink_to(outside)
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    with pytest.raises(SourcePackagingError, match="uv.lock is a symlink"):
        client.build_request(module.f, Resources(), None, (), {})


@pytest.mark.parametrize("how", ["symlink", "exclude", "gitignore"])
def test_a_lock_the_source_does_not_hold_as_a_file_is_not_sent(tmp_path, load, hints, capsys, how):
    root = _project(tmp_path / "proj", {"real.lock": _LOCK})
    if how == "symlink":
        (root / "uv.lock").symlink_to(root / "real.lock")
    else:
        _write(root / "uv.lock", _LOCK)
    if how == "exclude":
        with (root / "pyproject.toml").open("a") as handle:
            handle.write('\n[tool.nest.source]\nexclude = ["uv.lock"]\n')
    if how == "gitignore":
        _write(root / ".gitignore", "uv.lock\n")
        subprocess.run(["git", "init", "-q", str(root)], check=True)
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert request.HasField("source") and not request.HasField("environment")
    assert "excluded from the source or not a regular file" in capsys.readouterr().err


def test_an_excluded_lock_symlink_leaving_the_root_is_neither_read_nor_sent(
    tmp_path, load, hints, capsys
):
    outside = _write(tmp_path / "secret" / "uv.lock", _LOCK)
    root = _project(tmp_path / "proj")
    with (root / "pyproject.toml").open("a") as handle:
        handle.write('\n[tool.nest.source]\nexclude = ["uv.lock"]\n')
    (root / "uv.lock").symlink_to(outside)
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert not request.HasField("environment")
    assert _LOCK.encode() not in request.SerializeToString()
    assert "excluded from the source" in capsys.readouterr().err


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs on this platform")
def test_an_excluded_lock_that_is_not_a_regular_file_is_never_opened(tmp_path, load, hints):
    # Read only for import roots (#483): a FIFO would block a plain open.
    root = _project(tmp_path / "proj")
    _exclude_lock(root)
    os.mkfifo(root / "uv.lock")
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), None, (), {})
    assert list(request.source.python_paths) == ["."]


def test_project_sending_files_the_source_excludes_warns(tmp_path, load, capsys):
    root = _project(tmp_path / "proj", {"uv.lock": _LOCK})
    with (root / "pyproject.toml").open("a") as handle:
        handle.write('\n[tool.nest.source]\nexclude = ["uv.lock"]\n')
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    request = client.build_request(module.f, Resources(), root, (), {})
    assert request.environment.uv_lock == _LOCK.encode()
    assert "project= sends" in capsys.readouterr().err


def test_project_files_are_bounded(tmp_path, load, monkeypatch):
    root = _project(tmp_path / "proj", {"uv.lock": _LOCK + "#" * 4096})
    module = load(_write(tmp_path / "loose" / "job.py", "def f():\n    return 1\n"))
    monkeypatch.setattr(source, "MAX_FILE_BYTES", 1024)
    with client.source_setting(False), pytest.raises(SourcePackagingError, match="uv.lock is over"):
        client.build_request(module.f, Resources(), root, (), {})


def test_a_project_lock_that_is_a_fifo_is_refused_without_blocking(tmp_path, load):
    root = _project(tmp_path / "proj")
    os.mkfifo(root / "uv.lock")
    module = load(_write(tmp_path / "loose" / "job.py", "def f():\n    return 1\n"))
    with client.source_setting(False), pytest.raises(SourcePackagingError, match="not a regular"):
        client.build_request(module.f, Resources(), root, (), {})


def test_an_oversized_lock_is_refused_before_anything_is_sent(tmp_path, load, monkeypatch):
    root = _project(tmp_path / "proj", {"uv.lock": _LOCK + "#" * 4096})
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    monkeypatch.setattr(source, "MAX_FILE_BYTES", 1024)
    with pytest.raises(SourcePackagingError, match="uv.lock"):
        client.build_request(module.f, Resources(), None, (), {})


def test_a_lock_without_a_pyproject_builds_no_environment(tmp_path, load, hints, capsys):
    other = tmp_path / "other"
    _write(other / "uv.lock", _LOCK)
    _write(other / "lib.py")
    module = load(_write(tmp_path / "loose" / "job.py", "def f():\n    return 1\n"))
    with client.source_setting(other):
        request = client.build_request(module.f, Resources(), None, (), {})
    assert request.HasField("source") and not request.HasField("environment")
    assert capsys.readouterr().err == ""


def test_source_false_sends_neither_source_nor_dependency_files(tmp_path, load, capsys):
    root = _project(tmp_path / "proj", {"uv.lock": _LOCK})
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    with client.source_setting(False):
        request = client.build_request(module.f, Resources(), None, (), {})
    assert not request.HasField("source") and not request.HasField("environment")
    assert capsys.readouterr().err == ""


def test_an_explicit_source_root_brings_its_lock(tmp_path, load):
    other = _project(tmp_path / "other", {"uv.lock": _LOCK, "lib.py": ""})
    module = load(_write(tmp_path / "loose" / "job.py", "def f():\n    return 1\n"))
    with client.source_setting(other):
        request = client.build_request(module.f, Resources(), None, (), {})
    assert request.environment.uv_lock == (other / "uv.lock").read_bytes()
    assert "lib.py" in _members(request.source.archive)


def test_the_environment_id_matches_the_project_form(tmp_path, load):
    from nest.backends.slurm import environment_id

    root = _project(tmp_path / "proj", {"uv.lock": _LOCK})
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    discovered = client.build_request(module.f, Resources(), None, (), {}).environment
    legacy = client.build_request(module.f, Resources(), root, (), {}).environment
    assert discovered == legacy
    assert environment_id(discovered.pyproject_toml, discovered.uv_lock) == environment_id(
        (root / "pyproject.toml").read_bytes(), (root / "uv.lock").read_bytes()
    )


def test_project_is_deprecated_and_names_the_discovered_root(tmp_path, load):
    root = _project(tmp_path / "proj", {"uv.lock": _LOCK})
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    with pytest.warns(DeprecationWarning, match="project= is deprecated") as caught:
        fn = nest.remote(project=root)(module.f)
    [warning] = caught
    assert repr(str(root)) in str(warning.message) and "remove it" in str(warning.message)
    assert warning.filename == __file__
    assert fn.project == root


def test_project_without_a_discovered_root_still_sends_its_files(tmp_path, load):
    root = _project(tmp_path / "proj", {"uv.lock": _LOCK})
    module = load(_write(tmp_path / "loose" / "job.py", "def f():\n    return 1\n"))
    with pytest.warns(DeprecationWarning, match="source=<directory>"):
        fn = nest.remote(project=root, source=False)(module.f)
    with client.source_setting(fn.source):
        request = client.build_request(fn.func, Resources(), fn.project, (), {})
    assert request.environment.uv_lock == (root / "uv.lock").read_bytes()
    assert not request.HasField("source")


def test_a_project_other_than_the_source_root_is_refused(tmp_path, load, monkeypatch):
    root = _project(tmp_path / "proj", {"uv.lock": _LOCK})
    other = _project(tmp_path / "other", {"uv.lock": _LOCK})
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    with pytest.warns(DeprecationWarning, match="calls are refused"):
        fn = nest.remote(project=other)(module.f)
    monkeypatch.setattr(
        client, "_channel", lambda *a: (_ for _ in ()).throw(AssertionError("connected"))
    )
    with pytest.raises(client.ProjectConflictError, match="differs from the discovered") as error:
        fn.remote()
    assert str(other) in str(error.value) and str(root) in str(error.value)
    assert fn.local() == 1


def test_a_call_over_the_message_limit_names_both_sizes(tmp_path, load, monkeypatch):
    root = _project(tmp_path / "proj", {"helpers.py": "X = 1\n"})
    module = load(_write(root / "job.py", "def f(data):\n    return len(data)\n"))
    monkeypatch.setattr(client, "DEFAULT_GRPC_MAX_MESSAGE_BYTES", 64 * 1024)
    big = os.urandom(70 * 1024)
    with pytest.raises(SourcePackagingError, match=r"source archive \(\d+ bytes\).*source=False"):
        client.build_request(module.f, Resources(), None, (big,), {})
    # Without source the request is left to the transport, as before.
    with client.source_setting(False):
        assert client.build_request(module.f, Resources(), None, (big,), {}).payload


def test_source_setting_is_validated():
    with pytest.raises(TypeError, match="source must be"):
        nest.remote(source=1)(lambda: None)  # ty: ignore[invalid-argument-type]


def test_a_packaging_error_sends_nothing(tmp_path, load, monkeypatch):
    root = _project(tmp_path / "proj")
    (root / "escape").symlink_to(tmp_path)
    module = load(_write(root / "job.py", "def f():\n    return 1\n"))
    monkeypatch.setattr(
        client, "_channel", lambda *a: (_ for _ in ()).throw(AssertionError("connected"))
    )
    remote = nest.remote()(module.f)
    with pytest.raises(SourcePackagingError, match="escape is a symlink"):
        remote.remote()


@pytest.mark.parametrize("path", ["remote", "submit", "submit_with_key", "distributed"])
def test_an_unbuildable_lock_is_refused_before_any_submission(
    tmp_path, load, hints, monkeypatch, path
):
    # #483, on every path that submits work: nothing connects, packages or not.
    from nest import execution

    def boom(*args, **kwargs):
        raise AssertionError("connected")

    for target, name in (
        (client, "_channel"),
        (execution, "_channel"),
        (grpc, "insecure_channel"),
        (grpc, "secure_channel"),
    ):
        monkeypatch.setattr(target, name, boom)
    workspace = _project(tmp_path / "ws", {"uv.lock": _WORKSPACE_LOCK})
    module = load(_write(workspace / "job.py", "def f(x):\n    return 2 * x\n"))
    fn = nest.remote(nodes=2)(module.f) if path == "distributed" else nest.remote()(module.f)
    call = {
        "remote": lambda: fn.remote(21),
        "distributed": lambda: fn.remote(21),
        "submit": lambda: fn.submit(21),
        "submit_with_key": lambda: fn.submit_with_key("nest-test-483", 21),
    }[path]
    with pytest.raises(
        SourcePackagingError, match=r"local packages \(packages/a\).*Nothing was sent"
    ):
        call()
    # A local call is never refused: it packages nothing.
    assert fn(21) == 42 and fn.local(21) == 42


# End to end through the Controller and worker script


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


@pytest.fixture
def start(monkeypatch, hpc):
    from contextlib import ExitStack

    with ExitStack() as stack:

        def run(**settings):
            _, stub, address = stack.enter_context(
                controller_at_free_port(**{**hpc.controller_settings(), **settings})
            )
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield run


TASKS = """\
import os

import helpers

import nest


@nest.remote({options})
def compute(x):
    return helpers.double(x), helpers.__file__, os.getcwd(), os.environ.get("RANK")
"""


@pytest.fixture
def tasks(tmp_path, load, monkeypatch):
    def make(options: str = ""):
        root = _project(
            tmp_path / "proj",
            {
                "helpers.py": "def double(x):\n    return 2 * x\n",
                "data/train.parquet": "data",
                ".env": "TOKEN=canary-not-sent",
            },
        )
        # A `helpers` module imported by an earlier test is not this project's.
        monkeypatch.delitem(sys.modules, "helpers", raising=False)
        return root, load(_write(root / "tasks.py", TASKS.format(options=options)))

    return make


def _workers(hpc):
    return [
        call for call in hpc.calls("sbatch") if call["script"].endswith("scripts/worker.sbatch")
    ]


def _job_dir(hpc, job) -> Path:
    return hpc.base / "jobs" / job["args"][0]


def test_a_remote_call_imports_a_local_helper_module(start, hpc, tasks):
    start()
    _, module = tasks()
    value, helper_file, cwd, _ = module.compute.remote(21)
    assert value == 42
    [job] = _workers(hpc)
    job_dir = _job_dir(hpc, job)
    # Imported from the job's extraction, not from the caller's directory.
    assert Path(helper_file) == job_dir / "source" / "helpers.py"
    assert Path(cwd) == job_dir / "source"
    assert (job_dir / source.ARCHIVE_FILE).is_file()
    manifest = json.loads((job_dir / source.MANIFEST_FILE).read_text())
    assert manifest["digest"].startswith("sha256:")
    assert not (job_dir / "source" / ".env").exists()
    assert not (job_dir / "source" / "data").exists()
    extractions = [c for c in hpc.calls("python") if "--extract-source" in c["argv"]]
    assert len(extractions) == 1


@pytest.mark.parametrize("shape", ["workspace", "path"])
def test_a_local_package_imports_remotely_without_a_local_import(
    start, hpc, tmp_path, load, hints, monkeypatch, shape
):
    # The client never imported mylib, and the function imports it in its body (#366).
    start()
    root, _ = _local_package_project(tmp_path / "proj", shape, "src")
    _exclude_lock(root)
    monkeypatch.delitem(sys.modules, "mylib", raising=False)
    module = load(_write(root / "job.py", JOB))
    assert "mylib" not in sys.modules
    assert nest.remote()(module.f).remote() == "hello from mylib"


def test_a_user_environment_imports_the_source_too(start, hpc, tasks):
    start()
    # Discovered from the source root: no project= needed.
    root, module = tasks()
    _write(root / "uv.lock", "version = 1\n")
    value, helper_file, _, _ = module.compute.remote(4)
    assert value == 8
    [job] = _workers(hpc)
    assert job["args"][1]  # ran in the prepared user environment
    assert Path(helper_file) == _job_dir(hpc, job) / "source" / "helpers.py"


def test_a_packaged_module_importing_nest_gets_the_workers_nest(start, hpc, tasks):
    # #375: the build skips the uv.lock's Git-pinned nest; the worker supplies its own.
    start()
    root, module = tasks()
    _write(root / "helpers.py", "import nest\n\n\ndef double(x):\n    return nest.__file__\n")
    _write(root / "uv.lock", nest_git_lock())
    (hpc.bin / "git").write_text("#!/bin/sh\nexit 127\n")
    (hpc.bin / "git").chmod(0o755)
    nest_file, helper_file, _, _ = module.compute.remote(4)
    [job] = _workers(hpc)
    assert job["args"][1]  # ran in the prepared user environment
    assert Path(helper_file) == _job_dir(hpc, job) / "source" / "helpers.py"
    bootstrap = Path(nest_file).parent.parent
    assert bootstrap.name == ".nest-bootstrap" and bootstrap.is_relative_to(_job_dir(hpc, job))
    bundled = hpc.base / "releases" / hpc.bundle_id / "site" / "nest"
    assert Path(nest_file).parent.resolve() == bundled.resolve()


def test_ranks_of_a_distributed_call_share_one_extraction(start, hpc, tasks):
    start(NEST_SLURM_MEMORY_PER_GPU="1G")
    _, module = tasks("nodes=2")
    value, helper_file, _, rank = module.compute.remote(5)
    assert (value, rank) == (10, "0")
    [job] = _workers(hpc)
    assert Path(helper_file) == _job_dir(hpc, job) / "source" / "helpers.py"
    extractions = [c for c in hpc.calls("python") if "--extract-source" in c["argv"]]
    assert len(extractions) == 1


def test_source_false_runs_without_source(start, hpc, tasks):
    start()
    _, module = tasks("source=False")
    with pytest.raises(RemoteExecutionError) as caught:
        module.compute.remote(1)
    # As before E02, the worker cannot import the caller's local helper module.
    assert caught.value.remote_type == "builtins.ModuleNotFoundError"
    [job] = _workers(hpc)
    assert not (_job_dir(hpc, job) / source.MANIFEST_FILE).exists()


@pytest.mark.parametrize("path", ["blocking", "detached"])
@pytest.mark.parametrize(
    "features", [None, ("distributed", "walltime")], ids=["old", "feature-aware-no-source"]
)
def test_a_controller_that_would_drop_the_source_gets_no_submission(
    scripted_controller, tasks, path, features
):
    # An old Controller parses ExecuteRequest, drops field 6 and would run the call
    # against its own installed code; one that predates source lists no `source`.
    controller = scripted_controller(features)
    _, module = tasks()
    with pytest.raises(UnsupportedFeatureError) as caught:
        _SEND[path](module.compute)
    assert caught.value.features == ("source",)
    message = str(caught.value)
    assert "worker protocol 4" in message and "Nothing was submitted" in message
    assert "@nest.remote(source=False)" in message
    assert "mixed deployment" in message and "before v0.1.0a5" in message
    expected = [] if features is None else [("GetCapabilities", 0, "")]
    assert controller.calls == expected


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_a_controller_that_honors_source_is_asked_once_then_sent_it(
    scripted_controller, tasks, path
):
    controller = scripted_controller(("distributed", "source", "walltime"))
    _, module = tasks()
    _SEND[path](module.compute)
    rpc = "Execute" if path == "blocking" else "SubmitExecution"
    assert controller.calls == [("GetCapabilities", 0, ""), (rpc, 0, "")]
    [digest] = controller.sources
    assert digest.startswith("sha256:")


@pytest.mark.parametrize("features", [None, ("distributed", "walltime")], ids=["old", "no-source"])
def test_source_false_needs_no_capability(scripted_controller, tasks, features):
    controller = scripted_controller(features)
    _, module = tasks("source=False")
    assert module.compute.remote(1) == "ran"
    assert controller.calls == [("Execute", 0, "")]
    assert controller.sources == [""]


def test_an_older_worker_script_is_refused_before_staging(start, hpc, tasks):
    hpc.use_legacy_checkout()
    script = hpc.base / "project" / "scripts" / "worker.sbatch"
    script.write_text(
        script.read_text().replace(
            f"# nest-worker-protocol: {outcome.SCRIPT_PROTOCOL}",
            f"# nest-worker-protocol: {outcome.DISTRIBUTED_PROTOCOL}",
        )
    )
    start()
    _, module = tasks()
    with pytest.raises(WorkerProtocolError) as caught:
        module.compute.remote(1)
    assert _call(caught.value).code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "source=False" in (_call(caught.value).details() or "")
    assert hpc.calls("sbatch") == []
    assert list((hpc.base / "jobs").iterdir()) == []

    # The dependency-only path still runs on that script.
    @nest.remote()
    def plain():
        return "ok"

    assert plain.remote() == "ok"


def test_the_controller_refuses_an_unsafe_archive_before_anything_runs(start, hpc):
    stub = start()
    archive, digest = _crafted(("../escape.py", "file", b"import os"))
    request = execution_pb2.ExecuteRequest(
        payload=cloudpickle.dumps((lambda: 1, (), {})),
        source=execution_pb2.SourceArchive(archive=archive, digest=digest, python_paths=["."]),
    )
    with pytest.raises(grpc.RpcError) as caught:
        stub.Execute(request, timeout=30)
    assert _call(caught.value).code() == grpc.StatusCode.INVALID_ARGUMENT
    assert dict(_call(caught.value).trailing_metadata() or ())[ERROR_KIND_METADATA] == (
        "invalid_source"
    )
    assert hpc.request_ssh_calls() == []


def test_the_local_executor_ignores_the_source(tmp_path):
    root = _project(tmp_path / "proj", {"m.py": ""})
    packaged = package(SourceRoot(root, (".",)))
    with controller_at_free_port() as (_, stub, _address):
        response = stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 7, (), {})),
                source=execution_pb2.SourceArchive(
                    archive=packaged.archive, digest=packaged.digest, python_paths=["."]
                ),
            ),
            timeout=30,
        )
    assert cloudpickle.loads(response.result) == 7


# The Execution Registry path (PostgreSQL)


def test_the_source_is_in_the_request_identity_only_when_sent():
    from nest.admission import SubmissionRequest
    from nest.db.executions import request_digest

    plain = SubmissionRequest("execution", gpu=1, source_digest="sha256:" + "0" * 64)
    # A call without source keeps the identity it had before E02.
    assert "project_source" not in plain.requested_options()
    with_source = SubmissionRequest(
        "execution",
        gpu=1,
        source_digest="sha256:" + "0" * 64,
        project_source=("sha256:" + "1" * 64, (".", "src")),
    )
    assert with_source.requested_options()["project_source"] == {
        "digest": "sha256:" + "1" * 64,
        "python_paths": [".", "src"],
    }
    reordered = SubmissionRequest(
        "execution",
        gpu=1,
        source_digest="sha256:" + "0" * 64,
        project_source=("sha256:" + "1" * 64, ("src", ".")),
    )
    digests = {
        request_digest(r.kind, r.requested_options()) for r in (plain, with_source, reordered)
    }
    assert len(digests) == 3


class _SourceProject(unittest.TestCase):
    """A source project with a helper module and a function that imports it (no tests)."""

    def setUp(self):
        super().setUp()
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        self.project_root = _project(
            root / "proj", {"helpers.py": "def double(x):\n    return 2 * x\n"}
        )
        name = f"tasks_{uuid.uuid4().hex[:8]}"
        _write(
            self.project_root / f"{name}.py",
            "import helpers\n\n\ndef compute(x):\n    return helpers.double(x), helpers.__file__\n",
        )
        sys.path.insert(0, str(self.project_root))
        self.addCleanup(sys.path.remove, str(self.project_root))
        sys.modules.pop("helpers", None)
        self.addCleanup(sys.modules.pop, "helpers", None)
        self.addCleanup(sys.modules.pop, name, None)
        self.compute = importlib.import_module(name).compute

    def request(self):
        request = client.build_request(self.compute, Resources(), None, (3,), {})
        self.assertTrue(request.HasField("source"))
        return request


class RegistrySourceTests(_SourceProject, registry._Base):
    """`Execute` through the registry stages, pins the script's protocol and runs the source."""

    def test_the_source_is_staged_and_imported(self):
        response = self.stub.Execute(self.request(), timeout=60, metadata=self.metadata())
        value, helper_file = cloudpickle.loads(response.result)
        self.assertEqual(value, 6)
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["worker_protocol"]), ("succeeded", outcome.SCRIPT_PROTOCOL)
        )
        self.assertGreaterEqual(outcome.SCRIPT_PROTOCOL, outcome.SOURCE_PROTOCOL)
        job_dir = Path(self.backend.attempt_dir(attempt["execution_id"], attempt["attempt_number"]))
        self.assertEqual(Path(helper_file), job_dir / "source" / "helpers.py")

    def test_an_older_script_fails_the_attempt_before_staging(self):
        script = self.hpc.base / "project" / "scripts" / "worker.sbatch"
        script.write_text(
            script.read_text().replace(
                f"# nest-worker-protocol: {outcome.SCRIPT_PROTOCOL}",
                f"# nest-worker-protocol: {outcome.DISTRIBUTED_PROTOCOL}",
            )
        )
        error = self.refused(
            lambda: self.stub.Execute(self.request(), timeout=60, metadata=self.metadata())
        )
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(self.sbatch_calls(), [])
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "failed")
        self.assertFalse(any(self.hpc.base.joinpath("jobs").rglob(source.ARCHIVE_FILE)))

    def test_an_older_script_is_refused_before_the_environment_build(self):
        script = self.hpc.base / "project" / "scripts" / "worker.sbatch"
        script.write_text(
            script.read_text().replace(
                f"# nest-worker-protocol: {outcome.SCRIPT_PROTOCOL}",
                f"# nest-worker-protocol: {outcome.DISTRIBUTED_PROTOCOL}",
            )
        )
        _write(self.project_root / "uv.lock", "version = 1\n")
        request = client.build_request(self.compute, Resources(), self.project_root, (3,), {})
        self.assertTrue(request.HasField("environment") and request.HasField("source"))
        error = self.refused(
            lambda: self.stub.Execute(request, timeout=60, metadata=self.metadata())
        )
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("source packaging", error.details() or "")
        # Neither the environment build nor the worker was submitted.
        self.assertEqual(self.sbatch_calls(), [])
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "failed")

    def test_an_unsafe_archive_is_refused_before_admission(self):
        request = self.request()
        archive, digest = _crafted(("../escape.py", "file", b"x"))
        request.source.CopyFrom(
            execution_pb2.SourceArchive(archive=archive, digest=digest, python_paths=["."])
        )
        error = self.refused(
            lambda: self.stub.Execute(request, timeout=60, metadata=self.metadata())
        )
        self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertEqual(self.attempts(), [])
        self.assert_nothing_sent()


class DetachedSourceIdentityTests(_SourceProject, detached._DetachedBase):
    """
    A source snapshot is part of the request under an idempotency key: the same
    request recovers its execution, other source under the key is a conflict.
    """

    def setUp(self):
        super().setUp()
        _write(self.project_root / "lib" / "extra.py", "X = 1\n")

    def submit_source(self, request, key):
        return self.stub.SubmitExecution(
            request, timeout=30, metadata=self.metadata(x_nest_idempotency_key=key)
        )

    def assert_conflict(self, request, key):
        error = self.refused(lambda: self.submit_source(request, key))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", error.details() or "")
        self.idle()
        # Only the first request was ever submitted.
        self.assertEqual(len(self.attempts()), 1)
        self.assertEqual(len(_workers(self.hpc)), 1)

    def test_an_unchanged_retry_recovers_the_execution_and_submits_once(self):
        first = self.submit_source(self.request(), "same-source")
        again = self.submit_source(self.request(), "same-source")
        self.assertEqual(again.execution_id, first.execution_id)
        self.idle()
        self.assertEqual(len(self.attempts()), 1)
        self.assertEqual(len(_workers(self.hpc)), 1)

    def test_a_changed_helper_under_the_same_key_is_a_conflict(self):
        before = self.request()
        self.submit_source(before, "changed-helper")
        self.idle()
        _write(self.project_root / "helpers.py", "def double(x):\n    return 999 * x\n")
        after = self.request()
        # The pickled call is the same; only the source differs.
        self.assertEqual(after.payload, before.payload)
        self.assertNotEqual(after.source.digest, before.source.digest)
        self.assert_conflict(after, "changed-helper")

    def test_changed_python_paths_under_the_same_key_are_a_conflict(self):
        before = self.request()
        self.submit_source(before, "changed-paths")
        after = self.request()
        after.source.python_paths.append("lib")
        self.assertEqual(after.source.digest, before.source.digest)
        self.assert_conflict(after, "changed-paths")

    def test_adding_or_dropping_the_source_under_the_same_key_is_a_conflict(self):
        with_source = self.request()
        without = execution_pb2.ExecuteRequest()
        without.CopyFrom(with_source)
        without.ClearField("source")
        for first, second, key in (
            (with_source, without, "drop-source"),
            (without, with_source, "add-source"),
        ):
            with self.subTest(key=key):
                self.submit_source(first, key)
                error = self.refused(lambda second=second, key=key: self.submit_source(second, key))
                self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
                self.assertIn("idempotency_conflict", error.details() or "")
        self.idle()
        self.assertEqual(len(self.attempts()), 2)


def test_pyproject_with_utf8_bom_is_packaged(tmp_path):
    root = _project(tmp_path / "proj", {"train.py": "x = 1\n"})
    # Windows PowerShell 5's `Set-Content -Encoding utf8` writes a BOM; uv reads it.
    (root / "pyproject.toml").write_bytes(
        b"\xef\xbb\xbf" + b'[project]\nname = "demo"\nversion = "0"\n'
    )
    packaged = package(SourceRoot(root, (".",)))
    assert "pyproject.toml" in _members(packaged.archive)
