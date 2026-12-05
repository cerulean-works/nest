import os

import pytest
from sharding import parse_shard, select

SHARD = pytest.StashKey[tuple[int, int] | None]()


def pytest_configure(config: pytest.Config) -> None:
    try:
        config.stash[SHARD] = parse_shard(os.environ.get("NEST_TEST_SHARD", ""))
    except ValueError as error:
        raise pytest.UsageError(str(error)) from None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard = config.stash[SHARD]
    if shard is None:
        return
    keep = select([item.nodeid for item in items], *shard)
    selected = [item for item, kept in zip(items, keep, strict=True) if kept]
    deselected = [item for item, kept in zip(items, keep, strict=True) if not kept]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected
