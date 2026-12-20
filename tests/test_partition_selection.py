"""
Choosing the Slurm partition per HPC Platform from the command line.

Partition names belong to a Platform, so a call that names none in `@nest.remote`
runs on `NEST_PARTITION`, else the choice `nest partitions use` saved for the
Controller's Platform, else the Platform's default (nothing sent). The decorator's
`partition=` overrides both. `auto` is accepted and saved, but sent only to a
Controller that lists `partition_auto` (see test_call_partition_auto).
"""

import dataclasses
import json
import logging
import os
import uuid
from concurrent import futures
from contextlib import ExitStack

import cloudpickle
import grpc
import pytest
from test_admission_limits import _LimitsBase
from test_call_partition import PARTITION_LIMITS, _PartitionMixin
from test_detached import _Limited, payload

import nest
from nest import cli
from nest import execution as execution_module
from nest.backends.slurm import SlurmBackend
from nest.client import ControllerFeatures, required_features
from nest.config import (
    AUTO_PARTITION,
    ClientConfig,
    ConfigError,
    load_client_config,
)
from nest.errors import (
    ERROR_KIND_METADATA,
    REQUEST_FEATURES,
    RESERVED_FEATURES,
    UnsupportedFeatureError,
)
from nest.partition_selection import (
    PARTITIONS_FILE,
    origin_of,
    partition_key,
    resolve_partition,
    store_for,
)
from nest.proto import execution_pb2

PROJECT = "00000000-0000-4000-8000-000000000001"
EXECUTION_ID = "0" * 32
LISTED = (
    execution_pb2.PartitionInfo(name="8gpus", is_default=True, entitled=True, max_gpus=8),
    execution_pb2.PartitionInfo(name="16gpus", entitled=True, max_gpus=16, max_time="2:00:00"),
    execution_pb2.PartitionInfo(name="cpu-long", entitled=False, cpus_per_node=64),
)


class _Controller:
    """
    A scripted Controller serving Platform `platform`. With `features=None` it
    predates `GetCapabilities` (answered `UNIMPLEMENTED`); with `partitions=None` it
    predates `ListPartitions`. It records the partition of every submission.
    """

    def __init__(self, features=("partition",), platform="big", partitions=LISTED):
        self.features = features
        self.platform = platform
        self.partitions = partitions
        self.sent: list[tuple[str, str]] = []
        self.asked: list[str] = []
        self.listed_for: list[str | None] = []

    def _run(self, rpc):
        def handle(request, context):
            self.sent.append((rpc, request.partition))
            if rpc == "Execute":
                return execution_pb2.ExecuteResponse(result=cloudpickle.dumps("ran"))
            return execution_pb2.ExecutionStatus(
                execution_id=EXECUTION_ID, state="PREPARING", acknowledgement="ACCEPTED"
            )

        return handle

    def _capabilities(self, request, context):
        self.asked.append("GetCapabilities")
        return execution_pb2.Capabilities(features=self.features, platform=self.platform)

    def _list(self, request, context):
        self.asked.append("ListPartitions")
        self.listed_for.append(dict(context.invocation_metadata()).get("x-nest-project-id"))
        return execution_pb2.ListPartitionsResponse(
            platform=self.platform, partitions=self.partitions
        )

    def handler(self) -> grpc.GenericRpcHandler:
        def unary(handle, request, response):
            return grpc.unary_unary_rpc_method_handler(
                handle,
                request_deserializer=request.FromString,
                response_serializer=response.SerializeToString,
            )

        methods = {
            "Execute": unary(
                self._run("Execute"), execution_pb2.ExecuteRequest, execution_pb2.ExecuteResponse
            ),
            "SubmitExecution": unary(
                self._run("SubmitExecution"),
                execution_pb2.ExecuteRequest,
                execution_pb2.ExecutionStatus,
            ),
        }
        if self.features is not None:
            methods["GetCapabilities"] = unary(
                self._capabilities, execution_pb2.CapabilitiesRequest, execution_pb2.Capabilities
            )
        if self.partitions is not None:
            methods["ListPartitions"] = unary(
                self._list,
                execution_pb2.ListPartitionsRequest,
                execution_pb2.ListPartitionsResponse,
            )
        return grpc.method_handlers_generic_handler("nest.ExecutionService", methods)


