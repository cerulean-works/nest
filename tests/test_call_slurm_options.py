"""Structured Slurm step options on a call (E04, #166): `@nest.remote(slurm={"srun": ...})`
and `ExecuteRequest.slurm` (field 8).

The SDK validates the options at decoration against the closed vocabulary of
`nest.slurm_options`, and sends them with `.remote()` and `.submit()` only to a
Controller that lists the `slurm` capability. The Controller parses them again, refuses
what it cannot enforce before anything is authorized (`invalid_slurm_option`,
`slurm_option_unsupported`, `slurm_options_unavailable`), resolves them through registry
admission, records each resolved option with its origin on the attempt, and passes the
lowered flags to the worker as its thirteenth argument, which the worker script checks
against the same vocabulary before adding them to the ranks' `srun`. Unset, nothing
changes: the same request bytes, digest, attempt options and worker arguments.

The registry tests run against a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the
`FakeHpc` login node, reusing the admission-limit and detached fixtures.
"""

import dataclasses
import subprocess
import uuid
from pathlib import Path
from typing import cast
from unittest import mock

import cloudpickle
import grpc
import pytest
from test_admission_limits import _LimitsBase
from test_call_job_name import hpc, start  # noqa: F401 (fixtures)
from test_call_walltime import _captured_submission, _submission
from test_detached import _Limited, payload
from test_multinode import _SEND, stub_controller  # noqa: F401 (fixture)

import nest
from nest.admission import AdmissionRefusedError, RegistryAdmission, SubmissionRequest
from nest.backends.slurm import SlurmBackend, SlurmConfig
from nest.client import build_request, required_features
from nest.config import JobShapePolicy
from nest.db.executions import ResolvedOption, request_digest
from nest.errors import (
    ERROR_KIND_METADATA,
    REQUEST_FEATURES,
    UnsupportedFeatureError,
    WorkerProtocolError,
)
from nest.proto import execution_pb2
from nest.remote import Resources
from nest.slurm_options import SlurmOptionError, SlurmOptions, is_step_flag

WORKER_SCRIPT = Path(__file__).parent.parent / "scripts" / "worker.sbatch"
BIND = {"srun": {"cpu_bind": "cores", "mem_bind": "local"}}
BIND_FLAGS = ["--cpu-bind=cores", "--mem-bind=local"]


# SDK -----------------------------------------------------------------------------------


def test_field_eight_carries_the_slurm_options():
    descriptor = execution_pb2.DESCRIPTOR.message_types_by_name["ExecuteRequest"]
    assert descriptor.fields_by_name["slurm"].number == 8
    assert descriptor.fields_by_name["slurm"].message_type.name == "SlurmOptions"


def test_unset_slurm_leaves_the_request_byte_identical():
    @nest.remote(gpu=2, nodes=2)
    def plain():
        return 1

    assert plain.resources.slurm == SlurmOptions()
    request = build_request(lambda: 1, plain.resources, None, (), {})
    assert not request.HasField("slurm")
    without = execution_pb2.ExecuteRequest()
    without.CopyFrom(request)
    without.ClearField("slurm")
    assert request.SerializeToString(deterministic=True) == without.SerializeToString(
        deterministic=True
    )
    assert "slurm" not in required_features(request)


def test_remote_and_submit_send_the_options(monkeypatch):
    @nest.remote(gpu=2, nodes=2, slurm={"srun": {"cpu-bind": "cores", "distribution": "block:*"}})
    def train():
        return 1

    request = build_request(lambda: 1, train.resources, None, (), {})
    # Canonical names: `cpu-bind` and `cpu_bind` are one option.
    assert dict(request.slurm.srun) == {"cpu_bind": "cores", "distribution": "block:*"}
    assert dict(request.slurm.sbatch) == {}
    assert required_features(request) == ("distributed", "slurm")
    request, key = _captured_submission(monkeypatch, train, key="bound")
    assert (dict(request.slurm.srun), key) == (
        {"cpu_bind": "cores", "distribution": "block:*"},
        "bound",
    )


