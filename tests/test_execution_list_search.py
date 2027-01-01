"""The run search filters of `list_executions` and `nest execution list`:
`ListExecutionsRequest.query`, `slurm_job_id`, `name`, `partition` and `submitter`
(#491), and the recorded `gpu_type` and `environment_digest` filters (#609).

A Controller without run search ignores the five fields and answers with every run,
so the SDK sends one only after `GetCapabilities` lists `execution_search`, on the
listing's own channel and metadata, and a listing that uses none makes no
`GetCapabilities` call. A Controller from #491 lists `execution_search` but still
ignores fields 11 and 12, so `gpu_type` and `environment_digest` are sent only to
one that also lists `execution_search_gpu_environment`. Served by a scripted
in-process Controller.
"""

import json
import os
import tempfile
import time
from concurrent import futures
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import grpc
import pytest

from nest import cli
from nest.errors import UnsupportedFeatureError
from nest.execution import list_executions
from nest.execution_search import GPU_ENVIRONMENT_CAPABILITY
from nest.proto import execution_pb2

SEARCH = ("execution_search",)
"""The feature a Controller lists when it honors the search filters."""

RECORDED = (GPU_ENVIRONMENT_CAPABILITY,)
"""The feature #609 adds when a Controller honors the recorded filters."""

BOTH = ("execution_search", GPU_ENVIRONMENT_CAPABILITY)
"""What a Controller that honors every listing filter lists."""

EXECUTION_ID = "0f3a" + "0" * 28
USER_ID = "11111111-2222-4333-8444-555555555555"
ENVIRONMENT = "sha256:" + "ab" * 32
FILTERS = [
    {"query": "12345"},
    {"slurm_job_id": 12345},
    {"name": "train"},
    {"partition": "long"},
    {"submitter": USER_ID},
]
"""One call per search filter, each narrowing a listing."""

RECORDED_FILTERS = [
    {"gpu_type": "h200"},
    {"environment_digest": ENVIRONMENT},
]
"""One call per recorded filter (#609), each narrowing a listing."""

TIME_FILTERS = [
    {"states": ["RUNNING", "QUEUED"]},
    {"created_after": datetime(2026, 3, 1)},
    {"created_before": "2026-03-01T00:00:00+01:00"},
    {"states": ("FAILED",), "created_after": "2026-01-01T00:00:00Z"},
]
"""Calls by fields every Controller knows: they need no `GetCapabilities`."""


def summary(state="RUNNING", attempt=3, **fields):
    return execution_pb2.ExecutionSummary(
        status=execution_pb2.ExecutionStatus(
            execution_id=EXECUTION_ID, state=state, attempt=attempt, slurm_job_id=77
        ),
        stage="",
        kind="execution",
        **fields,
    )


class Controller:
    """
    A scripted Controller that records each call it receives.

    With `features=None` it predates `GetCapabilities` and answers it `UNIMPLEMENTED`;
    otherwise it lists `features` and answers `ListExecutions` with `rows`.
    """

    def __init__(self, features):
        self.features = features
        self.rows = [summary(matched_attempt=0)]
        self.next_page_token = ""
        self.calls: list[tuple[str, object]] = []
        self.metadata: list[tuple[tuple[str, str], ...]] = []

    def _capabilities(self, request, context):
        self.calls.append(("GetCapabilities", request))
        self.metadata.append(tuple(context.invocation_metadata()))
        if self.features is None:
            context.abort(grpc.StatusCode.UNIMPLEMENTED, "Unknown RPC method")
        return execution_pb2.Capabilities(features=self.features, platform="nano")

    def _list(self, request, context):
        self.calls.append(("ListExecutions", request))
        self.metadata.append(tuple(context.invocation_metadata()))
        return execution_pb2.ListExecutionsResponse(
            executions=self.rows, next_page_token=self.next_page_token
        )

    def handler(self) -> grpc.GenericRpcHandler:
        def method(handle, request_type, response_type):
            return grpc.unary_unary_rpc_method_handler(
                handle,
                request_deserializer=request_type.FromString,
                response_serializer=response_type.SerializeToString,
            )

        methods = {
            "ListExecutions": method(
                self._list,
                execution_pb2.ListExecutionsRequest,
                execution_pb2.ListExecutionsResponse,
            )
        }
        # Registered even for a Controller that predates it, so the call is recorded.
        methods["GetCapabilities"] = method(
            self._capabilities,
            execution_pb2.CapabilitiesRequest,
            execution_pb2.Capabilities,
        )
        return grpc.method_handlers_generic_handler("nest.ExecutionService", methods)


