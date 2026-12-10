"""
Choosing the GPU type per HPC Platform (#192).

A call that names no `gpu_type` in `@nest.remote` requires `NEST_GPU_TYPE`, else the
choice `nest gpu-types use` saved for the Controller's Platform, else no type
(untyped GPUs, nothing sent). The decorator's `gpu_type=` overrides both. A type is
sent only to a Controller that lists `gpu_type/v1`; the Controller has no operator
inventory to enforce one against yet, so it never lists it and refuses a type that
reaches it, never running the call on untyped GPUs instead.
"""

import json
import os
import uuid
from concurrent import futures
from contextlib import ExitStack
from typing import cast

import cloudpickle
import grpc
import pytest
from test_admission_limits import _LimitsBase
from test_detached import _Limited, payload
from test_partition_selection import _Controller

import nest
from nest import cli
from nest import execution as execution_module
from nest.client import required_features
from nest.config import ClientConfig, ConfigError, load_client_config
from nest.errors import (
    ERROR_KIND_METADATA,
    REQUEST_FEATURES,
    RESERVED_FEATURES,
    UnsupportedFeatureError,
)
from nest.gpu_type_selection import (
    GPU_TYPES_FILE,
    GpuTypeStore,
    resolve_gpu_type_choice,
    store_for,
)
from nest.gpu_types import PROTOCOL_CAPABILITY, GpuTypeError
from nest.partition_selection import PARTITIONS_FILE, origin_of, partition_key
from nest.partition_selection import store_for as partition_store_for
from nest.proto import execution_pb2
from nest.remote import Resources

PROJECT = "00000000-0000-4000-8000-000000000001"
ENFORCING = (PROTOCOL_CAPABILITY,)


LISTED_GPU_TYPES = execution_pb2.ListGpuTypesResponse(
    platform="big",
    inventory_version=3,
    gpu_types=[
        execution_pb2.GpuTypeInfo(
            gpu_type="h200",
            partition="h200_32gpu",
            default_partition=True,
            architecture="x86_64",
            max_gpus_per_node=8,
            max_gpus_per_project=16,
            max_gpus=32,
            project_gpus_in_use=8,
            project_gpus_counted=12,
        ),
        execution_pb2.GpuTypeInfo(
            gpu_type="gb200",
            partition="gb200_x4",
            architecture="aarch64",
            max_gpus_per_node=4,
        ),
    ],
)


class _GpuController(_Controller):
    """
    A scripted Controller that also records the GPU type of every submission. With
    `listing=None` it predates `ListGpuTypes`.
    """

    def __init__(self, features=ENFORCING, platform="big", listing=None):
        super().__init__(features=features, platform=platform, partitions=None)
        self.gpu_types: list[tuple[str, str]] = []
        self.listing = listing

    def _list_gpu_types(self, request, context):
        self.asked.append("ListGpuTypes")
        self.listed_for.append(dict(context.invocation_metadata()).get("x-nest-project-id"))
        return self.listing

    def handler(self) -> grpc.GenericRpcHandler:
        base = super().handler()
        listing = self.listing
        method = grpc.unary_unary_rpc_method_handler(
            self._list_gpu_types,
            request_deserializer=execution_pb2.ListGpuTypesRequest.FromString,
            response_serializer=execution_pb2.ListGpuTypesResponse.SerializeToString,
        )

        class Handler(grpc.GenericRpcHandler):
            def service(self, handler_call_details):
                if (
                    listing is not None
                    and handler_call_details.method == "/nest.ExecutionService/ListGpuTypes"
                ):
                    return method
                return base.service(handler_call_details)

        return Handler()

    def _run(self, rpc):
        handle = super()._run(rpc)

        def record(request, context):
            self.gpu_types.append((rpc, request.gpu_type))
            return handle(request, context)

        return record


@pytest.fixture
def controller(monkeypatch, tmp_path):
    with ExitStack() as stack:

        def serve(**options) -> _GpuController:
            fake = _GpuController(**options)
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


