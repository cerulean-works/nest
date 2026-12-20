"""Per-call Slurm walltime: `@nest.remote(time=...)` and `ExecuteRequest.time`.

The SDK validates the time at decoration and sends it with `.remote()` and
`.submit()`; the Controller refuses an invalid one (`invalid_time`) before
anything is authorized, bounds it by `NEST_LIMIT_WALLTIME` before anything is
registered, reserves it and passes it as the worker's `sbatch --time`. Unset, the
Platform default applies and the request digest is unchanged.

The registry tests run against a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the
`FakeHpc` login node, reusing the admission-limit and detached fixtures.
"""

import uuid
from datetime import timedelta
from typing import cast
from unittest import mock

import cloudpickle
import grpc
import pytest
from fake_hpc import FakeHpc
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from test_admission_limits import LIMITS, _LimitsBase
from test_controller import controller_at_free_port
from test_detached import _Limited, payload

import nest
from nest import execution as execution_module
from nest.admission import SubmissionRequest, digest
from nest.backends.slurm import ENVIRONMENT_BUILD_TIME
from nest.config import AdmissionLimits, check_call_time, slurm_time_seconds
from nest.controller import ExecutionService
from nest.db._transaction import transaction
from nest.db.executions import ResolvedOption, request_digest
from nest.errors import ERROR_KIND_METADATA
from nest.proto import execution_pb2
from nest.remote import Resources, slurm_time

WORKER_SCRIPT = "project/scripts/worker.sbatch"


# SDK ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("2:00:00", "2:00:00"),
        ("120", "120"),
        ("1-00:00:00", "1-00:00:00"),
        ("35:00", "35:00"),
        (timedelta(hours=2), "2:00:00"),
        (timedelta(minutes=35), "0:35:00"),
        (timedelta(days=1, minutes=1), "1-00:01:00"),
        (timedelta(seconds=1.5), "0:00:02"),  # rounded up, never shortened
    ],
)
def test_time_is_accepted_at_decoration(given, sent):
    @nest.remote(gpu=1, time=given)
    def fn():
        return 1

    assert fn.resources == Resources(gpu=1, time=sent)
    assert slurm_time_seconds(sent) is not None
    assert fn() == 1  # still local


@pytest.mark.parametrize(
    "given",
    [
        "0",
        "00:00:00",
        "UNLIMITED",
        "INFINITE",
        "",
        "abc",
        " 2:00:00",
        "2:00:00\n",
        "2h",
        "١٢٠",  # Arabic-Indic digits: \d matches them, sbatch does not
        "1" * 40,
        timedelta(0),
        timedelta(seconds=-5),
    ],
)
def test_invalid_time_is_refused_at_decoration(given):
    with pytest.raises(ValueError, match="time"):
        nest.remote(time=given)


@pytest.mark.parametrize("given", [120, 2.0, True, b"2:00:00"])
def test_time_of_another_type_is_refused(given):
    # An int is refused rather than guessed as minutes or seconds.
    with pytest.raises(TypeError, match="time"):
        nest.remote(time=cast(str, given))
    with pytest.raises(TypeError, match="time"):
        Resources(time=cast(str, given))


def test_unset_time_keeps_the_platform_default():
    @nest.remote(gpu=1)
    def fn():
        return 1

    assert fn.resources.time is None


def test_validators_agree():
    assert check_call_time("1-00:00:00") == "1-00:00:00"
    assert slurm_time("90") == "90"
    with pytest.raises(ValueError):
        check_call_time("0")


def _captured_submission(monkeypatch, remote_function, key=None):
    sent = []
    monkeypatch.setattr(
        execution_module,
        "_send_submission",
        lambda config, request, key, *a, **k: sent.append((request, key)),
    )
    monkeypatch.setattr(execution_module, "load_client_config", lambda: mock.Mock(address="x"))
    if key is None:
        remote_function.submit()
    else:
        remote_function.submit_with_key(key)
    [(request, used_key)] = sent
    return request, used_key