_PROJECT = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def serve():
    """`serve(features)` starts a Controller that lists `features` (`None`: one that
    answers `GetCapabilities` `UNIMPLEMENTED`) and points the SDK at it."""
    servers = []
    with tempfile.TemporaryDirectory() as home:
        environ = {k: v for k, v in os.environ.items() if not k.startswith("NEST_")}
        environ.update(HOME=home, XDG_CONFIG_HOME=home, NEST_PROJECT_ID=_PROJECT)

        def start(features) -> Controller:
            controller = Controller(features)
            server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
            server.add_generic_rpc_handlers((controller.handler(),))
            port = server.add_insecure_port("127.0.0.1:0")
            server.start()
            servers.append(server)
            os.environ["NEST_CONTROLLER_ADDRESS"] = f"127.0.0.1:{port}"
            return controller

        with mock.patch.dict(os.environ, environ, clear=True):
            yield start
        for server in servers:
            server.stop(None)


def rpcs(controller) -> list[str]:
    return [name for name, _ in controller.calls]


# The SDK -------------------------------------------------------------------------


@pytest.mark.parametrize("features", [None, ()], ids=["unimplemented", "not-listed"])
@pytest.mark.parametrize("filters", FILTERS, ids=[next(iter(f)) for f in FILTERS])
def test_a_search_filter_is_never_sent_to_a_controller_without_run_search(serve, features, filters):
    """An older Controller would ignore the filter and answer with every run."""
    old = serve(features)
    with pytest.raises(UnsupportedFeatureError) as caught:
        list_executions(10, "page", **filters)
    error = caught.value
    assert error.features == SEARCH
    assert "does not support run search filters" in str(error)
    if features is None:
        assert "UNIMPLEMENTED" in str(error)
    else:
        assert "its GetCapabilities does not list execution_search" in str(error)
    assert "Nothing was listed" in str(error)
    assert "Nothing was submitted" not in str(error)
    assert "without run search filters" in str(error)
    # Asked with the listing's own metadata (the Project; the request ID is per call).
    assert rpcs(old) == ["GetCapabilities"]
    assert ("x-nest-project-id", _PROJECT) in old.metadata[0]
    assert list_executions().executions[0].status.execution_id == EXECUTION_ID


@pytest.mark.parametrize(
    "features", [None, (), SEARCH], ids=["unimplemented", "not-listed", "old-search-only"]
)
@pytest.mark.parametrize("filters", RECORDED_FILTERS, ids=[next(iter(f)) for f in RECORDED_FILTERS])
def test_a_recorded_filter_is_never_sent_to_a_controller_without_it(serve, features, filters):
    """A #491 Controller lists `execution_search` but ignores fields 11 and 12, so
    it would answer with every run instead of the requested GPU type or digest."""
    old = serve(features)
    with pytest.raises(UnsupportedFeatureError) as caught:
        list_executions(10, "page", **filters)
    error = caught.value
    assert error.features == RECORDED
    assert "does not support the recorded GPU type and environment digest filters" in str(error)
    if features is None:
        assert "UNIMPLEMENTED" in str(error)
    else:
        assert "its GetCapabilities does not list execution_search_gpu_environment" in str(error)
    assert "Nothing was listed" in str(error)
    assert "Nothing was submitted" not in str(error)
    assert "without gpu_type or environment_digest" in str(error)
    assert rpcs(old) == ["GetCapabilities"]
    assert ("x-nest-project-id", _PROJECT) in old.metadata[0]
    assert list_executions().executions[0].status.execution_id == EXECUTION_ID


@pytest.mark.parametrize("filters", RECORDED_FILTERS, ids=[next(iter(f)) for f in RECORDED_FILTERS])
def test_a_controller_with_recorded_search_receives_each_recorded_filter(serve, filters):
    new = serve(BOTH)
    assert list_executions(10, "page", **filters).executions
    assert rpcs(new) == ["GetCapabilities", "ListExecutions"]
    assert session_and_project(new.metadata[0]) == session_and_project(new.metadata[1])
    [(_, request)] = new.calls[1:]
    assert request.gpu_type == filters.get("gpu_type", "")
    assert request.environment_digest == filters.get("environment_digest", "")
    assert (request.query, request.slurm_job_id, request.name, request.partition) == ("", 0, "", "")
    assert request.submitter == ""
    assert (request.limit, request.page_token) == (10, "page")


