"""Per-call Slurm job name: `@nest.remote(job_name=...)` and `ExecuteRequest.job_name`
(field 12).

The SDK validates the name at decoration and sends it with `.remote()` and `.submit()`
only to a Controller that lists the `job_name` capability. The Controller refuses an
invalid one (`invalid_job_name`) before anything is authorized, and passes it as the
worker's `sbatch --job-name`, always with the `nest-` prefix so operators can tell Nest
jobs apart in `squeue`: `train` and `nest-train` both name the job `nest-train`. Unset,
nothing changes: no `--job-name` flag (the worker script's `nest-worker`) and the same
request digest.

The registry tests run against a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the
`FakeHpc` login node, reusing the admission-limit and detached fixtures.
"""

import subprocess
import uuid
from pathlib import Path
from typing import cast
from unittest import mock

import cloudpickle
import grpc
import pytest
from fake_hpc import FakeHpc
from test_admission_limits import _LimitsBase
from test_call_walltime import _captured_submission, _submission
from test_controller import controller_at_free_port
from test_detached import _Limited, payload
from test_multinode import _SEND, stub_controller  # noqa: F401 (fixture)

import nest
from nest.backends.slurm import SlurmBackend, SlurmConfig
from nest.config import (
    CALL_JOB_NAME_MAX_LENGTH,
    JOB_NAME_PREFIX,
    WORKER_JOB_NAME,
    check_call_job_name,
    slurm_job_name,
)
from nest.db.executions import ResolvedOption, request_digest
from nest.errors import ERROR_KIND_METADATA, REQUEST_FEATURES, UnsupportedFeatureError
from nest.proto import execution_pb2
from nest.remote import Resources
from nest.slurm_options import SlurmOptionError, SlurmOptions

WORKER_SCRIPT = "project/scripts/worker.sbatch"


# Validation and prefixing ----------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "name"),
    [
        ("train", "nest-train"),
        ("train-resnet_50.v2", "nest-train-resnet_50.v2"),
        ("A", "nest-A"),
        ("-", "nest--"),
        # Already prefixed: used as written, never doubled.
        ("nest-train", "nest-train"),
        ("nest-worker", "nest-worker"),
        ("nest-nest-x", "nest-nest-x"),  # only one prefix is ever removed
        # Not the prefix (case and separator matter), so it is prefixed.
        ("Nest-train", "nest-Nest-train"),
        ("nest_train", "nest-nest_train"),
        ("nest", "nest-nest"),
        ("x" * CALL_JOB_NAME_MAX_LENGTH, "nest-" + "x" * CALL_JOB_NAME_MAX_LENGTH),
        ("nest-" + "x" * CALL_JOB_NAME_MAX_LENGTH, "nest-" + "x" * CALL_JOB_NAME_MAX_LENGTH),
    ],
)
def test_the_slurm_name_always_has_exactly_one_prefix(given, name):
    assert slurm_job_name(given) == name
    assert name.startswith(JOB_NAME_PREFIX)
    # Idempotent: the backend may apply it again to what the Controller passed.
    assert slurm_job_name(name) == name
    assert check_call_job_name(given) == given

    @nest.remote(gpu=1, job_name=given)
    def fn():
        return 1

    assert fn.resources == Resources(gpu=1, job_name=given)
    assert fn() == 1  # still local


@pytest.mark.parametrize(
    "given",
    [
        "",
        "nest-",  # nothing after the prefix
        "x" * (CALL_JOB_NAME_MAX_LENGTH + 1),
        "nest-" + "x" * (CALL_JOB_NAME_MAX_LENGTH + 1),
        "my job",
        " train",
        "train\n",
        "a;b",
        "a/b",
        "$(id)",
        "a'b",
        "a,b",
        "%j",
        "ｔｒａｉｎ",  # full-width letters
        "tráin",
    ],
)
def test_an_invalid_job_name_is_refused_at_decoration(given):
    with pytest.raises(ValueError, match="job_name"):
        nest.remote(job_name=given)
    with pytest.raises(ValueError, match="job_name"):
        Resources(job_name=given)
    with pytest.raises(ValueError, match="job_name"):
        slurm_job_name(given)