@pytest.mark.parametrize(
    ("slurm", "code"),
    [
        ({"srun": {"--cpu-bind": "cores"}}, "invalid"),  # raw flag
        ({"srun": {"cpu_bind=cores": "x"}}, "invalid"),
        ({"srun": {"cpu_bind": "cores;id"}}, "invalid"),  # injection
        ({"srun": {"cpu_bind": "$(id)"}}, "invalid"),
        ({"srun": {"cpu_bind": "map_cpu:0,1"}}, "invalid"),  # outside the vocabulary
        ({"srun": {"cpu_bind": 1}}, "invalid"),
        ({"srun": {"gpu_bind": "closest"}}, "invalid"),  # breaks the #157 rank contract
        ({"srun": {"distribution": "cyclic"}}, "incompatible"),
        ({"srun": {"cpu_bind": "cores", "cpu-bind": "threads"}}, "duplicate"),
        ({"srun": {"frobnicate": "x"}}, "unknown"),
        ({"srun": {"ntasks_per_node": "2"}}, "managed"),
        ({"srun": {"export": "ALL"}}, "managed"),
        ({"srun": {"gpus_per_task": "1"}}, "unsupported"),
        ({"sbatch": {"exclusive": "yes"}}, "invalid"),
        ({"sbatch": {"account": "Not An Account"}}, "invalid"),
        ({"sbatch": {"constraint": "x"}}, "unsupported"),
        ({"sbatch": {"gpus": "8"}}, "portable"),
        ({"shell": {"cmd": "x"}}, "unknown"),
        ("--cpu-bind=cores", "invalid"),
    ],
)
def test_a_refused_option_is_refused_at_decoration(slurm, code):
    with pytest.raises(SlurmOptionError) as caught:
        nest.remote(gpu=2, nodes=2, slurm=slurm)
    assert caught.value.code == code


def _resolve_at_admission(submission, *, profiles=None, link=None, defaults=None):
    """`RegistryAdmission._slurm` on a stub Platform and Project mapping."""
    from types import SimpleNamespace

    from nest.slurm_options import DEFAULT_PROFILES

    mapping = SimpleNamespace(slurm_defaults=defaults, link=lambda name: link)
    admission = SimpleNamespace(
        profile=SimpleNamespace(slurm_profiles=profiles or DEFAULT_PROFILES),
        accounts=SimpleNamespace(store=SimpleNamespace(mapping=lambda *_: mapping)),
    )
    resolution = SimpleNamespace(account_name="acct", origin="project_default")
    platform = SimpleNamespace(id="p", slug="test")
    from typing import Any, cast

    slurm = cast(Any, RegistryAdmission._slurm)
    return slurm(admission, "project", platform, submission, resolution)


def test_combining_hint_and_cpu_bind_is_refused_by_the_resolver():
    # Parsing accepts the pair; resolution (Controller side) refuses it.
    options = SlurmOptions.parse({"srun": {"cpu_bind": "cores", "hint": "nomultithread"}})
    submission = SubmissionRequest("execution", gpu=2, nodes=2, slurm=options)
    with pytest.raises(AdmissionRefusedError) as caught:
        _resolve_at_admission(submission)
    assert caught.value.reason == "invalid_slurm_option"
    assert caught.value.code == grpc.StatusCode.INVALID_ARGUMENT


def test_step_options_need_a_distributed_call():
    with pytest.raises(SlurmOptionError) as caught:
        nest.remote(gpu=1, slurm=BIND)
    assert caught.value.code == "no_step"
    with pytest.raises(SlurmOptionError):
        Resources(gpu=1, slurm=SlurmOptions.parse(BIND))