def test_a_narrower_server_that_lists_only_recorded_search_honors_it(serve):
    """The SDK asks only for the capability its given filters need."""
    new = serve(RECORDED)
    list_executions(gpu_type="h200")
    assert rpcs(new) == ["GetCapabilities", "ListExecutions"]
    assert new.calls[1][1].gpu_type == "h200"


@pytest.mark.parametrize(
    "filters", [{}] + TIME_FILTERS, ids=["none"] + [next(iter(f)) for f in TIME_FILTERS]
)
def test_a_listing_without_search_filters_asks_no_capabilities(serve, filters):
    old = serve(None)
    response = list_executions(10, "page", **filters)
    assert response.executions[0].status.execution_id == EXECUTION_ID
    assert rpcs(old) == ["ListExecutions"]
    [(_, request)] = old.calls
    assert list(request.states) == list(filters.get("states", ()))
    assert request.query == ""
    assert request.slurm_job_id == 0
    assert (request.name, request.partition, request.submitter) == ("", "", "")
    assert (request.gpu_type, request.environment_digest) == ("", "")


def session_and_project(metadata):
    """The session and Project of a call (the request ID is per call)."""
    return sorted((k, v) for k, v in metadata if k != "x-nest-request-id")


@pytest.mark.parametrize("filters", FILTERS, ids=[next(iter(f)) for f in FILTERS])
def test_a_controller_with_run_search_receives_each_filter(serve, filters):
    new = serve(SEARCH)
    assert list_executions(10, "page", **filters).executions
    assert rpcs(new) == ["GetCapabilities", "ListExecutions"]
    assert session_and_project(new.metadata[0]) == session_and_project(new.metadata[1])
    [(_, request)] = new.calls[1:]
    for field in ("query", "slurm_job_id", "name", "partition", "submitter"):
        assert getattr(request, field) == filters.get(field, 0 if field == "slurm_job_id" else "")
    assert (request.gpu_type, request.environment_digest) == ("", "")
    assert (request.limit, request.page_token) == (10, "page")


def test_every_filter_combines_in_one_request(serve):
    new = serve(BOTH)
    list_executions(
        10,
        "page",
        states=["FAILED"],
        query="dead",
        slurm_job_id=42,
        name="train",
        partition="long",
        submitter=USER_ID,
        gpu_type="h200",
        environment_digest=ENVIRONMENT,
        created_after="2026-03-01T00:00:00+01:00",
    )
    assert rpcs(new) == ["GetCapabilities", "ListExecutions"]  # asked once
    assert session_and_project(new.metadata[0]) == session_and_project(new.metadata[1])
    [_, (_, request)] = new.calls
    assert request.states == ["FAILED"]
    assert request.query == "dead" and request.slurm_job_id == 42
    assert (request.name, request.partition, request.submitter) == ("train", "long", USER_ID)
    assert (request.gpu_type, request.environment_digest) == ("h200", ENVIRONMENT)
    assert request.created_after == "2026-03-01T00:00:00+01:00"


def test_old_and_recorded_filters_against_an_old_controller_refuse_both(serve):
    """Adding a recorded filter to an old search must fail, never list unfiltered."""
    old = serve(SEARCH)
    with pytest.raises(UnsupportedFeatureError) as caught:
        list_executions(query="dead", gpu_type="h200", environment_digest=ENVIRONMENT)
    error = caught.value
    assert error.features == RECORDED
    assert "does not support the recorded GPU type and environment digest filters" in str(error)
    assert "its GetCapabilities does not list execution_search_gpu_environment" in str(error)
    assert "Nothing was listed" in str(error)
    assert rpcs(old) == ["GetCapabilities"]


def test_old_and_recorded_filters_against_a_controller_without_search_refuses_old_first(serve):
    """A Controller that lacks `execution_search` is refused before the recorded check."""
    old = serve(())
    with pytest.raises(UnsupportedFeatureError) as caught:
        list_executions(query="dead", gpu_type="h200")
    assert caught.value.features == SEARCH
    assert "does not support run search filters" in str(caught.value)
    assert rpcs(old) == ["GetCapabilities"]


