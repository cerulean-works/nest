"""Compares the Controller's wheel selection (#435) with the HPC runtime image it is for.

tests/smoke_hpc_runtime.sh runs this inside the image:

1. The Python, glibc, wheel tags and markers written in `selection_child.py` are this image's.
2. For two real locks, the selected wheels are exactly what `uv sync` installs here:
   the same packages, versions and wheel tags.
3. scripts/environment-smoke.sbatch, given those wheels in a wheel store, installs the same
   files as `uv sync`.

Needs `packaging` and network access to PyPI.

Usage: python tests/check_wheel_selection.py REPOSITORY
"""

from __future__ import annotations

import hashlib
import importlib
import os
import platform
import subprocess
import sys
import tempfile
import urllib.request
from email.parser import HeaderParser
from pathlib import Path
from types import ModuleType

from packaging.markers import default_environment
from packaging.tags import Tag, parse_tag, sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

# Native code, the stable ABI, many tags per file, markers, and an extra.
SAMPLE = """\
[project]
name = "sample"
version = "0"
requires-python = ">=3.14"
dependencies = [
    "numpy", "cryptography", "orjson", "pydantic", "charset-normalizer", "markupsafe",
    "httpx[http2]", "psutil", "pyyaml",
    "colorama; sys_platform == 'win32'",
    "uvloop; platform_python_implementation == 'CPython' and sys_platform != 'win32'",
    "tomli; python_version < '3.11'",
]
[dependency-groups]
dev = ["iniconfig"]
"""

Installed = dict[str, tuple[str, frozenset[Tag]]]


def load(repository: Path) -> tuple[ModuleType, ModuleType]:
    """Two modules of `nest` without its `__init__`, whose dependencies this image lacks."""
    package = ModuleType("nest")
    package.__path__ = [str(repository / "src/nest")]
    sys.modules["nest"] = package
    selection = importlib.import_module("nest.wheel_selection")
    return selection, importlib.import_module("nest.selection_child")


def check_target(child: ModuleType) -> None:
    machine = platform.machine()
    assert sys.version_info[:2] == child.TARGET_PYTHON, sys.version
    glibc = ".".join(map(str, child.TARGET_GLIBC))
    assert os.confstr("CS_GNU_LIBC_VERSION") == f"glibc {glibc}"
    expected_tags, actual_tags = child.target_tags(machine), list(sys_tags())
    assert set(expected_tags) == set(actual_tags), set(expected_tags) ^ set(actual_tags)
    # uv prefers any manylinux tag to a plain `linux_*` one. `packaging` 26.3 does the
    # opposite, so only the other tags' order can be compared with it.
    assert _without_plain_linux(expected_tags) == _without_plain_linux(actual_tags)
    # Kernel details, which selection refuses to guess.
    unknown = {"platform_release", "platform_version"}
    actual = {k: v for k, v in default_environment().items() if k not in unknown}
    expected = {k: v for k, v in child.target_environment(machine).items() if k not in unknown}
    assert expected == actual, (expected, actual)


def _without_plain_linux(tags: list[Tag]) -> list[Tag]:
    return [tag for tag in tags if not tag.platform.startswith("linux_")]


