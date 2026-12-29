"""Splits the collected tests into disjoint shards for parallel CI jobs.

`NEST_TEST_SHARD=<index>/<count>` (1-based, for example `2/3`) keeps only that shard's
tests; unset, every test runs. Tests are grouped by unittest class, or by module for
plain test functions, so a class's `setUpClass` fixtures run in one shard only.

Groups are weighted by their measured duration in `test_durations.json`, which CI
records on every run (`NEST_TEST_DURATIONS_OUT`). A group the file does not list yet
weighs its test count times the median measured per-test duration. Groups are then
assigned heaviest first to the lightest shard so far, which is deterministic: every
pytest-xdist worker and every CI job computes the same split.
"""

import json
import statistics
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

DURATIONS_FILE = Path(__file__).with_name("test_durations.json")


def parse_shard(value: str) -> tuple[int, int] | None:
    """Returns (index, count) from `<index>/<count>`, or None when value is empty."""
    value = value.strip()
    if not value:
        return None
    index_text, separator, count_text = value.partition("/")
    try:
        if not separator:
            raise ValueError
        index, count = int(index_text), int(count_text)
    except ValueError:
        raise ValueError(f"NEST_TEST_SHARD must be <index>/<count>, got {value!r}") from None
    if count < 1 or not 1 <= index <= count:
        raise ValueError(f"NEST_TEST_SHARD index must be within 1..count, got {value!r}")
    return index, count


def group_key(nodeid: str) -> str:
    """The module and, if any, the class of a test node ID."""
    # A parameter's own text may have a `::`, such as an IPv6 address.
    parts = nodeid.partition("[")[0].split("::")
    if len(parts) > 2:
        return "::".join(parts[:2])
    return parts[0]


def load_durations(path: Path = DURATIONS_FILE) -> dict[str, float]:
    """The recorded seconds of each group, or nothing when the file is absent."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return {str(key): float(value) for key, value in data.items()}


def group_durations(durations: Mapping[str, float]) -> dict[str, float]:
    """Sums the seconds of test node IDs by group, rounded for a stable file."""
    totals: dict[str, float] = {}
    for nodeid, seconds in durations.items():
        key = group_key(nodeid)
        totals[key] = totals.get(key, 0.0) + seconds
    return {key: round(totals[key], 2) for key in sorted(totals)}


def assign_shards(
    nodeids: Iterable[str], count: int, durations: Mapping[str, float] | None = None
) -> dict[str, int]:
    """Maps each group key to a 0-based shard so shard durations stay balanced."""
    sizes: dict[str, int] = {}
    for nodeid in nodeids:
        key = group_key(nodeid)
        sizes[key] = sizes.get(key, 0) + 1
    durations = durations or {}
    measured = [durations[key] / size for key, size in sizes.items() if key in durations]
    per_test = statistics.median(measured) if measured else 1.0
    weights = {key: durations.get(key, size * per_test) for key, size in sizes.items()}
    loads = [0.0] * count
    assignment: dict[str, int] = {}
    for key, weight in sorted(weights.items(), key=lambda item: (-item[1], item[0])):
        shard = min(range(count), key=lambda s: (loads[s], s))
        assignment[key] = shard
        loads[shard] += weight
    return assignment


def select(
    nodeids: Sequence[str],
    index: int,
    count: int,
    durations: Mapping[str, float] | None = None,
) -> list[bool]:
    """Whether each node ID belongs to the 1-based shard `index` of `count`."""
    assignment = assign_shards(nodeids, count, durations)
    return [assignment[group_key(nodeid)] == index - 1 for nodeid in nodeids]
