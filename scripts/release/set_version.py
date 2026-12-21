"""
Moves the docs' release pins from one version to the next.

The Release workflow's `prepare` (`.github/workflows/release.yml`) runs this after
`uv version` has set the new version in `pyproject.toml` and `uv.lock`, and pushes the
result as the branch `release-prep/v<version>`; a maintainer opens the release pull request
from it. Run it by hand the same way:

    uv version 0.1.0a7
    python scripts/release/set_version.py 0.1.0a6 0.1.0a7

It rewrites only the phrases that name the *current* release, listed in `PINS`, so a
historical mention such as "From `v0.1.0a5` on, the hosted profile is the default"
stays as written. It also starts the release notes: `docs/release-notes/unreleased.md`,
if there is one, becomes `v<new>.md`. Anything else the release needs (the notes'
gates and status, the README's Early Access paragraph) is added to the release pull
request before it is merged; its docs tests fail until it is. That includes, once,
the first release on PyPI: the docs install `v0.1.0a5` from Git, which this script
does not rewrite (docs/source/releasing.md, "The Release workflow").
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALLATION = ROOT / "docs" / "source" / "installation.md"
NOTES = ROOT / "docs" / "release-notes"


def pins(old: str, new: str) -> list[tuple[str, str]]:
    """The phrases of every user-facing page that name the current release."""
    return [
        (f"cerulean-nest=={old}", f"cerulean-nest=={new}"),
        (f"release `v{old}`", f"release `v{new}`"),
        (f"package version `{old}`", f"package version `{new}`"),
        (f"`v{old}` is listed", f"`v{new}` is listed"),
        # examples/hosted_remote.py, in comments and its docstring.
        (f"release v{old}", f"release v{new}"),
        (f"once v{old} is listed", f"once v{new} is listed"),
    ]


def installation_pins(old: str, new: str) -> list[tuple[str, str]]:
    """The Install page's example `uv.lock` entries and `uv lock` output."""
    return [
        (f'version = "{old}"', f'version = "{new}"'),
        (f"v{old} (", f"v{new} ("),
        (f"(`{old}` in the example)", f"(`{new}` in the example)"),
    ]


def pages() -> list[Path]:
    return [
        ROOT / "README.md",
        *sorted((ROOT / "docs" / "source").rglob("*.md")),
        *sorted((ROOT / "examples").glob("*.py")),
    ]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: set_version.py <old version> <new version>", file=sys.stderr)
        return 2
    old, new = argv
    if old == new:
        return 0
    for page in pages():
        text = page.read_text()
        updated = text
        rules = pins(old, new) + (installation_pins(old, new) if page == INSTALLATION else [])
        for before, after in rules:
            updated = updated.replace(before, after)
        if updated != text:
            page.write_text(updated)
            print(f"{page.relative_to(ROOT)}: {old} -> {new}")
    unreleased, notes = NOTES / "unreleased.md", NOTES / f"v{new}.md"
    if unreleased.exists() and not notes.exists():
        unreleased.rename(notes)
        print(f"{unreleased.relative_to(ROOT)} -> {notes.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