def test_submitter_me_is_the_signed_in_user(serve):
    new = serve(SEARCH)
    session = SimpleNamespace(access_token="token-a", user_id=USER_ID)
    signed_in = {"session": session}
    with mock.patch("nest.execution._session", lambda config, interactive: signed_in["session"]):
        list_executions(submitter="me")
        assert new.calls[-1][1].submitter == USER_ID
        # The listing's own metadata carries the session's token.
        assert ("authorization", "Bearer token-a") in new.metadata[-1]
        # Without a User session there is no "me", and nothing is sent for one.
        signed_in["session"] = None
        with pytest.raises(ValueError, match='submitter="me"'):
            list_executions(submitter="me")
    assert len(new.calls) == 2


@pytest.mark.parametrize(
    ("filters", "message"),
    [
        ({"query": " \t"}, "query"),
        ({"name": "  "}, "name"),
        ({"partition": "\n"}, "partition"),
        ({"submitter": " "}, "submitter"),
        ({"slurm_job_id": 0}, "slurm_job_id"),
        ({"slurm_job_id": -1}, "slurm_job_id"),
        ({"slurm_job_id": 2**63}, "slurm_job_id"),
        ({"gpu_type": "H200"}, "gpu_type must be a lowercase GPU type name"),
        ({"gpu_type": " h200"}, "gpu_type must be a lowercase GPU type name"),
        ({"gpu_type": "h200 "}, "gpu_type must be a lowercase GPU type name"),
        ({"gpu_type": "h" * 33}, "gpu_type must be a lowercase GPU type name"),
        ({"gpu_type": "h200' OR '1'='1"}, "gpu_type must be a lowercase GPU type name"),
        ({"environment_digest": "sha256:abc"}, "environment_digest must be sha256:"),
        ({"environment_digest": "sha256:" + "AB" * 32}, "environment_digest must be sha256:"),
        ({"environment_digest": " " + ENVIRONMENT}, "environment_digest must be sha256:"),
        ({"environment_digest": ENVIRONMENT + "' OR '1'='1"}, "environment_digest must be sha256:"),
    ],
)
def test_an_invalid_filter_is_refused_before_anything_is_sent(serve, filters, message):
    """The Controller would read each as no filter and answer with every run."""
    for features in (None, SEARCH, BOTH):
        controller = serve(features)
        with pytest.raises(ValueError, match=message) as caught:
            list_executions(**filters)
        # The message names the field without repeating the offending value.
        value = next(iter(filters.values()))
        if isinstance(value, str) and value.strip() and len(value.strip()) >= 8:
            assert value.strip() not in str(caught.value)
        assert controller.calls == []


def test_the_time_bounds_are_sent_as_rfc_3339_with_an_offset(serve, tz):
    new = serve(SEARCH)
    winter = datetime(2026, 3, 1, 12, 0)  # no time zone: local time
    summer = datetime(2026, 3, 30, 12, 0)
    aware = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    for bound, value, expected in (
        ("created_after", winter, "2026-03-01T12:00:00+01:00"),
        ("created_before", summer, "2026-03-30T12:00:00+02:00"),
        ("created_after", aware, "2026-03-01T12:00:00+00:00"),
        ("created_before", "2026-03-01T00:00:00+01:00", "2026-03-01T00:00:00+01:00"),
    ):
        bounds = cast(dict[str, Any], {bound: value})
        list_executions(**bounds)
        assert getattr(new.calls[-1][1], bound) == expected
        new.calls.clear()
    assert rpcs(new) == []  # a time bound is no search filter: nothing was asked


# The CLI -------------------------------------------------------------------------