def _save(platform: str, gpu_type: str, user_id=None) -> None:
    config = load_client_config()
    store = store_for(config)
    assert store is not None
    store.set(partition_key(config, user_id, platform), gpu_type)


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


@nest.remote(gpu=8, gpu_type="h200")
def on_h200():
    return 1


# Resolution through the SDK ----------------------------------------------------------


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_with_nothing_chosen_no_type_is_sent_and_nothing_is_asked(controller, path):
    fake = controller()
    SEND[path](anywhere)
    assert fake.gpu_types == [(RPC[path], "")]
    assert fake.asked == []  # no extra RPC for a call with default values


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_the_decorators_type_is_sent_to_a_controller_that_enforces_types(controller, path):
    fake = controller()
    SEND[path](on_h200)
    assert fake.gpu_types == [(RPC[path], "h200")]
    assert fake.asked == ["GetCapabilities"]


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_the_type_saved_for_the_controllers_platform_is_sent(controller, path):
    fake = controller(platform="big")
    _save("big", "gb200")
    SEND[path](anywhere)
    assert fake.gpu_types == [(RPC[path], "gb200")]
    assert fake.asked == ["GetCapabilities"]  # asked once: the Platform and the feature


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_a_type_saved_for_another_platform_never_applies(controller, path):
    fake = controller(platform="small")
    _save("big", "gb200")
    SEND[path](anywhere)
    assert fake.gpu_types == [(RPC[path], "")]


def test_a_type_of_another_account_never_applies(controller):
    fake = controller(platform="big")
    _save("big", "gb200", user_id="someone-else")
    anywhere.remote()
    assert fake.gpu_types == [("Execute", "")]


def test_a_saved_partition_does_not_choose_a_type(controller):
    """Partitions and GPU types are saved apart: one never stands in for the other."""
    fake = controller(features=("partition", *ENFORCING), platform="big")
    config = load_client_config()
    partitions = partition_store_for(config)
    assert partitions is not None
    partitions.set(partition_key(config, None, "big"), "h200_32gpu")
    anywhere.remote()
    assert fake.sent == [("Execute", "h200_32gpu")]
    assert fake.gpu_types == [("Execute", "")]


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_nest_gpu_type_overrides_the_saved_choice(controller, monkeypatch, path):
    fake = controller(platform="big")
    _save("big", "gb200")
    monkeypatch.setenv("NEST_GPU_TYPE", "h100")
    SEND[path](anywhere)
    assert fake.gpu_types == [(RPC[path], "h100")]


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_the_decorator_overrides_nest_gpu_type_and_the_saved_choice(controller, monkeypatch, path):
    fake = controller(platform="big")
    _save("big", "gb200")
    monkeypatch.setenv("NEST_GPU_TYPE", "h100")
    SEND[path](on_h200)
    assert fake.gpu_types == [(RPC[path], "h200")]


def test_a_controller_that_does_not_name_its_platform_gets_no_saved_type(controller):
    fake = controller(platform="")
    _save("big", "gb200")
    anywhere.remote()
    assert fake.gpu_types == [("Execute", "")]


@pytest.mark.parametrize("path", ["blocking", "detached"])
@pytest.mark.parametrize("where", ["decorator", "NEST_GPU_TYPE", "saved"])
def test_a_type_is_refused_before_anything_is_sent_without_enforcement(
    controller, monkeypatch, path, where
):
    """Every feature a released Controller lists, but not gpu_type/v1: never sent, and
    never run on untyped GPUs instead."""
    fake = controller(features=tuple(sorted(REQUEST_FEATURES)), platform="big")
    function = on_h200 if where == "decorator" else anywhere
    if where == "NEST_GPU_TYPE":
        monkeypatch.setenv("NEST_GPU_TYPE", "h200")
    elif where == "saved":
        _save("big", "h200")
    with pytest.raises(UnsupportedFeatureError) as caught:
        SEND[path](function)
    assert caught.value.features == (PROTOCOL_CAPABILITY,)
    message = str(caught.value)
    assert "gpu_type=" in message and "Nothing was submitted" in message
    assert ("NEST_GPU_TYPE" in message) == (where == "NEST_GPU_TYPE")
    assert ("nest gpu-types use" in message) == (where == "saved")
    assert fake.sent == []