@pytest.fixture
def controller(monkeypatch, tmp_path):
    with ExitStack() as stack:

        def serve(**options) -> _Controller:
            fake = _Controller(**options)
            server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
            server.add_generic_rpc_handlers((fake.handler(),))
            port = server.add_insecure_port("127.0.0.1:0")
            server.start()
            stack.callback(server.stop, None)
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", f"127.0.0.1:{port}")
            return fake

        for name in [n for n in os.environ if n.startswith("NEST_")]:
            monkeypatch.delenv(name)
        monkeypatch.setenv("NEST_PROJECT_ID", PROJECT)
        monkeypatch.setenv("NEST_PREFERENCES_FILE", str(tmp_path / "preferences.json"))
        monkeypatch.setattr("nest.execution.time.sleep", lambda _seconds: None)
        yield serve


def _save(platform: str, partition: str, user_id=None) -> None:
    config = load_client_config()
    store = store_for(config)
    assert store is not None
    store.set(partition_key(config, user_id, platform), partition)


def _saved(platform: str) -> str | None:
    config = load_client_config()
    store = store_for(config)
    assert store is not None
    return store.get(partition_key(config, None, platform))


SEND = {"blocking": lambda f: f.remote(), "detached": lambda f: f.submit()}
RPC = {"blocking": "Execute", "detached": "SubmitExecution"}


@nest.remote(gpu=1)
def anywhere():
    return 1


@nest.remote(gpu=1, partition="dev")
def on_dev():
    return 1


@nest.remote(gpu=1, partition=AUTO_PARTITION)
def placed():
    return 1


# Resolution through the SDK ----------------------------------------------------------


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_with_nothing_chosen_nothing_is_sent_and_nothing_is_asked(controller, path):
    fake = controller()
    SEND[path](anywhere)
    assert fake.sent == [(RPC[path], "")]
    assert fake.asked == []  # no extra RPC for a call with default values


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_the_choice_saved_for_the_controllers_platform_is_sent(controller, path):
    fake = controller(platform="big")
    _save("big", "16gpus")
    SEND[path](anywhere)
    assert fake.sent == [(RPC[path], "16gpus")]
    assert fake.asked == ["GetCapabilities"]  # asked once: the Platform and the feature


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_a_choice_saved_for_another_platform_never_applies(controller, path):
    fake = controller(platform="small")
    _save("big", "16gpus")
    SEND[path](anywhere)
    assert fake.sent == [(RPC[path], "")]


def test_a_choice_of_another_account_or_nest_never_applies(controller):
    fake = controller(platform="big")
    _save("big", "16gpus", user_id="someone-else")
    anywhere.remote()
    assert fake.sent == [("Execute", "")]


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_nest_partition_overrides_the_saved_choice(controller, monkeypatch, path):
    fake = controller(platform="big")
    _save("big", "16gpus")
    monkeypatch.setenv("NEST_PARTITION", "cpu-long")
    SEND[path](anywhere)
    assert fake.sent == [(RPC[path], "cpu-long")]


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_the_decorator_overrides_nest_partition_and_the_saved_choice(controller, monkeypatch, path):
    fake = controller(platform="big")
    _save("big", "16gpus")
    monkeypatch.setenv("NEST_PARTITION", "cpu-long")
    SEND[path](on_dev)
    assert fake.sent == [(RPC[path], "dev")]


def test_a_controller_that_does_not_name_its_platform_gets_no_saved_choice(controller):
    fake = controller(platform="")
    _save("big", "16gpus")
    anywhere.remote()
    assert fake.sent == [("Execute", "")]


