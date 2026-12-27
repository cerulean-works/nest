"""What a caller sees of a run's packages (#435): the messages, their limits and texts."""

import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import FunctionType, SimpleNamespace
from typing import Any, cast

import pytest
from test_environment_builds import _status_class_without

from nest import package_status
from nest.db.packages import EnvironmentSelection
from nest.package_status import (
    MAX_SHOWN_NAMES,
    REBUILD_NOTICE_METADATA,
    EnvironmentRebuildWarning,
    active_downloads,
    download_text,
    in_time,
    notice_text,
    read_notice,
    rebuild_notice,
    shortened,
    valid_names,
    warn_rebuild,
)
from nest.proto import execution_pb2
from nest.wheel_selection import Refusal

ENV = "e" * 64
START = "This environment works, but it can't be rebuilt on this Platform: "
WHO = " Only the run's submitter and the Project's Owners and Admins can see "
BAD_NAMES = [
    "",
    "Upper",
    "a--b",
    "-a",
    "a-",
    "a\n",
    "a\x1b[31m",
    "a\x00",
    "a\u202eb",
    "é",
    "a b",
    "a" * 201,
]


def selection(*names: str, result: str = "refused") -> EnvironmentSelection:
    return EnvironmentSelection(ENV, result, tuple(Refusal(n, "1", "no_wheel") for n in names))


def notice(*names: str, packages: int | None = None) -> execution_pb2.RebuildNotice:
    count = len(names) if packages is None else packages
    return execution_pb2.RebuildNotice(environment_id=ENV, packages=count, names=names)


@pytest.mark.parametrize(
    "found", [None, selection(result="unknown"), selection(result="supported")]
)
@pytest.mark.parametrize("names", [False, True])
def test_only_a_refused_environment_has_a_notice(found, names):
    assert rebuild_notice(found, names=names) is None


def test_names_are_left_out_unless_the_caller_asks():
    found = selection("inner", "demo", "demo")
    assert rebuild_notice(found) == notice(packages=2)
    assert rebuild_notice(found, names=True) == notice("demo", "inner")


@pytest.mark.parametrize("bad", BAD_NAMES)
def test_a_name_that_is_no_package_name_goes_nowhere(bad):
    assert valid_names(["demo", bad]) == ["demo"]
    message = rebuild_notice(selection("demo", bad), names=True)
    assert message is not None and list(message.names) == ["demo"]
    assert message.packages == 2
    assert notice_text(notice("demo", bad)) == START + "demo and 1 more have no usable wheel."


def test_a_shortened_notice_keeps_the_total_and_fits_in_metadata():
    many = notice(*(f"p{i:03}" for i in range(500)))
    short = shortened(many)
    assert list(short.names) == list(many.names)[:MAX_SHOWN_NAMES]
    assert (short.packages, short.environment_id) == (500, ENV)
    long = shortened(notice(*(f"{i:03}" + "a" * 197 for i in range(500))))
    assert 0 < len(long.names) < MAX_SHOWN_NAMES
    assert long.ByteSize() < 2400
    assert shortened(notice("demo")) == notice("demo")


def test_the_notice_is_read_from_metadata():
    sent = notice("demo").SerializeToString()
    other = ("nest-execution-id", "x")
    assert read_notice([other, (REBUILD_NOTICE_METADATA, sent)]) == notice("demo")


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        [],
        [("nest-execution-id", "x")],
        [(REBUILD_NOTICE_METADATA, b"")],
        [(REBUILD_NOTICE_METADATA, b"\xff\xff")],
        [(REBUILD_NOTICE_METADATA, "text")],
        [(REBUILD_NOTICE_METADATA, notice(packages=-1).SerializeToString())],
        [(REBUILD_NOTICE_METADATA, notice(*["a" * 100] * 100).SerializeToString())],
    ],
)
def test_anything_else_in_metadata_is_no_notice(metadata):
    assert read_notice(metadata) is None


@pytest.mark.parametrize(
    ("message", "options", "text"),
    [
        (notice("demo"), {}, "demo has no usable wheel."),
        (notice("demo", "inner"), {}, "demo, inner have no usable wheel."),
        (notice(packages=1), {}, "1 package has no usable wheel." + WHO + "its name."),
        (notice(packages=3), {}, "3 packages have no usable wheel." + WHO + "their names."),
        (notice("a", "b", packages=5), {}, "a, b and 3 more have no usable wheel."),
        (notice("a", "b", "c"), {"limit": 1}, "a and 2 more have no usable wheel."),
        (notice("a", "b"), {"limit": 2, "execution_id": "x1"}, "a, b have no usable wheel."),
        (
            notice("a", "b"),
            {"limit": 1, "execution_id": "x1"},
            "a and 1 more have no usable wheel. `nest execution status x1` shows all names.",
        ),
    ],
)
def test_the_text(message, options, text):
    assert notice_text(message, **options) == START + text