def test_a_controller_from_before_capabilities_gets_no_type(controller):
    fake = controller(features=None)
    with pytest.raises(UnsupportedFeatureError, match="UNIMPLEMENTED"):
        on_h200.remote()
    assert fake.sent == []


def test_a_recovery_resends_the_type_it_first_sent(controller):
    """Once a send may have been accepted the request is fixed, type included, so
    the same idempotency key always carries the same request digest."""
    fake = controller(platform="big")
    config = load_client_config()
    request = execution_pb2.ExecuteRequest(payload=b"p", gpu_type="h200")
    _save("big", "gb200")  # changed after the first send
    execution_module._send_submission(config, request, "key-1", PROJECT, ambiguous=True)
    assert fake.gpu_types == [("SubmitExecution", "h200")]
    unset = execution_pb2.ExecuteRequest(payload=b"p")
    execution_module._send_submission(config, unset, "key-2", PROJECT, ambiguous=True)
    assert fake.gpu_types[-1] == ("SubmitExecution", "")


# Resolution rules ----------------------------------------------------------------------


def _config(tmp_path, **fields) -> ClientConfig:
    return ClientConfig(preferences_file=str(tmp_path / "preferences.json"), **fields)


def _never() -> str:
    raise AssertionError("the Controller must not be asked")


def test_resolution_order(tmp_path):
    config = _config(tmp_path)
    store = store_for(config)
    assert store is not None
    assert resolve_gpu_type_choice(config, None, "u1", _never).source == "untyped"
    store.set(partition_key(config, "u1", "big"), "gb200")
    saved = resolve_gpu_type_choice(config, None, "u1", lambda: "big")
    assert (saved.gpu_type, saved.source, saved.platform) == ("gb200", "saved", "big")
    other = resolve_gpu_type_choice(config, None, "u1", lambda: "small")
    assert (other.gpu_type, other.source) == (None, "untyped")
    env = _config(tmp_path, gpu_type="h100")
    assert resolve_gpu_type_choice(env, None, "u1", _never).gpu_type == "h100"
    explicit = resolve_gpu_type_choice(env, "h200", "u1", _never)
    assert (explicit.gpu_type, explicit.source) == ("h200", "explicit")


def test_the_platform_is_asked_only_when_this_account_saved_a_type(tmp_path):
    config = _config(tmp_path)
    store = store_for(config)
    assert store is not None
    store.set(partition_key(config, "u2", "big"), "gb200")
    assert resolve_gpu_type_choice(config, None, "u1", _never).gpu_type is None


def test_a_service_principal_has_no_saved_type(tmp_path):
    config = _config(tmp_path, service_token="nest_svc_" + "a" * 20)
    store = store_for(config)
    assert store is not None
    store.set(partition_key(config, None, "big"), "gb200")
    assert resolve_gpu_type_choice(config, None, None, _never).gpu_type is None
    env = _config(tmp_path, service_token="nest_svc_" + "a" * 20, gpu_type="h100")
    assert resolve_gpu_type_choice(env, None, None, _never).gpu_type == "h100"


def test_types_live_in_their_own_file_keyed_like_partitions(tmp_path):
    config = _config(tmp_path, auth_url="https://nest.example.com")
    store = store_for(config)
    assert isinstance(store, GpuTypeStore)
    assert store.path == str(tmp_path / GPU_TYPES_FILE)
    store.set(partition_key(config, "u1", "big"), "h200")
    store.set(partition_key(config, "u1", "small"), "gb200")
    assert store.get(partition_key(config, "u1", "big")) == "h200"
    assert store.get(partition_key(config, "u2", "big")) is None
    assert store.saved_for(origin_of(config), "u1") == {"big": "h200", "small": "gb200"}
    assert store.remove(partition_key(config, "u1", "big"))
    assert store.get(partition_key(config, "u1", "small")) == "gb200"
    if os.name == "posix":
        assert os.stat(store.path).st_mode & 0o777 == 0o600
    # Partitions and Projects are untouched.
    assert not (tmp_path / PARTITIONS_FILE).exists()
    assert not (tmp_path / "preferences.json").exists()