def test_a_controller_from_before_capabilities_runs_on_its_default_as_before(controller):
    fake = controller(features=None)
    _save("big", "16gpus")
    anywhere.remote()
    assert fake.sent == [("Execute", "")]


def test_a_saved_partition_needs_the_partition_feature(controller):
    fake = controller(features=("walltime",), platform="big")
    _save("big", "16gpus")
    with pytest.raises(UnsupportedFeatureError) as caught:
        anywhere.remote()
    assert caught.value.features == ("partition",)
    assert "saved choice for Platform 'big'" in str(caught.value)
    assert fake.sent == []


@pytest.mark.parametrize("path", ["blocking", "detached"])
@pytest.mark.parametrize("where", ["decorator", "NEST_PARTITION", "saved"])
def test_auto_is_refused_before_anything_is_sent(controller, monkeypatch, path, where):
    fake = controller(features=tuple(sorted(REQUEST_FEATURES)), platform="big")
    function = placed if where == "decorator" else anywhere
    if where == "NEST_PARTITION":
        monkeypatch.setenv("NEST_PARTITION", "auto")
    elif where == "saved":
        _save("big", "auto")
    with pytest.raises(UnsupportedFeatureError) as caught:
        SEND[path](function)
    assert caught.value.features == ("partition_auto",)
    message = str(caught.value)
    assert "partition='auto'" in message and "Nothing was submitted" in message
    assert ("NEST_PARTITION" in message) == (where == "NEST_PARTITION")
    assert ("nest partitions use" in message) == (where == "saved")
    # Never sent, and never run on the default partition instead.
    assert fake.sent == []


def test_auto_is_sent_to_a_controller_that_places_calls(controller):
    fake = controller(features=("partition", "partition_auto"), platform="big")
    _save("big", "auto")
    anywhere.remote()
    assert fake.sent == [("Execute", "auto")]


def test_a_recovery_resends_the_partition_it_first_sent(controller):
    """Once a send may have been accepted the request is fixed, partition included,
    so the same idempotency key always carries the same request digest."""
    fake = controller(platform="big")
    _save("big", "16gpus")
    config = load_client_config()
    request = execution_pb2.ExecuteRequest(payload=b"p", partition="16gpus")
    _save("big", "cpu-long")  # changed after the first send
    execution_module._send_submission(config, request, "key-1", PROJECT, ambiguous=True)
    assert fake.sent == [("SubmitExecution", "16gpus")]
    unset = execution_pb2.ExecuteRequest(payload=b"p")
    execution_module._send_submission(config, unset, "key-2", PROJECT, ambiguous=True)
    assert fake.sent[-1] == ("SubmitExecution", "")


# Resolution rules ----------------------------------------------------------------------


def _config(tmp_path, **fields) -> ClientConfig:
    return ClientConfig(preferences_file=str(tmp_path / "preferences.json"), **fields)


def _never() -> str:
    raise AssertionError("the Controller must not be asked")


def test_resolution_order(tmp_path):
    config = _config(tmp_path)
    store = store_for(config)
    assert store is not None
    assert resolve_partition(config, None, "u1", _never).source == "platform default"
    store.set(partition_key(config, "u1", "big"), "16gpus")
    saved = resolve_partition(config, None, "u1", lambda: "big")
    assert (saved.partition, saved.source, saved.platform) == ("16gpus", "saved", "big")
    other = resolve_partition(config, None, "u1", lambda: "small")
    assert (other.partition, other.source) == (None, "platform default")
    env = _config(tmp_path, partition="cpu")
    assert resolve_partition(env, None, "u1", _never).partition == "cpu"
    explicit = resolve_partition(env, "dev", "u1", _never)
    assert (explicit.partition, explicit.source) == ("dev", "explicit")


def test_the_platform_is_asked_only_when_this_account_saved_a_choice(tmp_path):
    config = _config(tmp_path)
    store = store_for(config)
    assert store is not None
    store.set(partition_key(config, "u2", "big"), "16gpus")
    assert resolve_partition(config, None, "u1", _never).partition is None