@pytest.mark.parametrize("path", ["blocking", "detached"])
@pytest.mark.parametrize(
    "features",
    [None, ("distributed", "job_name", "memory", "partition", "source", "walltime")],
    ids=["old", "partial"],
)
def test_a_controller_without_slurm_refuses_it_before_any_submission(
    stub_controller,  # noqa: F811
    path,
    features,
):
    controller = stub_controller(features)

    @nest.remote(gpu=2, nodes=2, slurm=BIND)
    def bound():
        return 1

    with pytest.raises(UnsupportedFeatureError) as caught:
        _SEND[path](bound)
    assert "slurm" in caught.value.features
    assert "Nothing was submitted" in str(caught.value)
    # Never sent to a Controller that would drop the options silently.
    assert [call for call in controller.calls if call[0] != "GetCapabilities"] == []


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_a_current_controller_is_sent_the_options(stub_controller, path):  # noqa: F811
    controller = stub_controller(("distributed", "slurm"))

    @nest.remote(gpu=2, nodes=2, slurm=BIND)
    def bound():
        return 1

    _SEND[path](bound)
    assert [call[0] for call in controller.calls] == [
        "GetCapabilities",
        "ExecuteDistributed" if path == "blocking" else "SubmitDistributed",
    ]


def test_the_capability_is_listed():
    assert REQUEST_FEATURES["slurm"][0] == "slurm="


# Request digest ------------------------------------------------------------------------


def _request(**slurm):
    request = execution_pb2.ExecuteRequest(payload=b"p", gpu=2, nodes=2)
    for section, options in slurm.items():
        getattr(request.slurm, section).update(options)
    return request


def test_the_options_are_part_of_the_digest_only_when_set():
    def digest(request):
        return request_digest("execution", _submission(request).requested_options())

    unset = _submission(_request())
    bound = _submission(_request(srun={"cpu_bind": "cores"}))
    assert "slurm" not in unset.requested_options()
    assert bound.requested_options()["slurm"] == {"srun": {"cpu_bind": "cores"}}
    # An empty message is unset: the same request as no field.
    assert digest(_request(srun={})) == digest(_request())
    assert (
        len(
            {
                digest(_request()),
                digest(_request(srun={"cpu_bind": "cores"})),
                digest(_request(srun={"cpu_bind": "threads"})),
            }
        )
        == 3
    )
    # The spelling of a name does not change the request.
    assert digest(_request(srun={"cpu-bind": "cores"})) == digest(
        _request(srun={"cpu_bind": "cores"})
    )
    # Unchanged from before the field existed (pinned in test_call_walltime).
    assert (
        request_digest(
            "execution",
            _submission(
                execution_pb2.ExecuteRequest(payload=b"payload", gpu=1, cpu=2)
            ).requested_options(),
        ).hex()
        == "583ce3d887fcc9765651665a1c0335d9f66b60f9ce4e488fa68883457d309c2f"
    )


# Lowering and the worker's arguments -----------------------------------------------


def test_resolved_flags_are_the_only_step_flags_the_backend_accepts():
    for flag in [
        "--cpu-bind=cores",
        "--mem-bind=local",
        "--gpu-bind=none",
        "--hint=nomultithread",
        "--distribution=block:cyclic",
        "--distribution=*:*:fcyclic",
    ]:
        assert is_step_flag(flag), flag
    for flag in [
        "--cpu-bind=cores;id",
        "--cpu-bind",
        "--distribution=cyclic",
        "--gpu-bind=closest",
        "--qos=high",
        "--export=ALL",
        "--cpu-bind=cores --x",
        "--cpu-bind=cores\n--x",
        "cpu_bind=cores",
    ]:
        assert not is_step_flag(flag), flag


def _backend(**shape):
    return SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            time="00:05:00",
            work_root="/nest/jobs",
            worker_workdir="/nest",
            shape=JobShapePolicy(memory_per_gpu_mb=1024, **shape),
        )
    )


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"nodes": 2, "step_options": ("--cpu-bind=cores;id",)}, "srun step options"),
        ({"nodes": 2, "step_options": ("--qos=high",)}, "srun step options"),
        ({"nodes": 2, "step_options": "--cpu-bind=cores"}, "srun step options"),
        ({"nodes": 0, "step_options": ("--cpu-bind=cores",)}, "distributed"),
    ],
)
def test_submit_payload_refuses_bad_step_options_before_any_ssh(kwargs, match):
    slurm = _backend()
    with (
        mock.patch.object(slurm.transport, "_process") as run,
        pytest.raises(ValueError, match=match),
    ):
        slurm.submit_payload(b"payload", gpu=2, **kwargs)
    run.assert_not_called()