@pytest.mark.parametrize("given", [1, True, b"train", ["train"]])
def test_a_job_name_of_another_type_is_refused(given):
    with pytest.raises(TypeError, match="job_name"):
        nest.remote(job_name=cast(str, given))
    with pytest.raises(TypeError, match="job_name"):
        Resources(job_name=cast(str, given))


def test_the_default_is_the_worker_scripts_name():
    script = Path(__file__).resolve().parents[1] / "scripts" / "worker.sbatch"
    assert f"#SBATCH --job-name={WORKER_JOB_NAME}\n" in script.read_text()
    assert WORKER_JOB_NAME.startswith(JOB_NAME_PREFIX)


def test_the_structured_option_points_at_the_portable_field():
    with pytest.raises(SlurmOptionError) as caught:
        SlurmOptions.parse({"sbatch": {"job-name": "train"}})
    assert caught.value.code == "portable"
    assert "job_name=" in str(caught.value)


# The request -----------------------------------------------------------------------


def test_unset_job_name_sends_nothing(monkeypatch):
    @nest.remote(gpu=1)
    def fn():
        return 1

    assert fn.resources.job_name is None
    request, _ = _captured_submission(monkeypatch, fn)
    assert request.job_name == ""


def test_submit_and_submit_with_key_carry_the_job_name(monkeypatch):
    @nest.remote(gpu=1, job_name="eval")
    def evaluate():
        return 1

    # Sent as written; the Controller adds the prefix.
    request, _ = _captured_submission(monkeypatch, evaluate)
    assert (request.gpu, request.job_name) == (1, "eval")
    request, key = _captured_submission(monkeypatch, evaluate, key="eval-named")
    assert (request.job_name, key) == ("eval", "eval-named")


def test_field_twelve_carries_the_job_name():
    descriptor = execution_pb2.DESCRIPTOR.message_types_by_name["ExecuteRequest"]
    assert descriptor.fields_by_name["job_name"].number == 12
    assert descriptor.fields_by_name["memory"].number == 11
    assert descriptor.fields_by_name["gpu_type"].number == 10  # #192
    # 8 (#166 structured options) stays free.
    assert 8 not in {f.number for f in descriptor.fields}


def test_the_job_name_is_part_of_the_digest_only_when_set():
    named = _submission(execution_pb2.ExecuteRequest(payload=b"p", job_name="train"))
    unnamed = _submission(execution_pb2.ExecuteRequest(payload=b"p"))
    prefixed = _submission(execution_pb2.ExecuteRequest(payload=b"p", job_name="nest-train"))
    other = _submission(execution_pb2.ExecuteRequest(payload=b"p", job_name="eval"))
    assert named.job_name == "train" and unnamed.job_name is None
    # The digest holds the name as submitted, so both spellings are one request.
    assert named.requested_options()["job_name"] == "nest-train"
    assert "job_name" not in unnamed.requested_options()

    def digest(submission):
        return request_digest("execution", submission.requested_options())

    assert digest(named) == digest(prefixed)
    assert len({digest(named), digest(unnamed), digest(other)}) == 3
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


# sbatch argv -----------------------------------------------------------------------


def _backend():
    return SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            time="00:05:00",
            work_root="/nest/jobs",
            worker_workdir="/nest",
        )
    )


def _command(**kwargs):
    slurm = _backend()
    done = subprocess.CompletedProcess(["ssh"], 0, stdout=b"42;cluster\n", stderr=b"")
    with mock.patch.object(slurm.transport, "_process", return_value=done) as run:
        assert slurm.submit("/work", "worker.sbatch", 0, **kwargs) == 42
    run.assert_called_once()
    return run.call_args.args[0]