def test_a_service_principal_has_no_saved_choice(tmp_path):
    config = _config(tmp_path, service_token="nest_svc_" + "a" * 20)
    store = store_for(config)
    assert store is not None
    store.set(partition_key(config, None, "big"), "16gpus")
    assert resolve_partition(config, None, None, _never).partition is None


def test_nest_partition_for_a_service_principal_is_sent_with_a_warning(tmp_path, caplog):
    """The Controller refuses it (partition_not_permitted); the SDK says why first."""
    config = _config(tmp_path, service_token="nest_svc_" + "a" * 20, partition="cpu")
    with caplog.at_level(logging.WARNING, logger="nest.partition_selection"):
        choice = resolve_partition(config, None, None, _never)
    assert (choice.partition, choice.source) == ("cpu", "NEST_PARTITION")
    assert "service principal cannot select a partition" in caplog.text


def test_choices_are_keyed_by_nest_account_and_platform(tmp_path):
    hosted = _config(tmp_path, auth_url="https://nest.example.com")
    local = _config(tmp_path, address="127.0.0.1:50051")
    assert origin_of(hosted) == "https://nest.example.com"
    assert origin_of(local) == "controller:127.0.0.1:50051"
    store = store_for(hosted)
    assert store is not None
    store.set(partition_key(hosted, "u1", "big"), "16gpus")
    store.set(partition_key(hosted, "u1", "small"), "gpu")
    store.set(partition_key(local, None, "big"), "cpu")
    assert store.get(partition_key(hosted, "u1", "big")) == "16gpus"
    assert store.get(partition_key(hosted, "u1", "small")) == "gpu"
    assert store.get(partition_key(hosted, "u2", "big")) is None
    assert store.get(partition_key(local, None, "big")) == "cpu"
    assert store.remove(partition_key(hosted, "u1", "big"))
    assert not store.remove(partition_key(hosted, "u1", "big"))
    assert store.get(partition_key(hosted, "u1", "small")) == "gpu"


def test_the_store_lives_beside_the_preferences_file_and_ignores_junk(tmp_path):
    config = _config(tmp_path)
    store = store_for(config)
    assert store is not None and store.path == str(tmp_path / PARTITIONS_FILE)
    (tmp_path / PARTITIONS_FILE).write_text("not json")
    assert store.get(partition_key(config, None, "big")) is None
    (tmp_path / PARTITIONS_FILE).write_text(
        json.dumps(
            {
                "kind": "nest-partitions",
                "version": 1,
                "partitions": [
                    {
                        "origin": origin_of(config),
                        "user_id": "",
                        "platform": "big",
                        "partition": "a;b",
                    }
                ],
            }
        )
    )
    assert store.get(partition_key(config, None, "big")) is None  # malformed name ignored
    with pytest.raises(ValueError, match="partition"):
        store.set(partition_key(config, None, "big"), "--partition=x")
    store.set(partition_key(config, None, "big"), "16gpus")
    if os.name == "posix":
        assert os.stat(store.path).st_mode & 0o777 == 0o600
    # The Project choices in the preferences file are untouched.
    assert not (tmp_path / "preferences.json").exists()


@pytest.mark.parametrize("value", ["16gpus", "auto", "cpu-long"])
def test_nest_partition_is_read(value, tmp_path):
    config = load_client_config(
        {"NEST_PARTITION": value, "NEST_PREFERENCES_FILE": str(tmp_path / "p")}
    )
    assert config.partition == value


@pytest.mark.parametrize("value", ["a,b", "--partition=x", "a b", "$(id)"])
def test_an_invalid_nest_partition_is_a_configuration_error(value, tmp_path):
    with pytest.raises(ConfigError, match="NEST_PARTITION"):
        load_client_config({"NEST_PARTITION": value, "NEST_PREFERENCES_FILE": str(tmp_path / "p")})