def sync(project: Path) -> None:
    """`uv sync` with the flags of scripts/environment-smoke.sbatch."""
    subprocess.run(
        ["uv", "sync", "--frozen", "--no-dev", "--no-install-project"],
        cwd=project,
        env={k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"},
        check=True,
    )


def installed(venv: Path) -> Installed:
    found = {}
    for info in venv.glob("lib/python3*/site-packages/*.dist-info"):
        metadata = HeaderParser().parsestr((info / "METADATA").read_text())
        wheel = HeaderParser().parsestr((info / "WHEEL").read_text())
        tags = frozenset(tag for value in wheel.get_all("Tag", []) for tag in parse_tag(value))
        found[canonicalize_name(metadata["Name"])] = (metadata["Version"], tags)
    return found


# How a package came in, not what it contains: these differ for a local wheel.
ORIGIN = {"RECORD", "REQUESTED", "direct_url.json", "uv_cache.json"}


def contents(venv: Path) -> dict[str, str]:
    """The SHA-256 of every installed file, by its path in site-packages."""
    [site] = venv.glob("lib/python3*/site-packages")
    return {
        str(path.relative_to(site)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in site.rglob("*")
        if path.is_file() and path.suffix != ".pyc" and path.name not in ORIGIN
    }


# Stands in for Apptainer, as this already is the image: maps the two bind mounts.
APPTAINER = """\
#!/bin/bash
set -eu
shift
while [[ "$1" == --* ]]; do case "$1" in
    --cleanenv) shift ;;
    --home) home=$2; shift 2 ;;
    --bind) case "$2" in
        *:/wheels:ro) wheels=${2%%:*} ;;
        *:/workspace) work=${2%%:*} ;;
        esac; shift 2 ;;
    *) shift 2 ;;
esac; done
shift
args=()
for a; do a=${a//\\/workspace/$work}; args+=("${a//\\/wheels/${wheels:-/wheels}}"); done
cd "$work"
exec env -i PATH="$PATH" HOME="$home" "${args[@]}"
"""


def build_from_store(work: Path, repository: Path, wheels: tuple) -> Path:
    """The venv that the build script makes of `wheels`."""
    store, base, tools = work / "store", work / "base", work / "tools"
    for path in (store, *(store / n for n in ("wheels", "partial", "lists", "builds"))):
        path.mkdir(mode=0o700)
    for wheel in wheels:
        with urllib.request.urlopen(wheel.url, timeout=60) as answer:
            data = answer.read()
        assert hashlib.sha256(data).hexdigest() == wheel.sha256, wheel.filename
        (store / "wheels" / wheel.sha256).write_bytes(data)
    lines = sorted(f"{wheel.sha256}  {wheel.filename}\n" for wheel in wheels)
    listed = hashlib.sha256("".join(lines).encode()).hexdigest()
    (store / "lists" / listed).write_text("".join(lines))

    environment = base / "environments" / ("a" * 64)
    environment.mkdir(parents=True)
    (environment / "uv.lock").write_text("version = 1\n")
    (base / "images").mkdir()
    (base / "images" / "uv-python314.sif").write_text("image")
    tools.mkdir()
    (tools / "apptainer").write_text(APPTAINER)
    (tools / "apptainer").chmod(0o755)
    script = repository / "scripts/environment-smoke.sbatch"
    subprocess.run(
        ["bash", script, "a" * 64, base, "copy", "apptainer", "none", store, listed],
        env={"PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(work), "SLURM_JOB_ID": "1"},
        check=True,
    )
    [venv] = environment.glob("runtimes/*/.venv")
    return venv


def compare(name: str, project: Path, selection: ModuleType, repository: Path) -> None:
    selector = selection.WheelSelector()
    wheels = selector.select(
        (project / "pyproject.toml").read_bytes(),
        (project / "uv.lock").read_bytes(),
        platform.machine(),
        user="check",
    )
    selected: Installed = {}
    for wheel in wheels:
        tags = parse_wheel_filename(wheel.filename)[3]
        selected[canonicalize_name(wheel.name)] = (wheel.version, tags)
    sync(project)
    actual = installed(project / ".venv")
    assert selected and len(selected) == len(wheels)
    differences = [
        f"{key}: selected {selected.get(key)}, installed {actual.get(key)}"
        for key in sorted(selected.keys() | actual.keys())
        if selected.get(key) != actual.get(key)
    ]
    assert not differences, "\n".join(differences)
    print(f"{name}: the {len(wheels)} selected wheels are what uv sync installs")

    store = project.with_name(f"{project.name}-store").resolve()
    store.mkdir()
    venv = build_from_store(store, repository, wheels)
    assert installed(venv) == actual
    built, synced = contents(venv), contents(project / ".venv")
    different = sorted(k for k in built.keys() | synced.keys() if built.get(k) != synced.get(k))
    assert built and not different, different[:20]
    print(f"{name}: the build from a wheel store installs the same {len(built)} files")


def compare_all(repository: Path, selection: ModuleType) -> None:
    with tempfile.TemporaryDirectory() as work:
        sample, own = Path(work, "sample"), Path(work, "nest")
        sample.mkdir()
        own.mkdir()
        (sample / "pyproject.toml").write_text(SAMPLE)
        subprocess.run(["uv", "lock"], cwd=sample, check=True)
        for name in ("pyproject.toml", "uv.lock"):
            (own / name).write_bytes((repository / name).read_bytes())
        compare("sample project", sample, selection, repository)
        compare("Nest's own lock", own, selection, repository)


def main() -> None:
    repository = Path(sys.argv[1]).resolve()
    selection, child = load(repository)
    check_target(child)
    print("The target's Python, glibc, tags and markers are this image's")
    compare_all(repository, selection)


if __name__ == "__main__":
    main()