def test_a_worker_without_step_options_is_refused_before_staging():
    slurm = _backend()
    with (
        mock.patch.object(slurm, "worker_protocol", return_value=4),
        mock.patch.object(slurm, "worker_step_options", return_value=False),
        mock.patch.object(slurm, "stage_payload") as stage,
        mock.patch.object(slurm, "ensure_worker_bundle") as bundle,
        pytest.raises(WorkerProtocolError, match="does not apply them"),
    ):
        slurm.submit_payload(b"payload", gpu=2, nodes=2, step_options=("--cpu-bind=cores",))
    stage.assert_not_called()
    bundle.assert_not_called()


def test_the_worker_script_declares_step_options():
    assert "\n# nest-worker-srun-options: 1\n" in WORKER_SCRIPT.read_text()


def _run_worker(step_options: str, mode: str = "distributed"):
    # Arguments up to the thirteenth; the work directory does not exist, so a job
    # whose arguments pass validation stops at it, after the step options are checked.
    args = ["0" * 32, "", "/nonexistent-nest", "", "INFO", "2", "", mode, "warn", "60", "", ""]
    return subprocess.run(
        ["bash", str(WORKER_SCRIPT), *args, step_options],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(
    "step_options",
    [
        "--cpu-bind=cores;id",
        "--cpu-bind=$(id)",
        "--cpu-bind=cores --export=ALL",
        "--distribution=cyclic",
        "--gpu-bind=closest",
        "--cpu-bind=cores\n--export=ALL",
        "cores",
    ],
)
def test_the_worker_script_refuses_step_options_outside_the_vocabulary(step_options):
    result = _run_worker(step_options)
    assert result.returncode == 1
    assert "srun step option" in result.stdout
    assert "Nest work directory" not in result.stdout


def test_the_worker_script_refuses_step_options_without_ranks():
    result = _run_worker("--cpu-bind=cores", mode="")
    assert result.returncode == 1
    assert "need a distributed call" in result.stdout


@pytest.mark.parametrize(
    "step_options", ["", "--cpu-bind=cores --mem-bind=local --distribution=*:*"]
)
def test_the_worker_script_accepts_the_vocabulary(step_options):
    result = _run_worker(step_options)
    assert "srun step option" not in result.stdout
    assert "Nest work directory does not exist" in result.stdout


# Controller without the registry, end to end ---------------------------------------


def _distributed(slurm=None, **fields):
    request = execution_pb2.ExecuteRequest(
        payload=cloudpickle.dumps((lambda: 1, (), {})), gpu=2, nodes=2, **fields
    )
    for section, options in (slurm or {}).items():
        getattr(request.slurm, section).update(options)
    return request


def _refused(call) -> grpc.Call:
    with pytest.raises(grpc.RpcError) as caught:
        call()
    return cast(grpc.Call, caught.value)


class _Aborted(Exception):
    pass


def _validate(request):
    context = mock.Mock()
    context.abort.side_effect = lambda code, details: (_ for _ in ()).throw(_Aborted(code, details))
    from nest.controller import ExecutionService

    try:
        ExecutionService._validate_slurm(request, context)
    except _Aborted as aborted:
        [(metadata,)] = [call.args for call in context.set_trailing_metadata.call_args_list]
        return aborted.args[0], dict(metadata)[ERROR_KIND_METADATA], aborted.args[1]
    return None


@pytest.mark.parametrize(
    ("slurm", "nodes", "kind", "code"),
    [
        ({"srun": {"cpu_bind": "cores;id"}}, 2, "invalid_slurm_option", "INVALID_ARGUMENT"),
        ({"srun": {"cpu_bind": "cores"}}, 0, "invalid_slurm_option", "INVALID_ARGUMENT"),
        ({"srun": {"wrap": "id"}}, 2, "invalid_slurm_option", "INVALID_ARGUMENT"),
        ({"sbatch": {"qos": "high;id"}}, 2, "invalid_slurm_option", "INVALID_ARGUMENT"),
        ({"sbatch": {"exclusive": "1"}}, 2, "invalid_slurm_option", "INVALID_ARGUMENT"),
    ],
)
def test_the_controller_validator_refuses_unenforceable_options(slurm, nodes, kind, code):
    request = _distributed(slurm)
    request.nodes = nodes
    status, reason, details = _validate(request)
    assert (status, reason) == (getattr(grpc.StatusCode, code), kind)
    assert "nothing was submitted" in details


def test_the_controller_validator_accepts_valid_or_unset_options():
    assert _validate(_distributed()) is None
    assert _validate(_distributed({"srun": {}})) is None
    assert _validate(_distributed(BIND)) is None
    # Allocation options are decided at admission, against the Platform's profile.
    assert _validate(_distributed({"sbatch": {"qos": "high"}})) is None


def test_the_controller_lists_the_slurm_capability(start):  # noqa: F811
    stub = start()
    reply = stub.GetCapabilities(execution_pb2.CapabilitiesRequest(), timeout=30)
    assert "slurm" in reply.features


def test_the_legacy_path_refuses_options_and_never_drops_them(start, hpc):  # noqa: F811
    stub = start(NEST_SLURM_MEMORY_PER_GPU="1G")
    error = _refused(
        lambda: stub.ExecuteDistributed(_distributed({"srun": {"cpu_bind": "cores"}}), timeout=30)
    )
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == (
        "slurm_options_unavailable"
    )
    assert hpc.calls("sbatch") == []


@pytest.mark.parametrize(
    ("slurm", "nodes", "kind", "code"),
    [
        ({"srun": {"cpu_bind": "cores;id"}}, 2, "invalid_slurm_option", "INVALID_ARGUMENT"),
        ({"srun": {"--cpu-bind": "cores"}}, 2, "invalid_slurm_option", "INVALID_ARGUMENT"),
        ({"srun": {"ntasks": "1"}}, 2, "invalid_slurm_option", "INVALID_ARGUMENT"),
        ({"srun": {"cpu_bind": "cores"}}, 0, "invalid_slurm_option", "INVALID_ARGUMENT"),
    ],
)
def test_the_controller_refuses_options_before_anything_is_sent(
    start,  # noqa: F811
    hpc,  # noqa: F811
    slurm,
    nodes,
    kind,
    code,
):
    stub = start(NEST_SLURM_MEMORY_PER_GPU="1G")
    request = _distributed(slurm)
    request.nodes = nodes
    rpc = stub.ExecuteDistributed if nodes else stub.Execute
    error = _refused(lambda: rpc(request, timeout=30))
    assert error.code() == getattr(grpc.StatusCode, code)
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == kind
    assert "nothing was submitted" in (error.details() or "")
    assert hpc.calls("sbatch") == []


# Registry-backed Controller ----------------------------------------------------------


class RegistrySlurmOptionsTests(_LimitsBase):
    def setUp(self):
        super().setUp()
        # Distributed calls need the Platform's memory per GPU.
        self.backend = SlurmBackend(
            dataclasses.replace(self.backend.config, shape=JobShapePolicy(memory_per_gpu_mb=1024))
        )
        self.stub = self.serve(self.limited_admission())

    def call(self, slurm=None):
        def ranks():
            # Defined here so cloudpickle sends it by value: the worker cannot import
            # this test module.
            import os

            return os.environ["RANK"], os.environ["WORLD_SIZE"]

        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((ranks, (), {})), gpu=1, nodes=2
        )
        for section, options in (slurm or {}).items():
            getattr(request.slurm, section).update(options)
        response = self.stub.ExecuteDistributed(request, timeout=60, metadata=self.metadata())
        result = cloudpickle.loads(response.result)
        # A raised call comes back as a remote error record; show it, not just a mismatch.
        self.assertNotIsInstance(result, dict, result)
        return result

    def recorded_options(self):
        [attempt] = self.attempts()
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        return recorded.options

    def rank_steps(self):
        # The ranks' srun, not the interconnect probe's.
        return [call for call in self.hpc.calls("srun") if "--kill-on-bad-exit=1" in call["flags"]]

    def test_the_options_are_resolved_recorded_and_passed_to_the_ranks_srun(self):
        self.assertEqual(self.call(BIND), ("0", "2"))
        [worker] = self.sbatch_calls()
        self.assertEqual(worker["args"][12:], [" ".join(BIND_FLAGS)])
        # Step options are never sbatch flags.
        self.assertFalse([flag for flag in worker["flags"] if "bind" in flag])
        [step] = self.rank_steps()
        for flag in BIND_FLAGS:
            self.assertIn(flag, step["flags"])
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertEqual(execution["requested_options"]["slurm"], BIND)
        options = self.recorded_options()
        self.assertEqual(options["srun.cpu_bind"], ResolvedOption.requested("cores"))
        self.assertEqual(options["srun.mem_bind"], ResolvedOption.requested("local"))
        self.assertEqual(
            options["slurm.profile"],
            ResolvedOption.defaulted({"id": "native", "version": 0}, "platform"),
        )

    def test_unset_options_change_nothing(self):
        self.assertEqual(self.call(), ("0", "2"))
        [worker] = self.sbatch_calls()
        self.assertEqual(worker["args"][7:], ["distributed", "warn", "60", ""])
        [step] = self.rank_steps()
        self.assertFalse([flag for flag in step["flags"] if "bind" in flag])
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("slurm", execution["requested_options"])
        self.assertFalse([name for name in self.recorded_options() if "." in name])

    def test_a_refused_option_never_reaches_sbatch(self):
        error = self.refused(lambda: self.call({"srun": {"cpu_bind": "cores;id"}}))
        self.assertEqual(
            dict(error.trailing_metadata())[ERROR_KIND_METADATA], "invalid_slurm_option"
        )
        # The native profile permits no allocation option.
        error = self.refused(lambda: self.call({"sbatch": {"qos": "high"}}))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("[slurm_option_not_permitted]", error.details())
        # Refused by admission's resolver, which names the reason in the details.
        error = self.refused(
            lambda: self.call({"srun": {"cpu_bind": "cores", "hint": "nomultithread"}})
        )
        self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertIn("[invalid_slurm_option]", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])

    def test_a_worker_without_step_options_refuses_before_anything_is_submitted(self):
        with mock.patch.object(SlurmBackend, "worker_step_options", return_value=False):
            error = self.refused(lambda: self.call(BIND))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("does not apply them", error.details())
        self.assertEqual(self.sbatch_calls(), [])