def test_auto_needs_a_feature_no_controller_lists():
    request = execution_pb2.ExecuteRequest(payload=b"p", partition="auto")
    assert required_features(request) == ("partition_auto",)
    assert "partition_auto" in RESERVED_FEATURES and "partition_auto" not in REQUEST_FEATURES

    class Stub:
        def GetCapabilities(self, request, timeout, metadata):
            return execution_pb2.Capabilities(features=sorted(REQUEST_FEATURES), platform="big")

    features = ControllerFeatures("c:1")
    with pytest.raises(UnsupportedFeatureError, match="partition='auto'"):
        features.require(Stub(), ("partition_auto",), metadata=())
    assert features.platform(Stub(), metadata=()) == "big"


# Command line --------------------------------------------------------------------------


def run(capsys, *argv):
    status = cli.main(["partitions", *argv])
    out, err = capsys.readouterr()
    return status, out, err


def test_use_saves_for_the_controllers_platform(controller, capsys):
    fake = controller(platform="big")
    status, out, err = run(capsys, "use", "16gpus")
    assert status == 0, err
    assert "Calls on big now run on partition 16gpus" in out
    assert _saved("big") == "16gpus" and _saved("small") is None
    # Checked against the Platform's list, in the Project the SDK uses.
    assert fake.asked == ["GetCapabilities", "ListPartitions"]
    assert fake.listed_for == [PROJECT]


def test_use_refuses_a_partition_the_platform_does_not_list(controller, capsys):
    controller(platform="big")
    status, _, err = run(capsys, "use", "nope")
    assert status == 1
    assert "has no partition 'nope'" in err and "16gpus" in err
    assert _saved("big") is None


def test_use_warns_about_a_partition_the_project_is_not_entitled_to(controller, capsys):
    controller(platform="big")
    status, _, err = run(capsys, "use", "cpu-long")
    assert status == 0
    assert "not entitled" in err
    assert _saved("big") == "cpu-long"


@pytest.mark.parametrize("name", ["a,b", "a;b", "a b"])
def test_use_refuses_a_malformed_name(controller, capsys, name):
    fake = controller()
    status, _, err = run(capsys, "use", name)
    assert status == 2 and "partition" in err
    assert fake.asked == []


def test_use_with_platform_needs_no_controller(controller, capsys):
    fake = controller(platform="big")
    status, _, err = run(capsys, "use", "gpu", "--platform", "small")
    assert status == 0, err
    assert "not checked" in err
    assert _saved("small") == "gpu" and _saved("big") is None
    assert fake.asked == []


def test_use_auto_is_saved_with_a_warning(controller, capsys):
    controller(platform="big")
    status, _, err = run(capsys, "use", "auto")
    assert status == 0
    assert "refused" in err
    assert _saved("big") == "auto"


def test_use_says_when_nest_partition_overrides_it(controller, capsys, monkeypatch):
    controller(platform="big")
    monkeypatch.setenv("NEST_PARTITION", "cpu-long")
    status, _, err = run(capsys, "use", "16gpus")
    assert status == 0 and "NEST_PARTITION is set to cpu-long" in err


def test_use_without_a_named_platform_needs_the_controller_to_name_one(controller, capsys):
    controller(platform="")
    status, _, err = run(capsys, "use", "16gpus")
    assert status == 1 and "--platform" in err


def test_use_on_a_controller_without_listing_saves_unchecked(controller, capsys):
    controller(platform="big", partitions=None)
    status, _, err = run(capsys, "use", "16gpus")
    assert status == 0 and "not checked" in err
    assert _saved("big") == "16gpus"


def test_forget(controller, capsys):
    controller(platform="big")
    _save("big", "16gpus")
    _save("small", "gpu")
    status, out, _ = run(capsys, "forget")
    assert status == 0 and "Forgot" in out
    assert _saved("big") is None and _saved("small") == "gpu"
    status, out, _ = run(capsys, "forget")
    assert status == 0 and "No partition was saved for big" in out