def test_the_store_ignores_junk_and_refuses_malformed_types(tmp_path):
    config = _config(tmp_path)
    store = store_for(config)
    assert store is not None
    (tmp_path / GPU_TYPES_FILE).write_text("not json")
    assert store.get(partition_key(config, None, "big")) is None
    record = {"origin": origin_of(config), "user_id": "", "platform": "big", "gpu_type": "H200"}
    (tmp_path / GPU_TYPES_FILE).write_text(
        json.dumps({"kind": "nest-gpu-types", "version": 1, "gpu_types": [record]})
    )
    assert store.get(partition_key(config, None, "big")) is None  # malformed type ignored
    # A partitions file is never read as GPU types.
    (tmp_path / GPU_TYPES_FILE).write_text(
        json.dumps({"kind": "nest-partitions", "version": 1, "gpu_types": [record]})
    )
    assert store.saved_for(origin_of(config), "") == {}
    with pytest.raises(GpuTypeError):
        store.set(partition_key(config, None, "big"), "h200:8")


@pytest.mark.parametrize("value", ["h200", "gb200", "a100_80gb", "rtx-6000.ada"])
def test_nest_gpu_type_is_read(value, tmp_path):
    config = load_client_config(
        {"NEST_GPU_TYPE": value, "NEST_PREFERENCES_FILE": str(tmp_path / "p")}
    )
    assert config.gpu_type == value


@pytest.mark.parametrize("value", ["H200", "h200:8", "a b", "$(id)", "x" * 33, "-h200"])
def test_an_invalid_nest_gpu_type_is_a_configuration_error(value, tmp_path):
    with pytest.raises(ConfigError, match="NEST_GPU_TYPE"):
        load_client_config({"NEST_GPU_TYPE": value, "NEST_PREFERENCES_FILE": str(tmp_path / "p")})


@pytest.mark.parametrize("value", ["H200", "nvidia:h200", "h200,gb200", "--constraint=x", ""])
def test_an_invalid_type_is_refused_at_decoration(value):
    with pytest.raises(GpuTypeError) as caught:
        nest.remote(gpu=1, gpu_type=value)
    assert caught.value.code == "invalid"
    with pytest.raises(TypeError):
        Resources(gpu=1, gpu_type=8)  # ty: ignore[invalid-argument-type]


def test_a_type_needs_a_feature_no_controller_lists():
    request = execution_pb2.ExecuteRequest(payload=b"p", gpu_type="h200")
    assert required_features(request) == (PROTOCOL_CAPABILITY,)
    assert PROTOCOL_CAPABILITY == "gpu_type/v1"
    assert PROTOCOL_CAPABILITY in RESERVED_FEATURES
    assert PROTOCOL_CAPABILITY not in REQUEST_FEATURES
    # Without a type nothing more is required, so the request stays as before.
    assert required_features(execution_pb2.ExecuteRequest(payload=b"p", gpu=8)) == ()


def test_field_ten_carries_the_type():
    descriptor = execution_pb2.DESCRIPTOR.message_types_by_name["ExecuteRequest"]
    assert descriptor.fields_by_name["gpu_type"].number == 10
    assert execution_pb2.ExecuteRequest(payload=b"p").SerializeToString() == (
        execution_pb2.ExecuteRequest(payload=b"p", gpu_type="").SerializeToString()
    )


# Command line --------------------------------------------------------------------------


def run(capsys, *argv):
    status = cli.main(["gpu-types", *argv])
    out, err = capsys.readouterr()
    return status, out, err


def test_use_saves_for_the_controllers_platform_and_warns_without_enforcement(controller, capsys):
    fake = controller(features=("partition",), platform="big")
    status, out, err = run(capsys, "use", "h200")
    assert status == 0, err
    assert "Calls on big now require GPU type h200" in out
    assert "does not enforce GPU types yet" in err and "refused" in err
    assert _saved("big") == "h200" and _saved("small") is None
    assert fake.asked == ["GetCapabilities"]


