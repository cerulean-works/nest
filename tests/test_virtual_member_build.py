"""
A real `uv` environment build of a workspace whose only local sources are
`virtual` members (#483), from the two files the client sends and with the
members' directories absent, as on the build side. The `uv sync` flags are read
from `scripts/environment-smoke.sbatch`, so the test follows the build script.

Offline: the dependencies are wheels made here, served by a local `find-links`
directory, and the uv cache is the test's own.
"""

import base64
import hashlib
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

import pytest

from nest import client
from nest.remote import Resources

ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = ROOT / "scripts" / "environment-smoke.sbatch"
UV = shutil.which("uv")

pytestmark = pytest.mark.skipif(UV is None, reason="uv is not on PATH")


def _sync_flags() -> list[str]:
    """The flags of the build script's `uv sync`, before the supplied packages."""
    [line] = re.findall(r'^\s*uv sync (.*) "\$@"$', BUILD_SCRIPT.read_text(), re.MULTILINE)
    return shlex.split(line)


def _wheel(directory: Path, name: str) -> None:
    """A pure-Python wheel of module `name` with `VALUE = name`."""
    files = {
        f"{name}.py": f"VALUE = {name!r}\n".encode(),
        f"{name}-1.0.dist-info/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n".encode(),
        f"{name}-1.0.dist-info/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: nest-tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
    }
    record = [
        f"{path},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()},{len(data)}"
        for path, data in files.items()
    ]
    record.append(f"{name}-1.0.dist-info/RECORD,,")
    files[f"{name}-1.0.dist-info/RECORD"] = ("\n".join(record) + "\n").encode()
    with zipfile.ZipFile(directory / f"{name}-1.0-py3-none-any.whl", "w") as wheel:
        for path, data in files.items():
            wheel.writestr(path, data)


def _uv_env(cache: Path) -> dict[str, str]:
    """This environment without the test run's own uv or virtual environment settings."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("UV_") and k != "VIRTUAL_ENV"}
    env.update(
        UV_CACHE_DIR=str(cache),
        UV_OFFLINE="1",
        UV_PYTHON=sys.executable,
        UV_PYTHON_DOWNLOADS="never",
    )
    return env


def _member(directory: Path, name: str, dependency: str, *, package: bool) -> None:
    directory.mkdir(parents=True)
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "0"\nrequires-python = ">=3.14"\n'
        f'dependencies = ["{dependency}"]\n' + ("" if package else "\n[tool.uv]\npackage = false\n")
    )


def test_a_workspace_of_virtual_members_builds_without_them(tmp_path, monkeypatch):
    uv = UV
    assert uv is not None
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    for name in ("rootdep", "useddep", "unuseddep"):
        _wheel(wheels, name)

    # The root depends on `rootdep` and on the virtual member `used`; the virtual
    # member `unused` is in the workspace only.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_text(
        '[project]\nname = "ws"\nversion = "0"\nrequires-python = ">=3.14"\n'
        'dependencies = ["rootdep", "used"]\n\n'
        '[tool.uv.workspace]\nmembers = ["packages/*"]\n\n'
        "[tool.uv.sources]\nused = { workspace = true }\n\n"
        f"[tool.uv]\nno-index = true\nfind-links = [{str(wheels)!r}]\n"
    )
    _member(workspace / "packages" / "used", "used", "useddep", package=False)
    _member(workspace / "packages" / "unused", "unused", "unuseddep", package=False)
    lock = subprocess.run(
        [uv, "lock"],
        cwd=workspace,
        env=_uv_env(tmp_path / "lock-cache"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert lock.returncode == 0, lock.stderr
    sources = re.findall(
        r"^source = \{ (\w+) = ", (workspace / "uv.lock").read_text(), re.MULTILINE
    )
    assert sorted(sources) == ["registry"] * 3 + ["virtual"] * 3

    # The client sends the two files, as the source root's environment.
    job = workspace / "job.py"
    job.write_text("def f():\n    return 1\n")
    name = f"job_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(name, job)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    request = client.build_request(module.f, Resources(), None, (), {})
    assert request.HasField("environment")

    # The build side gets only those two files: the members' directories are absent.
    build = tmp_path / "environments" / "build"
    build.mkdir(parents=True)
    (build / "pyproject.toml").write_bytes(request.environment.pyproject_toml)
    (build / "uv.lock").write_bytes(request.environment.uv_lock)
    venv = build / ".venv"
    synced = subprocess.run(
        [uv, "sync", *_sync_flags()],
        cwd=build,
        env={**_uv_env(tmp_path / "build-cache"), "UV_PROJECT_ENVIRONMENT": str(venv)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert synced.returncode == 0, synced.stderr
    assert sorted(p.name for p in build.iterdir()) == [".venv", "pyproject.toml", "uv.lock"]

    def imports(module: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [venv / "bin" / "python", "-I", "-c", f"import {module}; print({module}.VALUE)"],
            capture_output=True,
            text=True,
            check=False,
        )

    # The root's dependencies, including those it reaches through a virtual
    # member it depends on, import; a member the root does not depend on has its
    # own dependencies left out, and no member is installed.
    for installed in ("rootdep", "useddep"):
        result = imports(installed)
        assert result.returncode == 0 and result.stdout.strip() == installed, result.stderr
    for absent in ("unuseddep", "used", "unused"):
        assert "ModuleNotFoundError" in imports(absent).stderr