def test_submit_passes_the_prefixed_name_before_the_script():
    assert (
        "sbatch --parsable --account=acct --partition=h200_256gpu --job-name=nest-train "
        "--time=00:05:00 worker.sbatch"
    ) in _command(job_name="train")
    assert _command(job_name="nest-train").count("--job-name=") == 1
    assert "--job-name=nest-train " in _command(job_name="nest-train")


def test_submit_without_a_name_passes_no_flag():
    assert "--job-name" not in _command()


def test_submit_refuses_an_invalid_name_without_ssh():
    slurm = _backend()
    with (
        mock.patch.object(slurm.transport, "_process") as run,
        pytest.raises(ValueError, match="job_name"),
    ):
        slurm.submit("/work", "worker.sbatch", 0, job_name="a b")
    run.assert_not_called()


def test_submit_payload_refuses_an_invalid_name_before_staging():
    slurm = _backend()
    with (
        mock.patch.object(slurm.transport, "_process") as run,
        pytest.raises(ValueError, match="job_name"),
    ):
        slurm.submit_payload(b"payload", job_name="nest-")
    run.assert_not_called()


# Mixed versions --------------------------------------------------------------------


def test_the_capability_is_listed():
    assert REQUEST_FEATURES["job_name"][0] == "job_name="


@pytest.mark.parametrize("path", ["blocking", "detached"])
@pytest.mark.parametrize(
    "features",
    [None, ("distributed", "memory", "partition", "source", "walltime")],
    ids=["old", "partial"],
)
def test_a_controller_without_job_name_refuses_it_before_any_submission(
    stub_controller,  # noqa: F811
    path,
    features,
):
    controller = stub_controller(features)

    @nest.remote(gpu=1, job_name="train")
    def named():
        return 1

    with pytest.raises(UnsupportedFeatureError) as caught:
        _SEND[path](named)
    assert caught.value.features == ("job_name",)
    assert "job_name=" in str(caught.value) and "Nothing was submitted" in str(caught.value)
    # Never sent to a Controller that would drop the name silently.
    assert [call for call in controller.calls if call[0] != "GetCapabilities"] == []


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_a_current_controller_is_sent_the_job_name(stub_controller, path):  # noqa: F811
    controller = stub_controller(("distributed", "job_name", "memory", "source", "walltime"))

    @nest.remote(gpu=1, job_name="train")
    def named():
        return 1

    _SEND[path](named)
    assert controller.calls[0] == ("GetCapabilities", 0, "")
    assert [call[0] for call in controller.calls[1:]] == [
        "Execute" if path == "blocking" else "SubmitExecution"
    ]


# Controller without the registry (legacy Slurm path), end to end ----------------------


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


@pytest.fixture
def start(monkeypatch, hpc):
    from contextlib import ExitStack

    with ExitStack() as stack:

        def run(**settings):
            merged = {**hpc.controller_settings(), **settings}
            _, stub, address = stack.enter_context(
                controller_at_free_port(
                    **{name: value for name, value in merged.items() if value is not None}
                )
            )
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield run


def _workers(hpc):
    return [
        call for call in hpc.calls("sbatch") if call["script"].endswith("scripts/worker.sbatch")
    ]


def _names(flags):
    return [flag for flag in flags if flag.startswith("--job-name")]


def test_remote_passes_the_job_name_as_sbatch_job_name(start, hpc):
    start()

    @nest.remote(job_name="train")
    def named():
        return "named"

    @nest.remote(job_name="nest-train")
    def prefixed():
        return "prefixed"

    @nest.remote()
    def plain():
        return "plain"

    assert named.remote() == "named"
    assert prefixed.remote() == "prefixed"
    assert plain.remote() == "plain"
    first, second, third = _workers(hpc)
    assert _names(first["flags"]) == ["--job-name=nest-train"]
    assert _names(second["flags"]) == ["--job-name=nest-train"]  # never doubled
    # Unset: no flag, so the worker script's nest-worker applies, as before.
    assert _names(third["flags"]) == []