def test_submit_and_submit_with_key_carry_the_time(monkeypatch):
    @nest.remote(gpu=1, time=timedelta(minutes=35))
    def evaluate():
        return 1

    request, _ = _captured_submission(monkeypatch, evaluate)
    assert (request.gpu, request.time) == (1, "0:35:00")
    request, key = _captured_submission(monkeypatch, evaluate, key="eval-2026-12-06")
    assert (request.time, key) == ("0:35:00", "eval-2026-12-06")

    @nest.remote(gpu=1)
    def unbounded():
        return 1

    request, _ = _captured_submission(monkeypatch, unbounded)
    assert request.time == ""


# Controller without the registry (legacy Slurm path), end to end ------------------


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


@pytest.fixture
def start(monkeypatch, hpc):
    from contextlib import ExitStack

    with ExitStack() as stack:

        def run(**settings):
            _, stub, address = stack.enter_context(
                controller_at_free_port(**{**hpc.controller_settings(), **settings})
            )
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield run


def _workers(hpc):
    return [
        call for call in hpc.calls("sbatch") if call["script"].endswith("scripts/worker.sbatch")
    ]


def test_remote_passes_the_time_as_sbatch_time(start, hpc):
    start(NEST_SLURM_TIME="00:05:00")

    @nest.remote(time="1:30:00")
    def evaluate():
        return "done"

    @nest.remote()
    def quick():
        return "quick"

    assert evaluate.remote() == "done"
    assert quick.remote() == "quick"
    first, second = _workers(hpc)
    assert "--time=1:30:00" in first["flags"]
    assert "--time=00:05:00" not in first["flags"]
    # Unset: the Platform default, as before.
    assert "--time=00:05:00" in second["flags"]


@pytest.mark.parametrize("time", ["0", "UNLIMITED", "abc", "١٢٠", " 10"])
def test_controller_refuses_an_invalid_time_before_anything_is_sent(start, hpc, time):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        stub.Execute(
            execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((lambda: 1, (), {})), time=time),
            timeout=30,
        )
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "invalid_time"
    assert "nothing was submitted" in (error.details() or "")
    assert hpc.calls("sbatch") == []


# Request digest and compatibility ---------------------------------------------------


def _submission(request: execution_pb2.ExecuteRequest, *, detached=False) -> SubmissionRequest:
    service = ExecutionService(mock.Mock(), executor="slurm")
    context = mock.Mock()
    context.invocation_metadata.return_value = ()
    return service._execution_submission(request, context, detached=detached)


def test_digest_of_a_call_without_time_is_unchanged():
    request = execution_pb2.ExecuteRequest(payload=b"payload", gpu=1, cpu=2)
    options = _submission(request).requested_options()
    # Exactly the options (and so the digest) recorded before the field existed.
    before = {"gpu": 1, "cpu": 2, "source_digest": digest(b"payload")}
    assert options == before
    assert request_digest("execution", options) == request_digest("execution", before)
    # Computed on the base revision (1952b5d), before ExecuteRequest.time existed.
    assert (
        request_digest("execution", options).hex()
        == "583ce3d887fcc9765651665a1c0335d9f66b60f9ce4e488fa68883457d309c2f"
    )


def test_time_is_part_of_the_digest_only_when_set():
    timed = _submission(execution_pb2.ExecuteRequest(payload=b"p", time="2:00:00"))
    untimed = _submission(execution_pb2.ExecuteRequest(payload=b"p"))
    assert timed.time == "2:00:00" and untimed.time is None
    assert timed.requested_options()["time"] == "2:00:00"
    assert "time" not in untimed.requested_options()
    assert request_digest("execution", timed.requested_options()) != request_digest(
        "execution", untimed.requested_options()
    )