def test_list(controller, capsys):
    controller(platform="big")
    _save("big", "16gpus")
    status, out, err = run(capsys, "list")
    assert status == 0, err
    lines = out.splitlines()
    assert lines[0].startswith("  8gpus") and "(default)" in lines[0]
    assert lines[1].startswith("* 16gpus") and "max time 2:00:00" in lines[1]
    assert "(not entitled)" in lines[2]
    status, out, _ = run(capsys, "list", "--json")
    payload = json.loads(out)
    assert payload["platform"] == "big" and payload["saved_partition"] == "16gpus"
    assert [p["name"] for p in payload["partitions"]] == ["8gpus", "16gpus", "cpu-long"]
    assert payload["partitions"][2]["entitled"] is False


def test_list_of_another_platform_is_refused(controller, capsys):
    controller(platform="big")
    status, _, err = run(capsys, "list", "--platform", "small")
    assert status == 1 and "not small" in err


def test_list_on_a_controller_without_listing(controller, capsys):
    controller(platform="big", partitions=None)
    status, _, err = run(capsys, "list")
    assert status == 1 and "cannot list partitions" in err


def test_current(controller, capsys, monkeypatch):
    controller(platform="big")
    assert (
        run(capsys, "current")[1].strip() == "big: the Platform's default partition (nothing saved)"
    )
    _save("big", "16gpus")
    assert run(capsys, "current")[1].strip() == "big: 16gpus (saved)"
    monkeypatch.setenv("NEST_PARTITION", "cpu-long")
    status, out, _ = run(capsys, "current", "--json")
    assert status == 0
    assert json.loads(out) == {
        "platform": "big",
        "partition": "cpu-long",
        "source": "NEST_PARTITION",
    }


# The Controller ------------------------------------------------------------------------


class ListPartitionsTests(_PartitionMixin, _LimitsBase):
    """`nano`'s default `dev`, and its listed `16gpus` and `cpu`: Project `alpha`'s
    account `proj` is entitled to `16gpus` and `spare` to `cpu`."""

    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_partitions()
        self.entitle("proj", "16gpus")
        self.stub = self.serve(self.limited_admission())

    def listed(self, **options):
        reply = self.stub.ListPartitions(
            execution_pb2.ListPartitionsRequest(), timeout=30, metadata=self.metadata(**options)
        )
        return reply.platform, [
            (p.name, p.is_default, p.entitled, p.max_gpus, p.max_nodes, p.max_time)
            for p in reply.partitions
        ]

    def test_lists_the_default_then_the_listed_with_their_entitlement(self):
        platform, listed = self.listed()
        self.assertEqual(platform, "nano")
        self.assertEqual(
            listed,
            [
                ("dev", True, True, 8, 0, ""),
                ("16gpus", False, True, 16, 2, "2:00:00"),
                ("cpu", False, False, 1, 0, ""),
            ],
        )
        self.entitle("spare", "cpu")
        self.assertTrue(self.listed()[1][2][2])
        self.accounts.forbid_partition(
            self.project, self.platform_id, "proj", "16gpus", operator="o", reason="r"
        )
        self.assertFalse(self.listed()[1][1][2])

    def test_another_projects_entitlement_does_not_count(self):
        # Project beta charges `proj` too, but alpha's rows are alpha's own.
        _, listed = self.listed(project=self.other, token=self.token_outsider)
        self.assertEqual([p[2] for p in listed], [True, False, False])

    def test_a_non_member_is_answered_not_found(self):
        error = self.refused(
            lambda: self.listed(token=self.token_outsider)  # alpha, which they are not in
        )
        self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)

    def test_a_project_is_required(self):
        error = self.refused(
            lambda: self.stub.ListPartitions(
                execution_pb2.ListPartitionsRequest(),
                timeout=30,
                metadata=[("authorization", f"Bearer {self.token_member}")],
            )
        )
        self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)

    def test_capabilities_name_the_platform(self):
        reply = self.stub.GetCapabilities(
            execution_pb2.CapabilitiesRequest(), timeout=30, metadata=self.metadata()
        )
        self.assertEqual(reply.platform, "nano")
        self.assertNotIn("partition_auto", reply.features)

    def test_without_the_registry_nothing_is_listed_or_named(self):
        stub = self.serve(None)
        error = self.refused(
            lambda: stub.ListPartitions(
                execution_pb2.ListPartitionsRequest(), timeout=30, metadata=self.metadata()
            )
        )
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        reply = stub.GetCapabilities(
            execution_pb2.CapabilitiesRequest(), timeout=30, metadata=self.metadata()
        )
        self.assertEqual(reply.platform, "")