def test_a_distributed_call_carries_the_job_name(start, hpc):
    start(NEST_SLURM_MEMORY_PER_GPU="1G")

    @nest.remote(gpu=2, nodes=2, job_name="ddp")
    def train():
        return 1

    assert train.remote() == 1
    [job] = _workers(hpc)
    assert _names(job["flags"]) == ["--job-name=nest-ddp"]


@pytest.mark.parametrize("job_name", ["nest-", "my job", "a;b", "x" * 65, "ｔｒａｉｎ"])
def test_controller_refuses_an_invalid_job_name_before_anything_is_sent(start, hpc, job_name):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 1, (), {})), job_name=job_name
            ),
            timeout=30,
        )
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "invalid_job_name"
    assert "nothing was submitted" in (error.details() or "")
    assert hpc.calls("sbatch") == []


def test_the_controller_lists_the_job_name_capability(start):
    stub = start()
    reply = stub.GetCapabilities(execution_pb2.CapabilitiesRequest(), timeout=30)
    assert "job_name" in reply.features


# Registry-backed Controller ----------------------------------------------------------


class RegistryJobNameTests(_LimitsBase):
    def call(self, job_name=""):
        response = self.stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 42, (), {})), job_name=job_name
            ),
            timeout=60,
            metadata=self.metadata(),
        )
        return cloudpickle.loads(response.result)

    def recorded_options(self):
        [attempt] = self.attempts()
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        return recorded.options

    def test_the_job_name_is_recorded_and_passed_to_sbatch(self):
        self.assertEqual(self.call(job_name="train"), 42)
        [worker] = self.sbatch_calls()
        self.assertEqual(_names(worker["flags"]), ["--job-name=nest-train"])
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertEqual(execution["requested_options"]["job_name"], "nest-train")
        self.assertEqual(
            self.recorded_options()["job_name"],
            ResolvedOption.requested(
                "nest-train", default=WORKER_JOB_NAME, default_source="worker"
            ),
        )

    def test_unset_job_name_changes_nothing(self):
        self.assertEqual(self.call(), 42)
        [worker] = self.sbatch_calls()
        self.assertEqual(_names(worker["flags"]), [])
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("job_name", execution["requested_options"])
        self.assertNotIn("job_name", self.recorded_options())

    def test_an_invalid_job_name_is_refused_before_authorization(self):
        for job_name in ("nest-", "a b", "x" * 65):
            with self.subTest(job_name):
                error = self.refused(lambda job_name=job_name: self.call(job_name=job_name))
                self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertEqual(
                    dict(error.trailing_metadata())[ERROR_KIND_METADATA], "invalid_job_name"
                )
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.audit.events(event="execution.admit"), [])


class DetachedJobNameTests(_Limited):
    """`.submit()` with a job name: accepted and run under it."""

    def submit_named(self, key, job_name="eval"):
        return self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(lambda: 42), job_name=job_name),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=key),
        )

    def test_detached_submission_runs_under_its_job_name(self):
        status = self.submit_named(uuid.uuid4().hex)
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertEqual(_names(worker["flags"]), ["--job-name=nest-eval"])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")

    def test_the_same_key_with_another_job_name_is_a_conflict(self):
        first = self.submit_named("eval")
        self.idle()
        again = self.submit_named("eval")
        self.assertEqual(again.execution_id, first.execution_id)
        # The other spelling of the same Slurm name is the same request, not a conflict.
        spelled = self.submit_named("eval", job_name="nest-eval")
        self.assertEqual(spelled.execution_id, first.execution_id)
        conflict = self.refused(lambda: self.submit_named("eval", job_name="other"))
        self.assertEqual(conflict.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", conflict.details())
        self.assertEqual(len(self.sbatch_calls()), 1)
