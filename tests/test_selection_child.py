"""Tests for choosing one wheel per package from a parsed pylock.toml."""

from __future__ import annotations

import platform
import sys
import tomllib
from typing import Any

import pytest
from packaging.tags import Tag

from nest.selection_child import (
    MACHINES,
    TARGET_GLIBC,
    TARGET_PYTHON,
    ChoiceError,
    choose,
    target_environment,
    target_tags,
)

SHA = "0" * 64


def _wheel_url(filename: str) -> str:
    return f"https://example.com/{filename}"


def _wheel(
    *,
    url: str | None = None,
    name: str | None = None,
    path: str | None = None,
    size: int | None = None,
    hashes: dict[str, str] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"hashes": hashes if hashes is not None else {"sha256": SHA}}
    if url is not None:
        entry["url"] = url
    if name is not None:
        entry["name"] = name
    if path is not None:
        entry["path"] = path
    if size is not None:
        entry["size"] = size
    return entry


def _package(
    name: str = "demo",
    version: str | None = "1.0.0",
    *,
    wheels: list[dict[str, Any]] | None = None,
    sdist: dict[str, Any] | None = None,
    archive: dict[str, Any] | None = None,
    directory: dict[str, Any] | None = None,
    vcs: dict[str, Any] | None = None,
    marker: str | None = None,
    requires_python: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": name}
    if version is not None:
        entry["version"] = version
    if wheels is not None:
        entry["wheels"] = wheels
    if sdist is not None:
        entry["sdist"] = sdist
    if archive is not None:
        entry["archive"] = archive
    if directory is not None:
        entry["directory"] = directory
    if vcs is not None:
        entry["vcs"] = vcs
    if marker is not None:
        entry["marker"] = marker
    if requires_python is not None:
        entry["requires-python"] = requires_python
    return entry


def _lock(
    packages: list[dict[str, Any]],
    *,
    requires_python: str | None = ">=3.12",
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "lock-version": "1.0",
        "created-by": "uv",
        "packages": packages,
    }
    if requires_python is not None:
        document["requires-python"] = requires_python
    return document


def test_constants() -> None:
    assert TARGET_PYTHON == (3, 14)
    assert TARGET_GLIBC == (2, 36)
    assert MACHINES == ("x86_64", "aarch64")


def test_target_tags_for_both_machines() -> None:
    x86 = target_tags("x86_64")
    assert x86[0] == Tag("cp314", "cp314", "manylinux_2_36_x86_64")
    assert Tag("py3", "none", "any") in x86
    assert x86.index(Tag("py3", "none", "any")) > x86.index(
        Tag("cp314", "cp314", "manylinux_2_36_x86_64")
    )
    x86_platforms = [
        tag.platform for tag in x86 if tag.interpreter == "cp314" and tag.abi == "cp314"
    ]
    assert x86_platforms[0] == "manylinux_2_36_x86_64"
    assert x86_platforms[-3:] == [
        "manylinux_2_5_x86_64",
        "manylinux1_x86_64",
        "linux_x86_64",
    ]
    assert x86_platforms[x86_platforms.index("manylinux_2_17_x86_64") + 1] == "manylinux2014_x86_64"
    assert x86_platforms[x86_platforms.index("manylinux_2_12_x86_64") + 1] == "manylinux2010_x86_64"
    assert x86_platforms[x86_platforms.index("manylinux2010_x86_64") + 1] == (
        "manylinux_2_11_x86_64"
    )
    assert not any("musllinux" in platform for platform in x86_platforms)
    assert any(tag == Tag("cp38", "abi3", "manylinux2014_x86_64") for tag in x86)

    arm = target_tags("aarch64")
    assert arm[0] == Tag("cp314", "cp314", "manylinux_2_36_aarch64")
    arm_platforms = [
        tag.platform for tag in arm if tag.interpreter == "cp314" and tag.abi == "cp314"
    ]
    assert arm_platforms[-3:] == [
        "manylinux_2_17_aarch64",
        "manylinux2014_aarch64",
        "linux_aarch64",
    ]
    assert "manylinux_2_16_aarch64" not in arm_platforms
    assert not any("musllinux" in platform for platform in arm_platforms)

    with pytest.raises(ValueError):
        target_tags("riscv64")


def test_target_environment() -> None:
    env = target_environment("aarch64")
    expected_full = platform.python_version() if sys.version_info[:2] == (3, 14) else "3.14.0"
    assert env == {
        "implementation_name": "cpython",
        "implementation_version": expected_full,
        "os_name": "posix",
        "platform_machine": "aarch64",
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": "Linux",
        "platform_version": "",
        "python_full_version": expected_full,
        "python_version": "3.14",
        "sys_platform": "linux",
    }
    with pytest.raises(ValueError):
        target_environment("riscv64")


def test_uv_toml_selects_compiled_wheel_per_machine() -> None:
    document = tomllib.loads(
        """
        lock-version = "1.0"
        created-by = "uv"
        requires-python = ">=3.12"

        [[packages]]
        name = "demo"
        version = "1.0.0"

        [[packages.wheels]]
        url = "https://example.com/demo-1.0.0-cp314-cp314-manylinux_2_36_x86_64.whl"
        size = 100
        upload-time = 2026-01-01T00:00:00Z
        hashes = { sha256 = "0000000000000000000000000000000000000000000000000000000000000000" }

        [[packages.wheels]]
        url = "https://example.com/demo-1.0.0-cp314-cp314-manylinux_2_36_aarch64.whl"
        size = 200
        hashes = { sha256 = "1111111111111111111111111111111111111111111111111111111111111111" }
        """
    )
    x86 = choose(document, "x86_64")
    assert x86["refused"] == []
    assert x86["wheels"] == [
        {
            "name": "demo",
            "version": "1.0.0",
            "filename": "demo-1.0.0-cp314-cp314-manylinux_2_36_x86_64.whl",
            "url": "https://example.com/demo-1.0.0-cp314-cp314-manylinux_2_36_x86_64.whl",
            "sha256": "0" * 64,
            "size": 100,
        }
    ]
    arm = choose(document, "aarch64")
    assert arm["refused"] == []
    assert arm["wheels"][0]["filename"] == ("demo-1.0.0-cp314-cp314-manylinux_2_36_aarch64.whl")
    assert arm["wheels"][0]["size"] == 200


def test_prefers_newest_compatible_manylinux_over_older_and_pure() -> None:
    for machine in MACHINES:
        doc = _lock(
            [
                _package(
                    "demo",
                    wheels=[
                        _wheel(url=_wheel_url("demo-1.0.0-py3-none-any.whl")),
                        _wheel(
                            url=_wheel_url(f"demo-1.0.0-cp314-cp314-manylinux_2_17_{machine}.whl")
                        ),
                        _wheel(
                            url=_wheel_url(f"demo-1.0.0-cp314-cp314-manylinux_2_36_{machine}.whl"),
                            size=5,
                        ),
                        _wheel(
                            url=_wheel_url(f"demo-1.0.0-cp314-cp314-manylinux_2_40_{machine}.whl")
                        ),
                    ],
                )
            ]
        )
        result = choose(doc, machine)
        assert result["refused"] == []
        assert [entry["filename"] for entry in result["wheels"]] == [
            f"demo-1.0.0-cp314-cp314-manylinux_2_36_{machine}.whl"
        ]


@pytest.mark.parametrize(
    ("machine", "filename"),
    [
        ("x86_64", "demo-1.0.0-cp314-cp314-musllinux_1_2_x86_64.whl"),
        ("x86_64", "demo-1.0.0-cp314-cp314-macosx_11_0_arm64.whl"),
        ("aarch64", "demo-1.0.0-cp314-cp314-macosx_11_0_arm64.whl"),
        ("x86_64", "demo-1.0.0-cp314-cp314-win_amd64.whl"),
        ("aarch64", "demo-1.0.0-cp314-cp314-win_arm64.whl"),
        ("x86_64", "demo-1.0.0-cp315-cp315-manylinux_2_36_x86_64.whl"),
        ("x86_64", "demo-1.0.0-cp314-cp314t-manylinux_2_36_x86_64.whl"),
        ("aarch64", "demo-1.0.0-cp314-cp314t-manylinux_2_36_aarch64.whl"),
        ("x86_64", "demo-1.0.0-cp314-cp314-manylinux_2_40_x86_64.whl"),
    ],
)
def test_incompatible_wheels_never_chosen(machine: str, filename: str) -> None:
    doc = _lock(
        [
            _package(
                "demo",
                wheels=[
                    _wheel(url=_wheel_url("demo-1.0.0-py3-none-any.whl"), size=10),
                    _wheel(url=_wheel_url(filename), size=20),
                ],
            )
        ]
    )
    result = choose(doc, machine)
    assert result["refused"] == []
    assert [entry["filename"] for entry in result["wheels"]] == ["demo-1.0.0-py3-none-any.whl"]

    only_bad = _lock([_package("demo", wheels=[_wheel(url=_wheel_url(filename))])])
    assert choose(only_bad, machine) == {
        "wheels": [],
        "refused": [{"name": "demo", "version": "1.0.0", "reason": "no_wheel"}],
    }


def test_abi3_wheel_accepted() -> None:
    doc = _lock(
        [
            _package(
                "demo",
                wheels=[
                    _wheel(url=_wheel_url("demo-1.0.0-py3-none-any.whl")),
                    _wheel(
                        url=_wheel_url("demo-1.0.0-cp38-abi3-manylinux2014_x86_64.whl"),
                        size=7,
                    ),
                ],
            )
        ]
    )
    result = choose(doc, "x86_64")
    assert result["refused"] == []
    assert [entry["filename"] for entry in result["wheels"]] == [
        "demo-1.0.0-cp38-abi3-manylinux2014_x86_64.whl"
    ]


def test_percent_encoded_wheel_url() -> None:
    encoded = "https://example.com/files/demo-1.0.0%2Bcpu-cp314-cp314-manylinux_2_36_x86_64.whl"
    doc = _lock(
        [
            _package(
                "demo",
                "1.0.0+cpu",
                wheels=[_wheel(url=encoded, size=42)],
            )
        ]
    )
    result = choose(doc, "x86_64")
    assert result["refused"] == []
    assert result["wheels"] == [
        {
            "name": "demo",
            "version": "1.0.0+cpu",
            "filename": "demo-1.0.0+cpu-cp314-cp314-manylinux_2_36_x86_64.whl",
            "url": encoded,
            "sha256": SHA,
            "size": 42,
        }
    ]


def test_percent_encoded_archive_wheel_url() -> None:
    encoded = "https://example.com/files/demo-1.0.0%2Bcpu-cp314-cp314-manylinux_2_36_x86_64.whl"
    doc = _lock(
        [
            _package(
                "demo",
                "1.0.0+cpu",
                archive={"url": encoded, "size": 5, "hashes": {"sha256": SHA}},
            )
        ]
    )
    result = choose(doc, "x86_64")
    assert result["refused"] == []
    assert result["wheels"][0]["filename"] == (
        "demo-1.0.0+cpu-cp314-cp314-manylinux_2_36_x86_64.whl"
    )
    assert result["wheels"][0]["url"] == encoded


def test_direct_wheel_url_accepted() -> None:
    url = _wheel_url("demo-1.0.0-cp314-cp314-manylinux_2_36_x86_64.whl")
    doc = _lock(
        [
            _package(
                "demo",
                archive={"url": url, "size": 77, "hashes": {"sha256": SHA}},
            )
        ]
    )
    result = choose(doc, "x86_64")
    assert result == {
        "wheels": [
            {
                "name": "demo",
                "version": "1.0.0",
                "filename": "demo-1.0.0-cp314-cp314-manylinux_2_36_x86_64.whl",
                "url": url,
                "sha256": SHA,
                "size": 77,
            }
        ],
        "refused": [],
    }


def test_direct_wheel_url_incompatible_tags_refused() -> None:
    url = _wheel_url("demo-1.0.0-cp314-cp314-manylinux_2_36_aarch64.whl")
    doc = _lock(
        [
            _package(
                "demo",
                archive={"url": url, "hashes": {"sha256": SHA}},
            )
        ]
    )
    assert choose(doc, "x86_64") == {
        "wheels": [],
        "refused": [{"name": "demo", "version": "1.0.0", "reason": "no_wheel"}],
    }


def test_wheel_filename_uses_declared_name() -> None:
    doc = _lock(
        [
            _package(
                "demo",
                wheels=[
                    _wheel(
                        name="demo-1.0.0-py3-none-any.whl",
                        url="https://example.com/blobs/4d19",
                        size=9,
                    )
                ],
            )
        ]
    )
    result = choose(doc, "x86_64")
    assert result["refused"] == []
    assert result["wheels"][0]["filename"] == "demo-1.0.0-py3-none-any.whl"
    assert result["wheels"][0]["url"] == "https://example.com/blobs/4d19"


def test_missing_size_is_none() -> None:
    doc = _lock([_package("demo", wheels=[_wheel(url=_wheel_url("demo-1.0.0-py3-none-any.whl"))])])
    result = choose(doc, "x86_64")
    assert result["wheels"][0]["size"] is None
    assert result["wheels"][0]["sha256"] == SHA


def test_vcs_source_refused_as_git() -> None:
    doc = _lock(
        [
            _package(
                "demo",
                version=None,
                vcs={
                    "type": "git",
                    "url": "https://example.com/demo.git",
                    "commit-id": "a" * 40,
                },
            )
        ]
    )
    assert choose(doc, "x86_64") == {
        "wheels": [],
        "refused": [{"name": "demo", "version": None, "reason": "git"}],
    }


def test_local_sources_refused_as_local() -> None:
    doc = _lock(
        [
            _package("adir", directory={"path": "../adir"}),
            _package("awheel", wheels=[_wheel(path="awheel-1.0.0-py3-none-any.whl")]),
            _package(
                "aarchive",
                archive={
                    "path": "aarchive-1.0.0-py3-none-any.whl",
                    "hashes": {"sha256": SHA},
                },
            ),
            _package(
                "asdist",
                sdist={"path": "asdist-1.0.0.tar.gz", "hashes": {"sha256": SHA}},
            ),
        ]
    )
    assert choose(doc, "x86_64") == {
        "wheels": [],
        "refused": [
            {"name": "aarchive", "version": "1.0.0", "reason": "local"},
            {"name": "adir", "version": "1.0.0", "reason": "local"},
            {"name": "asdist", "version": "1.0.0", "reason": "local"},
            {"name": "awheel", "version": "1.0.0", "reason": "local"},
        ],
    }


def test_sdist_only_and_non_wheel_archive_refused_as_no_wheel() -> None:
    doc = _lock(
        [
            _package(
                "asdist",
                sdist={"url": _wheel_url("asdist-1.0.0.tar.gz"), "hashes": {"sha256": SHA}},
            ),
            _package(
                "aarchive",
                archive={
                    "url": _wheel_url("aarchive-1.0.0.tar.gz"),
                    "hashes": {"sha256": SHA},
                },
            ),
            _package(
                "asubdir",
                archive={
                    "url": _wheel_url("asubdir-1.0.0-py3-none-any.whl"),
                    "subdirectory": "src",
                    "hashes": {"sha256": SHA},
                },
            ),
            _package(
                "awrongname",
                archive={
                    "url": _wheel_url("other-1.0.0-py3-none-any.whl"),
                    "hashes": {"sha256": SHA},
                },
            ),
        ]
    )
    assert choose(doc, "x86_64") == {
        "wheels": [],
        "refused": [
            {"name": "aarchive", "version": "1.0.0", "reason": "no_wheel"},
            {"name": "asdist", "version": "1.0.0", "reason": "no_wheel"},
            {"name": "asubdir", "version": "1.0.0", "reason": "no_wheel"},
            {"name": "awrongname", "version": "1.0.0", "reason": "no_wheel"},
        ],
    }


def test_wheel_without_sha256_refused_as_no_hash() -> None:
    other_hash = {"sha512": "9" * 128}
    doc = _lock(
        [
            _package(
                "wheeledh",
                wheels=[
                    _wheel(
                        url=_wheel_url("wheeledh-1.0.0-py3-none-any.whl"),
                        hashes=other_hash,
                    )
                ],
            ),
            _package(
                "archivedh",
                archive={
                    "url": _wheel_url("archivedh-1.0.0-py3-none-any.whl"),
                    "hashes": other_hash,
                },
            ),
        ]
    )
    assert choose(doc, "x86_64") == {
        "wheels": [],
        "refused": [
            {"name": "archivedh", "version": "1.0.0", "reason": "no_hash"},
            {"name": "wheeledh", "version": "1.0.0", "reason": "no_hash"},
        ],
    }


@pytest.mark.parametrize(
    "marker",
    [
        "platform_release >= '5.0'",
        "sys_platform == 'linux' and platform_version != ''",
        "sys_platform == 'linux' or platform_release == 'x'",
    ],
)
def test_marker_using_unknown_platform_value_refused(marker: str) -> None:
    doc = _lock(
        [
            _package(
                "demo",
                marker=marker,
                wheels=[_wheel(url=_wheel_url("demo-1.0.0-py3-none-any.whl"))],
            )
        ]
    )
    assert choose(doc, "x86_64") == {
        "wheels": [],
        "refused": [{"name": "demo", "version": "1.0.0", "reason": "marker"}],
    }


def test_marker_literal_mentioning_unknown_variable_is_evaluated() -> None:
    doc = _lock(
        [
            _package(
                "demo",
                marker="sys_platform == 'platform_release'",
                wheels=[_wheel(url=_wheel_url("demo-1.0.0-py3-none-any.whl"))],
            )
        ]
    )
    assert choose(doc, "x86_64") == {"wheels": [], "refused": []}


def test_marker_false_for_target_is_skipped() -> None:
    doc = _lock(
        [
            _package(
                "demo",
                marker="sys_platform == 'win32'",
                wheels=[_wheel(url=_wheel_url("demo-1.0.0-py3-none-any.whl"))],
            )
        ]
    )
    assert choose(doc, "x86_64") == {"wheels": [], "refused": []}


def test_marker_true_for_target_is_chosen() -> None:
    doc = _lock(
        [
            _package(
                "demo",
                marker="sys_platform == 'linux'",
                wheels=[_wheel(url=_wheel_url("demo-1.0.0-py3-none-any.whl"), size=3)],
            )
        ]
    )
    result = choose(doc, "x86_64")
    assert result["refused"] == []
    assert result["wheels"][0]["filename"] == "demo-1.0.0-py3-none-any.whl"


def test_ambiguous_package_refused_once() -> None:
    doc = _lock(
        [
            _package(
                "dup",
                "1.0.0",
                wheels=[_wheel(url=_wheel_url("dup-1.0.0-py3-none-any.whl"))],
            ),
            _package(
                "dup",
                "2.0.0",
                wheels=[_wheel(url=_wheel_url("dup-2.0.0-py3-none-any.whl"))],
            ),
        ]
    )
    assert choose(doc, "x86_64") == {
        "wheels": [],
        "refused": [{"name": "dup", "version": None, "reason": "ambiguous"}],
    }


def test_marker_false_duplicate_is_not_ambiguous() -> None:
    doc = _lock(
        [
            _package(
                "dup",
                "1.0.0",
                marker="sys_platform == 'win32'",
                wheels=[_wheel(url=_wheel_url("dup-1.0.0-py3-none-any.whl"))],
            ),
            _package(
                "dup",
                "2.0.0",
                wheels=[_wheel(url=_wheel_url("dup-2.0.0-py3-none-any.whl"))],
            ),
        ]
    )
    result = choose(doc, "x86_64")
    assert result["refused"] == []
    assert [entry["version"] for entry in result["wheels"]] == ["2.0.0"]


def test_reports_every_refusal_in_one_call() -> None:
    doc = _lock(
        [
            _package(
                "zgit",
                version=None,
                vcs={
                    "type": "git",
                    "url": "https://example.com/zgit.git",
                    "commit-id": "b" * 40,
                },
            ),
            _package(
                "mown",
                wheels=[
                    _wheel(
                        url=_wheel_url("mown-1.0.0-cp314-cp314-manylinux_2_36_x86_64.whl"),
                        size=1,
                    )
                ],
            ),
            _package("alocal", directory={"path": "../alocal"}),
            _package(
                "bhash",
                wheels=[
                    _wheel(
                        url=_wheel_url("bhash-1.0.0-py3-none-any.whl"),
                        hashes={"sha512": "2" * 128},
                    )
                ],
            ),
            _package(
                "cmark",
                marker="platform_release != ''",
                wheels=[_wheel(url=_wheel_url("cmark-1.0.0-py3-none-any.whl"))],
            ),
            _package(
                "anowheel",
                sdist={
                    "url": _wheel_url("anowheel-1.0.0.tar.gz"),
                    "hashes": {"sha256": SHA},
                },
            ),
        ]
    )
    result = choose(doc, "x86_64")
    assert result["wheels"] == [
        {
            "name": "mown",
            "version": "1.0.0",
            "filename": "mown-1.0.0-cp314-cp314-manylinux_2_36_x86_64.whl",
            "url": _wheel_url("mown-1.0.0-cp314-cp314-manylinux_2_36_x86_64.whl"),
            "sha256": SHA,
            "size": 1,
        }
    ]
    assert result["refused"] == [
        {"name": "alocal", "version": "1.0.0", "reason": "local"},
        {"name": "anowheel", "version": "1.0.0", "reason": "no_wheel"},
        {"name": "bhash", "version": "1.0.0", "reason": "no_hash"},
        {"name": "cmark", "version": "1.0.0", "reason": "marker"},
        {"name": "zgit", "version": None, "reason": "git"},
    ]


def test_results_sorted_by_name() -> None:
    doc = _lock(
        [
            _package("zeta", wheels=[_wheel(url=_wheel_url("zeta-1.0.0-py3-none-any.whl"))]),
            _package("alpha", wheels=[_wheel(url=_wheel_url("alpha-1.0.0-py3-none-any.whl"))]),
        ]
    )
    result = choose(doc, "x86_64")
    assert [entry["name"] for entry in result["wheels"]] == ["alpha", "zeta"]


def test_refusals_sorted_by_name_then_version() -> None:
    doc = _lock(
        [
            _package(
                "demo",
                "1.10.0",
                marker="platform_release == 'x'",
                wheels=[_wheel(url=_wheel_url("demo-1.10.0-py3-none-any.whl"))],
            ),
            _package(
                "demo",
                "1.9.0",
                marker="platform_release == 'x'",
                wheels=[_wheel(url=_wheel_url("demo-1.9.0-py3-none-any.whl"))],
            ),
        ]
    )
    result = choose(doc, "x86_64")
    assert [(entry["name"], entry["version"]) for entry in result["refused"]] == [
        ("demo", "1.9.0"),
        ("demo", "1.10.0"),
    ]


def test_lock_requires_python_excluding_target() -> None:
    doc = _lock(
        [_package("demo", wheels=[_wheel(url=_wheel_url("demo-1.0.0-py3-none-any.whl"))])],
        requires_python=">=3.15",
    )
    with pytest.raises(ChoiceError) as exc:
        choose(doc, "x86_64")
    assert exc.value.reason == "requires_python"
    assert isinstance(exc.value, ValueError)


def test_lock_requires_python_including_target() -> None:
    doc = _lock(
        [
            _package(
                "demo",
                wheels=[_wheel(url=_wheel_url("demo-1.0.0-py3-none-any.whl"), size=1)],
            )
        ],
        requires_python=">=3.14",
    )
    result = choose(doc, "x86_64")
    assert len(result["wheels"]) == 1


def test_malformed_lock_is_unreadable() -> None:
    with pytest.raises(ChoiceError) as exc:
        choose({"lock-version": "1.0", "created-by": "uv"}, "x86_64")
    assert exc.value.reason == "lock_unreadable"


def test_unreadable_lock_hides_document_content() -> None:
    canary = "canary9f2b7c"
    doc = _lock(
        [
            _package(
                "demo",
                wheels=[
                    _wheel(
                        url=f"https://example.com/{canary}_bad-1.0.0-py3-none-any.whl",
                    )
                ],
            )
        ]
    )
    with pytest.raises(ChoiceError) as exc:
        choose(doc, "x86_64")
    assert exc.value.reason == "lock_unreadable"
    assert canary not in str(exc.value)
    assert canary not in repr(exc.value)
    assert exc.value.__cause__ is None


def test_unknown_machine_raises_value_error() -> None:
    with pytest.raises(ValueError):
        choose(_lock([]), "riscv64")