def _on_a_default_named_auto(case) -> None:
    """Makes `auto` the Platform's literal default partition: the case where a raw
    `partition: "auto"` could otherwise be admitted as a name."""
    case.use_partitions()
    case.profile = dataclasses.replace(case.profile, partition=AUTO_PARTITION)
    case.backend = SlurmBackend(dataclasses.replace(case.backend.config, partition=AUTO_PARTITION))


def _assert_auto_refused(case, error) -> None:
    case.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
    case.assertEqual(
        dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA], "partition_auto_unavailable"
    )
    case.assertIn("nothing was submitted", error.details() or "")


class RawAutoPartitionTests(_PartitionMixin, _LimitsBase):
    """A client that skips the SDK's partition_auto gating sends `partition: "auto"`
    straight to the Controller. It is the reserved automatic-placement request,
    never a literal name, even when the default partition is called `auto`."""

    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        _on_a_default_named_auto(self)
        self.stub = self.serve(self.limited_admission())

    def request(self, partition, **fields):
        return execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})), partition=partition, **fields
        )

    def test_execute_and_execute_distributed_refuse_auto_before_anything_is_recorded(self):
        sends = {
            "Execute": lambda: self.stub.Execute(
                self.request(AUTO_PARTITION), timeout=60, metadata=self.metadata()
            ),
            "ExecuteDistributed": lambda: self.stub.ExecuteDistributed(
                self.request(AUTO_PARTITION, nodes=1, memory="1G"),
                timeout=60,
                metadata=self.metadata(),
            ),
        }
        for rpc, send in sends.items():
            with self.subTest(rpc):
                _assert_auto_refused(self, self.refused(send))
        self.assert_nothing_sent()  # no SSH, no sbatch
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.attempts(), [])
        self.assertEqual(self.audit.events(event="execution.admit"), [])

    def test_an_unset_partition_still_runs_on_a_default_named_auto(self):
        response = self.stub.Execute(self.request(""), timeout=60, metadata=self.metadata())
        self.assertEqual(cloudpickle.loads(response.result), 42)
        [worker] = [c for c in self.sbatch_calls() if "--partition=auto" in c["flags"]]
        self.assertEqual([f for f in worker["flags"] if "partition" in f], ["--partition=auto"])


class DetachedRawAutoPartitionTests(_PartitionMixin, _Limited):
    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        _on_a_default_named_auto(self)
        self.stub = self.serve(None)

    def submit_raw(self, partition, **fields):
        return self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(), partition=partition, **fields),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
        )

    def test_submit_and_submit_distributed_refuse_auto_before_it_is_accepted(self):
        sends = {
            "SubmitExecution": lambda: self.submit_raw(AUTO_PARTITION),
            "SubmitDistributed": lambda: self.stub.SubmitDistributed(
                execution_pb2.ExecuteRequest(
                    payload=payload(), partition=AUTO_PARTITION, nodes=1, memory="1G"
                ),
                timeout=30,
                metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
            ),
        }
        for rpc, send in sends.items():
            with self.subTest(rpc):
                _assert_auto_refused(self, self.refused(send))
        self.idle()
        self.assertEqual(self.attempts(), [])
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])

    def test_an_unset_partition_is_accepted_and_runs_on_a_default_named_auto(self):
        status = self.submit_raw("")
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertIn("--partition=auto", worker["flags"])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")