def run(capsys, *argv):
    code = cli.main(["execution", "list", *argv])
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def tz(monkeypatch):
    """A fixed zone for a test: Europe/Berlin changes its offset on 2026-03-29."""
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--search", "12345"], {"query": "12345"}),
        (["--job-id", "12345"], {"slurm_job_id": 12345}),
        (["--name", "train"], {"name": "train"}),
        (["--partition", "long"], {"partition": "long"}),
        (["--submitter", USER_ID], {"submitter": USER_ID}),
        (["--gpu-type", "h200"], {"gpu_type": "h200"}),
        (["--environment-digest", ENVIRONMENT], {"environment_digest": ENVIRONMENT}),
        (["--state", "FAILED", "--state", "CANCELLED"], {"states": ["FAILED", "CANCELLED"]}),
    ],
)
def test_each_option_reaches_the_request(serve, capsys, argv, expected):
    new = serve(BOTH)
    code, out, _ = run(capsys, *argv)
    assert (code, out) == (0, f"{EXECUTION_ID}  RUNNING  job 77\n")
    [(request)] = [request for name, request in new.calls if name == "ListExecutions"]
    for field, value in expected.items():
        assert getattr(request, field) == value


def test_states_alone_ask_no_capabilities(serve, capsys):
    old = serve(None)
    assert run(capsys, "--state", "RUNNING")[0] == 0
    assert rpcs(old) == ["ListExecutions"]


def test_an_unknown_state_is_an_error_and_nothing_is_sent(serve, capsys):
    old = serve(None)
    code, out, err = run(capsys, "--state", "STARTED")
    assert code != 0 and out == ""
    assert "--state must be one of" in err and "STARTED" in err
    assert old.calls == []


@pytest.mark.parametrize(
    "option",
    ["--search", "--name", "--partition", "--submitter", "--gpu-type", "--environment-digest"],
)
def test_a_blank_search_option_is_an_error_not_an_unfiltered_listing(serve, capsys, option):
    new = serve(BOTH)
    code, out, err = run(capsys, option, "  ")
    assert code != 0 and out == ""
    assert "must not be only blanks" in err
    assert new.calls == []


def test_times_are_local_and_follow_daylight_saving(serve, capsys, tz):
    new = serve(SEARCH)
    # A date is that day's local midnight, each with the offset then in force.
    assert run(capsys, "--since", "2026-03-28", "--until", "2026-03-30")[0] == 0
    [(_, request)] = new.calls
    assert (request.created_after, request.created_before) == (
        "2026-03-28T00:00:00+01:00",
        "2026-03-30T00:00:00+02:00",
    )
    new.calls.clear()
    # A wall time without an offset is local time too.
    assert run(capsys, "--since", "2026-03-28T12:00:00", "--until", "2026-03-30T12:00:00")[0] == 0
    [(_, request)] = new.calls
    assert (request.created_after, request.created_before) == (
        "2026-03-28T12:00:00+01:00",
        "2026-03-30T12:00:00+02:00",
    )
    # An offset is honored as given.
    new.calls.clear()
    assert run(capsys, "--since", "2026-03-01T00:00:00+00:00")[0] == 0
    [(_, request)] = new.calls
    assert request.created_after == "2026-03-01T00:00:00+00:00"


def test_a_bad_time_is_a_clear_error_and_nothing_is_sent(serve, capsys):
    old = serve(None)
    for option in ("--since", "--until"):
        code, out, err = run(capsys, option, "yesterday")
        assert (code, out) == (2, "")
        assert err.startswith("nest: ") and option in err and "ISO 8601" in err
    assert old.calls == []


def test_submitter_me_reaches_the_request_as_the_signed_in_user(serve, capsys):
    new = serve(SEARCH)
    session = SimpleNamespace(access_token="token-a", user_id=USER_ID)
    with mock.patch("nest.execution._session", lambda config, interactive: session):
        assert run(capsys, "--submitter", "me")[0] == 0
    assert new.calls[-1][1].submitter == USER_ID
    # Without a User session there is no "me" to list.
    code, out, err = run(capsys, "--submitter", "me")
    assert (code, out) == (2, "")
    assert err.startswith("nest: ") and "me" in err


@pytest.mark.parametrize(
    ("argv", "field"),
    [
        (["--job-id", "0"], "--job-id"),
        (["--job-id", "-5"], "--job-id"),
        (["--gpu-type", "H200"], "gpu_type"),
        (["--gpu-type", "h200' OR '1'='1"], "gpu_type"),
        (["--environment-digest", "sha256:abc"], "environment_digest"),
        (["--environment-digest", "sha256:" + "AB" * 32], "environment_digest"),
        (["--environment-digest", ENVIRONMENT + "' OR '1'='1"], "environment_digest"),
    ],
)
def test_an_invalid_option_value_is_refused_before_anything_is_sent(serve, capsys, argv, field):
    """The Controller would read it as no filter and answer with every run."""
    controller = serve(BOTH)
    code, out, err = run(capsys, *argv)
    assert (code, out) == (2, "")
    assert err.startswith("nest: ") and field in err
    assert controller.calls == []