@pytest.mark.parametrize(
    ("fields", "text"),
    [
        ({}, "Waiting to download packages"),
        ({"phase": "waiting", "files": 4, "bytes": 9}, "Waiting to download packages"),
        ({"phase": "downloading"}, "Waiting to download packages"),
        (
            {"files": 4, "bytes": 1_200_000_000, "bytes_done": 312_000_000},
            "Downloading packages (312 MB of 1.2 GB)",
        ),
        ({"files": 4, "bytes": 5_000}, "Downloading packages (0 kB of 5 kB)"),
        (
            {"files": 1, "bytes": 1_000_000_000, "bytes_done": 999_499_999},
            "Downloading packages (999 MB of 1.0 GB)",
        ),
        ({"files": 40, "files_done": 12}, "Downloading packages (12 of 40 files)"),
        ({"phase": "checking", "files": 0}, "Downloading packages (0 of 0 files)"),
        # From a newer Controller.
        ({"phase": "paused", "files": 4, "bytes": 9, "bytes_done": 3}, "Preparing packages"),
    ],
)
def test_the_progress_text(fields, text):
    values: dict[str, Any] = {"phase": "downloading", **fields}
    message = execution_pb2.PackageDownload(**values)
    assert download_text(message) == text


def test_without_a_store_or_a_waiting_run_nothing_is_read():
    class Admission:
        profile = SimpleNamespace(wheel_store=None)

        @property
        def registry(self):
            raise AssertionError("read")

    waiting = SimpleNamespace(id=1, status="submitting", sbatch_fence="armed")
    admission: Any = Admission()
    assert active_downloads(admission, [cast(Any, waiting)], project_id=None) == {}
    admission.profile = SimpleNamespace(wheel_store="/store")
    others = [
        SimpleNamespace(id=1, status=status, sbatch_fence=fence)
        for status, fence in (("submitting", "passed"), ("submitting", None), ("failed", "armed"))
    ]
    assert active_downloads(admission, cast(Any, others), project_id=None) == {}


# The time limit of a call's notice --------------------------------------------------


def test_a_read_has_a_limited_time_and_reads_that_hang_a_limited_number():
    assert in_time(lambda: 1) == 1
    assert in_time(lambda: None) is None
    assert in_time(lambda: 1 // 0) is None
    hang = threading.Event()
    started = time.monotonic()
    try:
        for _ in range(4):
            # Ends by itself, so that a lost limit fails here and doesn't hang.
            assert in_time(lambda: hang.wait(6), 0.05) is None
        # Every place is taken: not even started, and still in time.
        assert in_time(lambda: 1, 0.05) is None
        assert time.monotonic() - started < 5
    finally:
        hang.set()
    assert in_time(lambda: 1) == 1  # The places are given back.


def test_without_a_thread_there_is_no_notice(monkeypatch):
    def full(thread):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", full)
        for _ in range(5):
            assert in_time(lambda: 1, 0.05) is None
    assert in_time(lambda: 1) == 1


# The SDK's warning -------------------------------------------------------------------


def _notice(environment: object) -> execution_pb2.RebuildNotice:
    return execution_pb2.RebuildNotice(environment_id=str(environment), packages=1, names=["demo"])


@pytest.fixture
def none_warned(monkeypatch):
    monkeypatch.setattr(package_status, "_warned", type(package_status._warned)())


def test_the_sdk_remembers_the_last_thousand_environments(none_warned):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        warn_rebuild(None, None)
        for environment in [*range(1001), *range(1, 1001), 0]:
            warn_rebuild(_notice(environment), None)
    # The first one was forgotten for the 1,001st, so it warns again.
    assert [w.category for w in caught] == [EnvironmentRebuildWarning] * 1002
    assert len(package_status._warned) == 1000


def test_threads_warn_once_together(none_warned):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with ThreadPoolExecutor(16) as pool:
            list(pool.map(lambda i: warn_rebuild(_notice(i % 5), None), range(500)))
    assert len(caught) == 5


def test_a_filter_that_raises_costs_no_result(none_warned, caplog):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warn_rebuild(_notice("e"), None)
    assert "can't be rebuilt on this Platform: demo has no usable wheel." in caplog.text


def test_a_warning_that_cant_be_shown_costs_no_result(none_warned, caplog, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("closed")

    with warnings.catch_warnings():
        warnings.simplefilter("always")
        monkeypatch.setattr(warnings, "showwarning", broken)
        warn_rebuild(_notice("e"), None)
    assert "can't be rebuilt on this Platform: demo has no usable wheel." in caplog.text
    assert "OSError: closed" in caplog.text


def test_the_warning_points_at_a_caller_beside_the_package(none_warned):
    caller = f"{Path(package_status.__file__).parent}_project/train.py"
    code = compile("warn_rebuild(notice, None)", caller, "exec")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        FunctionType(code, {"warn_rebuild": warn_rebuild, "notice": _notice("e")})()
    assert [w.filename for w in caught] == [caller]


def test_an_older_sdk_and_an_older_controller_leave_the_new_fields_alone():
    fields = execution_pb2.ExecutionStatus
    assert fields.PACKAGE_DOWNLOAD_FIELD_NUMBER == 29
    assert fields.REBUILD_NOTICE_FIELD_NUMBER == 30
    new = fields(
        execution_id="f" * 32,
        package_download=execution_pb2.PackageDownload(phase="waiting"),
        rebuild_notice=_notice("e"),
    )
    older = _status_class_without("package_download", "rebuild_notice")
    old = older.FromString(new.SerializeToString())
    assert old.execution_id == new.execution_id
    assert fields.FromString(old.SerializeToString()) == new
    answer = fields.FromString(older(execution_id="f" * 32).SerializeToString())
    assert not answer.HasField("package_download") and not answer.HasField("rebuild_notice")
