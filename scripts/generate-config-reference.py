"""Regenerates the configuration file reference in docs/source/controller-config-file.md.

The reference tables are generated from the schema in `nest.config_file`. Run
`uv run python scripts/generate-config-reference.py` after changing the schema;
`--check` exits 1 when the page is out of date (tests/test_config_file.py runs the
same check in CI).
"""

import argparse
import sys
from pathlib import Path

from nest.config_file import render_reference

PAGE = Path(__file__).resolve().parents[1] / "docs" / "source" / "controller-config-file.md"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="Fail if the page is stale")
    args = parser.parse_args()
    current = PAGE.read_text(encoding="utf-8")
    expected = render_reference(current)
    if args.check:
        if current != expected:
            print(f"{PAGE} is stale; run scripts/generate-config-reference.py", file=sys.stderr)
            return 1
        return 0
    PAGE.write_text(expected, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