def _old_execute_request_class():
    """`ExecuteRequest` as a Controller before field 7 compiled it."""
    proto = descriptor_pb2.FileDescriptorProto()  # ty: ignore[missing-attribute]
    execution_pb2.DESCRIPTOR.CopyToProto(proto)
    old = next(m for m in proto.message_type if m.name == "ExecuteRequest")
    kept = [f for f in old.field if f.number != 7]
    del old.field[:]
    old.field.extend(kept)
    # Its own pool: no clash with the real ExecuteRequest.
    pool = descriptor_pool.DescriptorPool()  # ty: ignore[possibly-missing-implicit-call]
    pool.Add(proto)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("nest.ExecuteRequest"))


def test_an_older_controller_ignores_the_field():
    """A Controller older than field 7 parses the request and drops the time: its job
    gets the Platform default (documented in detached-executions.md)."""
    sent = execution_pb2.ExecuteRequest(payload=b"p", gpu=1, cpu=2, nodes=0, time="2:00:00")
    old = _old_execute_request_class().FromString(sent.SerializeToString())
    assert (old.payload, old.gpu, old.cpu) == (b"p", 1, 2)
    assert not hasattr(old, "time")


# Registry-backed Controller with admission limits -----------------------------------


class RegistryWalltimeTests(_LimitsBase):
    """`LIMITS.walltime_seconds` is one hour; the Platform default is 00:05:00."""

    def call(self, time="", **extra):
        response = self.stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 42, (), {})), time=time
            ),
            timeout=60,
            metadata=self.metadata(**extra),
        )
        return cloudpickle.loads(response.result)

    def latest(self):
        [attempt] = self.attempts()[-1:]
        reservation = self.registry.reservation(attempt["id"])
        assert reservation is not None
        return attempt, reservation

    def test_time_is_reserved_recorded_and_passed_to_sbatch(self):
        self.assertEqual(self.call(time="00:35:00"), 42)
        [worker] = self.sbatch_calls()
        self.assertIn("--time=00:35:00", worker["flags"])
        self.assertNotIn("--time=00:05:00", worker["flags"])
        attempt, reservation = self.latest()
        self.assertEqual(reservation["walltime_seconds"], 35 * 60)
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertEqual(execution["requested_options"]["time"], "00:35:00")
        [admitted] = [
            e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"
        ]
        self.assertEqual(admitted.details["walltime_seconds"], 35 * 60)
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        self.assertEqual(
            recorded.options["time"],
            ResolvedOption.requested("00:35:00", default="00:05:00", default_source="platform"),
        )

    def test_unset_time_uses_the_platform_default(self):
        self.assertEqual(self.call(), 42)
        [worker] = self.sbatch_calls()
        self.assertIn("--time=00:05:00", worker["flags"])
        _, reservation = self.latest()
        self.assertEqual(reservation["walltime_seconds"], 300)
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("time", execution["requested_options"])

    def test_time_above_the_limit_is_refused_with_nothing_registered_or_sent(self):
        for time in ("1:00:01", "2:00:00", "1-00:00:00"):
            with self.subTest(time):
                error = self.refused(lambda time=time: self.call(time=time))
                self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
                self.assertIn("limit_walltime", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])
        denied = [e for e in self.audit.events(event="execution.admit") if e.outcome == "denied"]
        self.assertEqual([e.reason for e in denied], ["limit_walltime"] * 3)
        self.assertEqual({e.details["limit"] for e in denied}, {LIMITS.walltime_seconds})
        self.assertEqual(sorted(e.details["requested"] for e in denied), [3601, 7200, 86_400])

    def test_exactly_the_limit_is_admitted(self):
        self.assertEqual(self.call(time="60"), 42)
        self.assertIn("--time=60", self.sbatch_calls()[0]["flags"])

    def test_a_project_walltime_limit_bounds_the_time_under_either_policy(self):
        # F02c: a Project's own limit is below NEST_LIMIT_WALLTIME (one hour here)
        # and, unlike the deployment's, is enforced under the slurm policy too.
        with transaction(self.db, None, "test limit") as cursor:
            cursor.execute(
                "INSERT INTO project_usage_limits (project_id, platform_id, limit_name, value) "
                "VALUES (%s, NULL, 'walltime_seconds', 1800)",
                (self.project,),
            )
        slurm = self.limited_admission(limits=AdmissionLimits(policy="slurm"))
        for policy, admission in (("bounded", None), ("slurm", slurm)):
            with self.subTest(policy):
                if admission is not None:
                    self.stub = self.serve(admission)
                error = self.refused(lambda: self.call(time="00:35:00"))
                self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
                self.assertIn("limit_walltime", error.details())
                self.assert_nothing_sent()
        self.assertEqual(self.call(time="00:30:00"), 42)
        self.assertIn("--time=00:30:00", self.sbatch_calls()[0]["flags"])

    def test_invalid_time_is_refused_before_authorization(self):
        for time in ("0", "UNLIMITED", "1:2:3:4"):
            with self.subTest(time):
                error = self.refused(lambda time=time: self.call(time=time))
                self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertEqual(
                    dict(error.trailing_metadata())[ERROR_KIND_METADATA], "invalid_time"
                )
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.audit.events(event="execution.admit"), [])

    def test_environment_build_keeps_its_own_limit(self):
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})), time="00:50:00"
        )
        request.environment.CopyFrom(
            execution_pb2.EnvironmentFiles(
                pyproject_toml=b'[project]\nname = "demo"\nversion = "0"\n'
                b'requires-python = ">=3.10"\n',
                uv_lock=b"version = 1\n",
            )
        )
        response = self.stub.Execute(request, timeout=60, metadata=self.metadata())
        self.assertEqual(cloudpickle.loads(response.result), 42)
        build, worker = self.sbatch_calls()
        self.assertNotIn("--time=00:50:00", build["flags"])
        self.assertIn("--time=00:50:00", worker["flags"])
        _, reservation = self.latest()
        build_seconds = slurm_time_seconds(ENVIRONMENT_BUILD_TIME) or 0
        self.assertEqual(reservation["walltime_seconds"], max(50 * 60, build_seconds))