def test_a_run_found_by_an_earlier_attempts_job_id_says_so(serve, capsys):
    new = serve(SEARCH)
    new.rows = [
        summary(attempt=5, matched_attempt=3),
        summary(attempt=5, matched_attempt=5),  # the latest attempt matched
        summary(attempt=5, matched_attempt=0),  # no job ID was searched for
    ]
    code, out, _ = run(capsys, "--job-id", "77")
    assert code == 0
    assert out.splitlines() == [
        f"{EXECUTION_ID}  RUNNING  job 77  (matched earlier attempt 3)",
        f"{EXECUTION_ID}  RUNNING  job 77",
        f"{EXECUTION_ID}  RUNNING  job 77",
    ]
    code, out, _ = run(capsys, "--job-id", "77", "--json")
    assert code == 0
    rows = json.loads(out)
    assert [row.get("matched_attempt") for row in rows] == [3, 5, None]


def test_the_next_page_hint_and_an_empty_listing(serve, capsys):
    new = serve(BOTH)
    new.next_page_token = "abc"
    code, _, err = run(capsys, "--search", "123")
    assert code == 0
    assert "next page: --page abc" in err
    # It says to come back with the same listing, not a bare `--page`.
    assert "repeat" in err and "option" in err
    code, _, err = run(capsys, "--gpu-type", "h200", "--environment-digest", ENVIRONMENT)
    assert code == 0
    assert "next page: --page abc" in err
    new.rows = []
    code, out, _ = run(capsys, "--search", "123")
    assert (code, out) == (0, "No executions match.\n")
    code, out, _ = run(capsys, "--gpu-type", "h200")
    assert out == "No executions match.\n"
    code, out, _ = run(capsys, "--environment-digest", ENVIRONMENT)
    assert out == "No executions match.\n"
    code, out, _ = run(capsys, "--state", "RUNNING")
    assert out == "No executions match.\n"
    code, out, _ = run(capsys, "--job-id", "77")
    assert out == "No executions match.\n"
    code, out, _ = run(capsys)
    assert out == "No executions.\n"


@pytest.mark.parametrize("features", [None, ()], ids=["unimplemented", "not-listed"])
def test_a_controller_without_run_search_is_a_clear_cli_error(serve, capsys, features):
    old = serve(features)
    code, out, err = run(capsys, "--search", "12345")
    assert (code, out) == (1, "")
    assert err.startswith("nest: Nest Controller at 127.0.0.1:")
    assert "run search filters" in err and "Nothing was listed" in err
    assert "Traceback" not in err
    assert rpcs(old) == ["GetCapabilities"]
    # The same Controller still lists runs without a search filter.
    assert run(capsys, "--state", "RUNNING")[0] == 0


@pytest.mark.parametrize(
    "features", [None, (), SEARCH], ids=["unimplemented", "not-listed", "old-search-only"]
)
def test_a_controller_without_recorded_search_is_a_clear_cli_error(serve, capsys, features):
    old = serve(features)
    for argv in (
        ["--gpu-type", "h200"],
        ["--environment-digest", ENVIRONMENT],
        ["--search", "123", "--gpu-type", "h200"],
    ):
        old.calls.clear()
        code, out, err = run(capsys, *argv)
        assert (code, out) == (1, ""), argv
        assert err.startswith("nest: Nest Controller at 127.0.0.1:")
        if "--search" in argv and features != SEARCH:
            # The old search filter is checked (and reported) before the recorded ones.
            assert "run search filters" in err, argv
        else:
            assert "recorded GPU type and environment digest filters" in err, argv
            assert "Nothing was listed" in err and "without gpu_type or environment_digest" in err
        assert "Traceback" not in err
        assert rpcs(old) == ["GetCapabilities"]
    # The same Controller still lists runs without the new filters.
    assert run(capsys, "--search", "123")[0] == (0 if features == SEARCH else 1)
    assert run(capsys, "--state", "RUNNING")[0] == 0
