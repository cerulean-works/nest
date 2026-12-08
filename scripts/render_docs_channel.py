"""Render the deployment-specific parts of the docs for one docs channel.

The committed `docs/source` is the Release text: the `release` branch and `v*` tags
build it unchanged. The `main` docs build (`/nest/main/`, for the Main deployment)
runs this script through doc-builder's `pre_command` before building:

    python nest/scripts/render_docs_channel.py main nest/docs/source

It edits that checkout of `docs/source` in place:

- every `<!-- channel:NAME -->` ... `<!-- /channel:NAME -->` block of
  `quickstart.md` is replaced by `docs/channels/main/quickstart/NAME.md`;
- `docs/channels/main/main-deployment.md` is added as a page, and listed in
  `_toctree.yml` after the hosted-connection page.

`check-release` verifies the committed Release text instead: no Main address in the
Quickstart, no Main-only page, and a Main replacement for every block. The tests run
it, and the main render checks its own output, so Main settings cannot reach the
Release docs, and a block cannot silently keep its Release text on Main.

Standard library only: it runs in doc-builder's build environment.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

CHANNELS = Path(__file__).resolve().parents[1] / "docs" / "channels"
MAIN = CHANNELS / "main"

PAGE = "quickstart.md"
MAIN_PAGE = "main-deployment"
TOCTREE = "_toctree.yml"
TOCTREE_ANCHOR = (
    "      - local: hosted-connection\n        title: Connect to Cerulean-hosted Nest\n"
)
TOCTREE_ENTRY = f"      - local: {MAIN_PAGE}\n        title: Main development deployment\n"

MAIN_MARKERS = ("main.nest.cerulean.works", "grpc.main.nest.cerulean.works")
"""Strings only the Main docs may contain on user-facing pages."""

BLOCK = re.compile(
    r"(?P<open><!-- channel:(?P<name>[a-z0-9-]+) -->\n)(?P<body>.*?)(?P<close><!-- /channel:(?P=name) -->)",
    re.DOTALL,
)


class ChannelError(RuntimeError):
    """The docs do not match what the channel expects; nothing is half-rendered."""


def blocks(text: str) -> list[str]:
    """The block names of a page, in order. Unbalanced or repeated markers fail."""
    names = [m.group("name") for m in BLOCK.finditer(text)]
    opened = re.findall(r"<!-- channel:([a-z0-9-]+) -->", text)
    closed = re.findall(r"<!-- /channel:([a-z0-9-]+) -->", text)
    if names != opened or names != closed:
        raise ChannelError(f"{PAGE}: unbalanced channel markers {opened} / {closed}")
    if len(set(names)) != len(names):
        raise ChannelError(f"{PAGE}: a channel block is repeated: {names}")
    return names


def main_replacements() -> dict[str, str]:
    return {p.stem: p.read_text() for p in sorted((MAIN / "quickstart").glob("*.md"))}


def check_names(names: list[str], replacements: dict[str, str]) -> None:
    missing = sorted(set(names) - set(replacements))
    unused = sorted(set(replacements) - set(names))
    if missing or unused:
        raise ChannelError(
            f"{PAGE} blocks and docs/channels/main/quickstart differ: "
            f"no Main text for {missing}, no block for {unused}"
        )


def check_release(docs: Path) -> None:
    """Fails unless `docs` is the committed Release text, ready for a main render."""
    text = (docs / PAGE).read_text()
    check_names(blocks(text), main_replacements())
    for marker in MAIN_MARKERS:
        if marker in text:
            raise ChannelError(f"{PAGE} names {marker}: Main settings belong in docs/channels/main")
    if (docs / f"{MAIN_PAGE}.md").exists():
        raise ChannelError(f"{MAIN_PAGE}.md is in docs/source: it is a Main-only page")
    toctree = (docs / TOCTREE).read_text()
    if f"local: {MAIN_PAGE}\n" in toctree:
        raise ChannelError(f"{TOCTREE} lists {MAIN_PAGE}: only the main build adds it")
    if toctree.count(TOCTREE_ANCHOR) != 1:
        raise ChannelError(f"{TOCTREE}: the hosted-connection entry to insert after is missing")


def render_main(docs: Path) -> None:
    """Renders the Main channel into `docs` in place, after checking everything first."""
    check_release(docs)
    replacements = main_replacements()

    def replace(match: re.Match[str]) -> str:
        body = replacements[match.group("name")].strip()
        return f"{match.group('open')}\n{body}\n\n{match.group('close')}"

    page = BLOCK.sub(replace, (docs / PAGE).read_text())
    toctree = (docs / TOCTREE).read_text().replace(TOCTREE_ANCHOR, TOCTREE_ANCHOR + TOCTREE_ENTRY)

    for marker in MAIN_MARKERS:
        if marker not in page:
            raise ChannelError(f"rendered {PAGE} lacks {marker}")

    (docs / PAGE).write_text(page)
    (docs / TOCTREE).write_text(toctree)
    shutil.copyfile(MAIN / f"{MAIN_PAGE}.md", docs / f"{MAIN_PAGE}.md")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=("main", "check-release"))
    parser.add_argument("docs", type=Path, help="the docs/source directory")
    args = parser.parse_args(argv)
    try:
        if args.action == "main":
            render_main(args.docs)
            print(f"Rendered the Main docs channel into {args.docs}")
        else:
            check_release(args.docs)
            print(f"{args.docs} is the Release text")
    except ChannelError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