class DetachedWalltimeTests(_Limited):
    """`.submit()` with a long time: accepted, reserved and run without the client."""

    def submit_timed(self, key, time="1:00:00", func=lambda: 42):
        return self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(func), time=time),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=key),
        )

    def test_detached_submission_runs_with_its_time(self):
        status = self.submit_timed("eval-35m", time="00:35:00")
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertIn("--time=00:35:00", worker["flags"])
        done = self.get(status.execution_id)
        self.assertEqual(done.state, "SUCCEEDED")
        self.assertEqual(cloudpickle.loads(self.result(status.execution_id).result), 42)
        [reservation] = self.sql("SELECT walltime_seconds FROM execution_reservations")
        self.assertEqual(reservation["walltime_seconds"], 35 * 60)

    def test_the_same_key_with_another_time_is_a_conflict(self):
        first = self.submit_timed("eval")
        self.idle()
        again = self.submit_timed("eval")
        self.assertEqual(again.execution_id, first.execution_id)
        conflict = self.refused(lambda: self.submit_timed("eval", time="00:30:00"))
        self.assertEqual(conflict.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", conflict.details())
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_the_default_limit_admits_a_time_of_one_day(self):
        # Pins the upgrade note: without NEST_LIMIT_WALLTIME set, a user may
        # choose up to the one-day default, not only NEST_SLURM_TIME.
        self.submit_timed(uuid.uuid4().hex, time="1-00:00:00")
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertIn("--time=1-00:00:00", worker["flags"])

    def test_time_above_the_default_limit_is_refused_before_acceptance(self):
        # The default NEST_LIMIT_WALLTIME is one day.
        refused = self.refused(lambda: self.submit_timed(uuid.uuid4().hex, time="1-00:00:01"))
        self.assertEqual(refused.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("limit_walltime", refused.details())
        self.assertEqual(self.attempts(), [])
        self.assertEqual(self.sbatch_calls(), [])