def test_use_on_an_enforcing_controller_says_nothing_more(controller, capsys):
    controller(platform="big")
    status, _, err = run(capsys, "use", "h200")
    assert status == 0 and err == ""
    assert _saved("big") == "h200"


@pytest.mark.parametrize("name", ["H200", "h200:8", "a b"])
def test_use_refuses_a_malformed_type(controller, capsys, name):
    fake = controller()
    status, _, err = run(capsys, "use", name)
    assert status == 2 and "gpu_type" in err
    assert fake.asked == []


def test_use_for_another_platform_saves_unchecked(controller, capsys):
    controller(platform="big")
    status, _, err = run(capsys, "use", "gb200", "--platform", "small")
    assert status == 0, err
    assert "not checked" in err
    assert _saved("small") == "gb200" and _saved("big") is None


def test_use_says_when_nest_gpu_type_overrides_it(controller, capsys, monkeypatch):
    controller(platform="big")
    monkeypatch.setenv("NEST_GPU_TYPE", "h100")
    status, _, err = run(capsys, "use", "h200")
    assert status == 0 and "NEST_GPU_TYPE is set to h100" in err


def test_use_without_a_named_platform_needs_the_controller_to_name_one(controller, capsys):
    controller(platform="")
    status, _, err = run(capsys, "use", "h200")
    assert status == 1 and "--platform" in err


def test_forget(controller, capsys):
    controller(platform="big")
    _save("big", "h200")
    _save("small", "gb200")
    status, out, _ = run(capsys, "forget")
    assert status == 0 and "Forgot" in out
    assert _saved("big") is None and _saved("small") == "gb200"
    status, out, _ = run(capsys, "forget")
    assert status == 0 and "No GPU type was saved for big" in out


def test_list_says_whether_the_platform_enforces_types(controller, capsys):
    controller(features=("partition",), platform="big")
    _save("big", "h200")
    status, out, err = run(capsys, "list")
    assert status == 0, err
    assert "does not enforce GPU types yet" in out and "saved: h200" in out
    status, out, _ = run(capsys, "list", "--json")
    assert json.loads(out) == {
        "platform": "big",
        "enforced": False,
        "inventory_version": None,
        "inventory_stale": None,
        "saved_gpu_type": "h200",
        "env_gpu_type": None,
        "gpu_types": [],
    }


def test_list_shows_the_granted_types_of_the_projects_inventory(controller, capsys):
    fake = controller(listing=LISTED_GPU_TYPES)
    status, out, err = run(capsys, "list")
    assert status == 0, err
    assert "GPU type inventory v3" in out
    assert "h200         h200_32gpu (default): x86_64, up to 8 per node" in out
    assert (
        "limit per Project 16, in total 32; 8 in use by your Project, 12 counted against "
        "the limit with GPUs of no recorded type that may be this one" in out
    )
    assert "gb200        gb200_x4: aarch64, up to 4 per node\n" in out
    assert fake.asked == ["GetCapabilities", "ListGpuTypes"]
    assert fake.listed_for == [PROJECT]  # in the Project the SDK would use
    status, out, _ = run(capsys, "list", "--json")
    payload = json.loads(out)
    assert (payload["inventory_version"], payload["inventory_stale"]) == (3, False)
    assert payload["gpu_types"][0] == {
        "gpu_type": "h200",
        "partition": "h200_32gpu",
        "default_partition": True,
        "architecture": "x86_64",
        "max_gpus_per_node": 8,
        "max_gpus_per_project": 16,
        "max_gpus": 32,
        "project_gpus_in_use": 8,
        "project_gpus_counted": 12,
    }
    assert payload["gpu_types"][1]["max_gpus_per_project"] is None


