import json
import logging
import os
import socketserver
from collections.abc import Generator
from pathlib import Path

import pytest
from sharding import group_durations, load_durations, parse_shard, select

# `BaseServer.shutdown()` returns at the serving loop's next look at its flag, every half a
# second by default. Most tests stop a server or two, so they would wait for that longer
# than for anything else.
socketserver.BaseServer.serve_forever.__defaults__ = (0.02,)

SHARD = pytest.StashKey[tuple[int, int] | None]()


class DurationRecorder:
    """Writes each group's seconds to `path`, for `test_durations.json` (tests/sharding.py).

    A test's seconds are its setup, call and teardown, so a class's `setUpClass` counts in
    its first test. Under pytest-xdist the controller receives every worker's reports, so
    only the controller registers this plugin.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.durations: dict[str, float] = {}

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.durations[report.nodeid] = self.durations.get(report.nodeid, 0.0) + report.duration

    def pytest_sessionfinish(self) -> None:
        grouped = group_durations(self.durations)
        self.path.write_text(json.dumps(grouped, indent=1) + "\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def restore_nest_logging() -> Generator[None]:
    """Undoes `configure_logging` after a test that runs a command in this process.

    It keeps Nest's records from the root logger, where later tests look for them."""
    nest, signal = logging.getLogger("nest"), logging.getLogger("nest.signal")
    levels, handlers, propagate = (nest.level, signal.level), nest.handlers[:], nest.propagate
    yield
    nest.setLevel(levels[0])
    signal.setLevel(levels[1])
    nest.handlers[:], nest.propagate = handlers, propagate


def pytest_configure(config: pytest.Config) -> None:
    try:
        config.stash[SHARD] = parse_shard(os.environ.get("NEST_TEST_SHARD", ""))
    except ValueError as error:
        raise pytest.UsageError(str(error)) from None
    output = os.environ.get("NEST_TEST_DURATIONS_OUT")
    if output and not hasattr(config, "workerinput"):
        config.pluginmanager.register(DurationRecorder(Path(output)), "nest-durations")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard = config.stash[SHARD]
    if shard is None:
        return
    keep = select([item.nodeid for item in items], *shard, load_durations())
    selected = [item for item, kept in zip(items, keep, strict=True) if kept]
    deselected = [item for item, kept in zip(items, keep, strict=True) if not kept]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected
