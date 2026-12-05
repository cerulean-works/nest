"""Splits the collected tests into disjoint shards for parallel CI jobs.

`NEST_TEST_SHARD=<index>/<count>` (1-based, for example `2/3`) keeps only that shard's
tests; unset, every test runs. Tests are grouped by unittest class, or by module for
plain test functions, so a class's `setUpClass` fixtures run in one shard only. Groups
are assigned largest first to the shard with the fewest tests so far, which is
deterministic: every pytest-xdist worker and every CI job computes the same split.
"""

from collections.abc import Iterable, Sequence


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
    parts = nodeid.split("::")
    if len(parts) > 2:
        return "::".join(parts[:2])
    return parts[0]


def assign_shards(nodeids: Iterable[str], count: int) -> dict[str, int]:
    """Maps each group key to a 0-based shard so shard sizes stay balanced."""
    sizes: dict[str, int] = {}
    for nodeid in nodeids:
        key = group_key(nodeid)
        sizes[key] = sizes.get(key, 0) + 1
    loads = [0] * count
    assignment: dict[str, int] = {}
    for key, size in sorted(sizes.items(), key=lambda item: (-item[1], item[0])):
        shard = min(range(count), key=lambda s: (loads[s], s))
        assignment[key] = shard
        loads[shard] += size
    return assignment


def select(nodeids: Sequence[str], index: int, count: int) -> list[bool]:
    """Whether each node ID belongs to the 1-based shard `index` of `count`."""
    assignment = assign_shards(nodeids, count)
    return [assignment[group_key(nodeid)] == index - 1 for nodeid in nodeids]