class DetachedSlurmOptionsTests(_Limited):
    """`.submit()` with step options: accepted, run with them, and part of the key's request."""

    def setUp(self):
        super().setUp()
        self.backend = SlurmBackend(
            dataclasses.replace(self.backend.config, shape=JobShapePolicy(memory_per_gpu_mb=1024))
        )
        self.stub = self.serve(None)

    def submit_bound(self, key, cpu_bind="cores"):
        request = execution_pb2.ExecuteRequest(payload=payload(lambda: 42), gpu=1, nodes=2)
        request.slurm.srun["cpu_bind"] = cpu_bind
        return self.stub.SubmitDistributed(
            request, timeout=30, metadata=self.metadata(x_nest_idempotency_key=key)
        )

    def test_a_detached_submission_runs_with_its_step_options(self):
        status = self.submit_bound(uuid.uuid4().hex)
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertEqual(worker["args"][12:], ["--cpu-bind=cores"])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")

    def test_the_same_key_with_other_options_is_a_conflict(self):
        first = self.submit_bound("bound")
        self.idle()
        self.assertEqual(self.submit_bound("bound").execution_id, first.execution_id)
        conflict = self.refused(lambda: self.submit_bound("bound", cpu_bind="threads"))
        self.assertEqual(conflict.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", conflict.details())
        self.assertEqual(len(self.sbatch_calls()), 1)