def test_list_says_when_nothing_is_granted_or_the_inventory_is_stale(controller, capsys):
    controller(
        listing=execution_pb2.ListGpuTypesResponse(
            platform="big", inventory_version=4, inventory_stale=True
        )
    )
    status, out, _ = run(capsys, "list")
    assert status == 0
    assert "v4; it is past its verification age" in out
    assert "granted no GPU type here" in out


def test_list_from_a_controller_without_list_gpu_types(controller, capsys):
    fake = controller()
    status, out, _ = run(capsys, "list")
    assert status == 0
    assert "cannot list them (it predates ListGpuTypes)" in out
    assert fake.asked == ["GetCapabilities"]  # ListGpuTypes was UNIMPLEMENTED


def test_list_of_another_platform_is_refused(controller, capsys):
    controller(platform="big")
    status, _, err = run(capsys, "list", "--platform", "small")
    assert status == 1 and "not small" in err


def test_current(controller, capsys, monkeypatch):
    controller(platform="big")
    assert run(capsys, "current")[1].strip() == "big: untyped GPUs (nothing saved)"
    _save("big", "h200")
    assert run(capsys, "current")[1].strip() == "big: h200 (saved)"
    monkeypatch.setenv("NEST_GPU_TYPE", "h100")
    status, out, _ = run(capsys, "current", "--json")
    assert status == 0
    assert json.loads(out) == {"platform": "big", "gpu_type": "h100", "source": "NEST_GPU_TYPE"}


# The Controller ------------------------------------------------------------------------


class RegistryGpuTypeTests(_LimitsBase):
    """No Controller has an operator GPU capability inventory yet, so it never lists
    gpu_type/v1 and refuses a type before anything is authorized or recorded."""

    def call(self, gpu_type):
        return self.stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 42, (), {})), gpu=1, gpu_type=gpu_type
            ),
            timeout=60,
            metadata=self.metadata(),
        )

    def assert_refused(self, error, code, kind):
        error = cast(grpc.Call, error)
        self.assertEqual(error.code(), code)
        self.assertEqual(dict(error.trailing_metadata())[ERROR_KIND_METADATA], kind)
        self.assertIn("nothing was submitted", error.details() or "")

    def test_a_type_is_refused_fail_closed(self):
        error = self.refused(lambda: self.call("h200"))
        self.assert_refused(error, grpc.StatusCode.FAILED_PRECONDITION, "gpu_type_unsupported")
        self.assertIn("no verified GPU capability inventory", error.details() or "")
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.audit.events(event="execution.admit"), [])

    def test_a_malformed_type_is_an_invalid_argument(self):
        for gpu_type in ("H200", "h200:8", "--constraint=x"):
            with self.subTest(gpu_type):
                error = self.refused(lambda gpu_type=gpu_type: self.call(gpu_type))
                self.assert_refused(error, grpc.StatusCode.INVALID_ARGUMENT, "invalid_gpu_type")
        self.assert_nothing_sent()

    def test_the_controller_does_not_list_the_capability(self):
        reply = self.stub.GetCapabilities(
            execution_pb2.CapabilitiesRequest(), timeout=30, metadata=self.metadata()
        )
        self.assertNotIn(PROTOCOL_CAPABILITY, reply.features)

    def test_without_a_type_the_call_runs_untyped_as_before(self):
        response = self.call("")
        self.assertEqual(cloudpickle.loads(response.result), 42)
        [worker] = self.sbatch_calls()
        gpu_flags = [f for f in worker["flags"] if f.startswith(("--gpus", "--constraint"))]
        self.assertEqual(gpu_flags, ["--gpus-per-node=1"])
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("gpu_type", execution["requested_options"])


class DetachedGpuTypeTests(_Limited):
    def test_a_detached_type_is_refused_before_it_is_accepted(self):
        with self.assertRaises(grpc.RpcError) as caught:
            self.stub.SubmitExecution(
                execution_pb2.ExecuteRequest(payload=payload(lambda: 42), gpu_type="h200"),
                timeout=30,
                metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
            )
        error = cast(grpc.Call, caught.exception)
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(
            dict(error.trailing_metadata())[ERROR_KIND_METADATA], "gpu_type_unsupported"
        )
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
