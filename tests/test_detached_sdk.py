"""The SDK's detached execution handle (C03) against a scripted in-process Controller."""

import json
import logging
import os
import tempfile
import uuid
import warnings
from concurrent import futures
from types import SimpleNamespace
from unittest import mock

import cloudpickle
import grpc
import pytest

import nest
from nest.errors import (
    ExecutionCancelledError,
    ExecutionFailedError,
    ExecutionOutcomeUnknownError,
    RemoteExecutionError,
    SubmissionNotAcknowledgedError,
)
from nest.execution import NO_MESSAGE_SHOWN, Execution, PackageDownload, RebuildNotice
from nest.package_status import EnvironmentRebuildWarning
from nest.proto import execution_pb2, execution_pb2_grpc

EXECUTION_ID = uuid.uuid4().hex


def status(state, **fields):
    terminal = state in ("SUCCEEDED", "FAILED", "CANCELLED")
    ack = fields.pop("acknowledgement", "CONFIRMED" if state != "PREPARING" else "ACCEPTED")
    return execution_pb2.ExecutionStatus(
        execution_id=EXECUTION_ID, state=state, acknowledgement=ack, terminal=terminal, **fields
    )


class ScriptedController(execution_pb2_grpc.ExecutionServiceServicer):
    def __init__(self):
        self.submissions = []
        self.unavailable_first = 0
        self.states = [status("SUCCEEDED", slurm_job_id=7)]
        self.result = cloudpickle.dumps(42)
        self.cancels = 0
        self.drop_before_accept = 0
        self.refuse_next = []
        self.refuse_repeat = []
        self.senders = []
        self.accepted_by = {}
        self.token_users = {}
        self.lose_reply_first = 0
        self.accepted = {}
        self.lookups = []
        self.trailing: tuple[tuple[str, str], ...] = ()

    def SubmitExecution(self, request, context):
        metadata = dict(context.invocation_metadata())
        key = metadata.get("x-nest-idempotency-key")
        self.submissions.append((key, request.payload))
        self.senders.append(metadata.get("authorization"))
        if self.drop_before_accept:
            self.drop_before_accept -= 1
            context.abort(grpc.StatusCode.UNAVAILABLE, "never reached the Controller")
        if self.refuse_next:
            code = self.refuse_next.pop(0)
            context.abort(code, "refused before the Controller looked at the key")
        if key in self.accepted and self.refuse_repeat:
            code = self.refuse_repeat.pop(0)
            context.abort(code, "a resend refused before the Controller looked at the key")
        self.accepted.setdefault(key, EXECUTION_ID)
        # The real registry scopes a key to its Project and submitting User.
        sender = metadata.get("authorization")
        owner = self.token_users.get(sender, sender)
        self.accepted_by.setdefault((owner, key), EXECUTION_ID)
        if self.lose_reply_first:
            self.lose_reply_first -= 1
            context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, "reply lost after acceptance")
        if self.unavailable_first:
            self.unavailable_first -= 1
            context.abort(grpc.StatusCode.UNAVAILABLE, "reply lost")
        if self.trailing:
            context.set_trailing_metadata(self.trailing)
        return status("PREPARING")

    def GetExecution(self, request, context):
        if request.idempotency_key:
            self.lookups.append(dict(context.invocation_metadata()).get("x-nest-project-id"))
            if request.idempotency_key not in self.accepted:
                context.abort(grpc.StatusCode.NOT_FOUND, "Execution not found")
            return status("RUNNING")
        assert request.execution_id == EXECUTION_ID
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def GetExecutionResult(self, request, context):
        return execution_pb2.ExecuteResponse(result=self.result)

    def CancelExecution(self, request, context):
        self.cancels += 1
        return execution_pb2.CancelExecutionResponse(
            outcome="CANCEL_REQUESTED", signalled=True, execution=status("RUNNING")
        )


@pytest.fixture
def controller():
    servicer = ScriptedController()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    environ = {k: v for k, v in os.environ.items() if not k.startswith("NEST_")}
    with tempfile.TemporaryDirectory() as home:
        environ.update(
            HOME=home,
            XDG_CONFIG_HOME=home,
            NEST_CONTROLLER_ADDRESS=f"127.0.0.1:{port}",
            NEST_PROJECT_ID=str(uuid.uuid4()),
        )
        with (
            mock.patch.dict(os.environ, environ, clear=True),
            mock.patch("nest.execution.time.sleep"),
        ):
            yield servicer
    server.stop(None)


@nest.remote(cpu=1)
def double(x):
    return x * 2


def test_submit_returns_a_handle_and_result_waits(controller):
    controller.states = [status("PREPARING"), status("RUNNING"), status("SUCCEEDED")]
    job = double.submit(21)
    assert isinstance(job, nest.Execution)
    assert job.id == EXECUTION_ID
    assert job.result() == 42
    [(key, payload)] = controller.submissions
    assert key and key.startswith("nest-submit-")
    func, args, kwargs = cloudpickle.loads(payload)
    assert (func(*args, **kwargs), args) == (42, (21,))


def test_a_submission_to_a_platform_without_compute_network_warns_once(controller):
    """#435: the Controller's `nest-compute-network: none`, once per Controller."""
    from nest import client as nest_client
    from nest.compute_network import COMPUTE_NETWORK_METADATA, NoComputeNetworkWarning

    controller.trailing = ((COMPUTE_NETWORK_METADATA, "none"),)
    with mock.patch.object(nest_client, "_warned_offline", set()):
        with pytest.warns(NoComputeNetworkWarning, match="no internet access"):
            double.submit(21)
        with warnings.catch_warnings():
            warnings.simplefilter("error", NoComputeNetworkWarning)
            double.submit(22)


def test_a_submission_to_a_full_platform_does_not_warn(controller):
    from nest import client as nest_client
    from nest.compute_network import NoComputeNetworkWarning

    with mock.patch.object(nest_client, "_warned_offline", set()), warnings.catch_warnings():
        warnings.simplefilter("error", NoComputeNetworkWarning)
        assert double.submit(21).id == EXECUTION_ID


def test_a_lost_reply_is_resent_with_the_same_key(controller):
    controller.unavailable_first = 2
    job = double.submit(1)
    assert job.id == EXECUTION_ID
    keys = {key for key, _ in controller.submissions}
    assert len(controller.submissions) == 3 and len(keys) == 1


def test_each_submission_has_its_own_key(controller):
    double.submit(1)
    double.submit(2)
    assert len({key for key, _ in controller.submissions}) == 2


def interconnect_report():
    """A full `ExecutionInterconnect` message as the Controller sends it."""
    return execution_pb2.ExecutionInterconnect(
        status="WARN",
        reason="uncorrected ECC errors are reported",
        reason_code="ecc_uncorrected",
        mode="fail",
        node_count=2,
        recorded_at="2026-01-02T03:04:06+00:00",
        started_at="2026-01-02T03:04:05+00:00",
        finished_at="2026-01-02T03:04:06+00:00",
        platform_id="nano4",
        slurm_job_id="4242",
        image_sha256="ab" * 32,
        nodes=[
            execution_pb2.ExecutionInterconnectNode(
                node=0,
                status="WARN",
                reason="uncorrected ECC errors are reported",
                reason_code="ecc_uncorrected",
                started_at="2026-01-02T03:04:05+00:00",
                finished_at="2026-01-02T03:04:06+00:00",
                devices=["uverbs0"],
                hcas=[
                    execution_pb2.ExecutionInterconnectHca(
                        name="mlx5_0",
                        ports=[
                            execution_pb2.ExecutionInterconnectPort(
                                port="1",
                                state="ACTIVE",
                                link_layer="InfiniBand",
                                rate="400 Gb/sec (4X NDR)",
                            )
                        ],
                    )
                ],
                verbs_loaded=True,
                verbs_devices=["mlx5_0"],
                node_gpus=8,
                gpu=execution_pb2.ExecutionInterconnectGpu(
                    requested=1,
                    expected=1,
                    count=1,
                    driver="570.86.15",
                    cuda="13.2",
                    visible=["0"],
                    models=["NVIDIA H100 80GB HBM3"],
                    names=["NVIDIA H100 80GB HBM3"],
                ),
                ecc=execution_pb2.ExecutionInterconnectEcc(
                    readable=True, uncorrected=1, corrected=2
                ),
                xid=execution_pb2.ExecutionInterconnectXid(readable=True, errors=0, codes=[]),
                nvlink=execution_pb2.ExecutionInterconnectNvlink(
                    readable=True, links=18, active=17
                ),
                peermem=execution_pb2.ExecutionInterconnectPeermem(readable=True, loaded=True),
                checks={"gpu_visibility": "PASS", "ecc": "WARN"},
                libraries=[
                    execution_pb2.ExecutionInterconnectLibrary(
                        name="libnccl.so.2", loaded=True, version="2.21.5"
                    ),
                    execution_pb2.ExecutionInterconnectLibrary(
                        name="libibverbs.so.1", loaded=True, providers=["libmlx5-rdmav34.so"]
                    ),
                ],
                nccl_env=["NCCL_DEBUG", "NCCL_IB_DISABLE"],
            ),
            execution_pb2.ExecutionInterconnectNode(
                node=1,
                status="PASS",
                reason="all applicable checks passed",
                reason_code="all_passed",
            ),
        ],
    )


def normalized_interconnect():
    """The normalized dict shape `ExecutionStatus.interconnect` exposes."""
    return {
        "status": "WARN",
        "reason": "uncorrected ECC errors are reported",
        "reason_code": "ecc_uncorrected",
        "mode": "fail",
        "node_count": 2,
        "recorded_at": "2026-01-02T03:04:06+00:00",
        "started_at": "2026-01-02T03:04:05+00:00",
        "finished_at": "2026-01-02T03:04:06+00:00",
        "platform_id": "nano4",
        "slurm_job_id": "4242",
        "image_sha256": "ab" * 32,
        "dropped_values": 0,
        "nodes": [
            {
                "node": 0,
                "status": "WARN",
                "reason": "uncorrected ECC errors are reported",
                "reason_code": "ecc_uncorrected",
                "started_at": "2026-01-02T03:04:05+00:00",
                "finished_at": "2026-01-02T03:04:06+00:00",
                "devices": ["uverbs0"],
                "hcas": [
                    {
                        "name": "mlx5_0",
                        "ports": [
                            {
                                "port": "1",
                                "state": "ACTIVE",
                                "link_layer": "InfiniBand",
                                "rate": "400 Gb/sec (4X NDR)",
                            }
                        ],
                    }
                ],
                "verbs": {"loaded": True, "devices": ["mlx5_0"]},
                "node_gpus": 8,
                "gpu": {
                    "requested": 1,
                    "visible": ["0"],
                    "expected": 1,
                    "count": 1,
                    "driver": "570.86.15",
                    "cuda": "13.2",
                    "models": ["NVIDIA H100 80GB HBM3"],
                    "names": ["NVIDIA H100 80GB HBM3"],
                },
                "ecc": {"readable": True, "uncorrected": 1, "corrected": 2},
                "xid": {"readable": True, "errors": 0, "codes": []},
                "nvlink": {
                    "readable": True,
                    "links": 18,
                    "active": 17,
                },
                "peermem": {"readable": True, "loaded": True},
                "checks": {"gpu_visibility": "PASS", "ecc": "WARN"},
                "libraries": {
                    "libnccl.so.2": {"loaded": True, "version": "2.21.5"},
                    "libibverbs.so.1": {"loaded": True, "providers": ["libmlx5-rdmav34.so"]},
                },
                "nccl_env": ["NCCL_DEBUG", "NCCL_IB_DISABLE"],
            },
            {
                "node": 1,
                "status": "PASS",
                "reason": "all applicable checks passed",
                "reason_code": "all_passed",
                "started_at": None,
                "finished_at": None,
                "devices": [],
                "hcas": [],
                "verbs": {"loaded": False, "devices": []},
                "node_gpus": None,
                "gpu": {
                    "requested": None,
                    "visible": [],
                    "expected": None,
                    "count": None,
                    "driver": None,
                    "cuda": None,
                    "models": [],
                    "names": [],
                },
                "ecc": {"readable": False, "uncorrected": None, "corrected": None},
                "xid": {"readable": False, "errors": None, "codes": []},
                "nvlink": {"readable": False, "links": None, "active": None},
                "peermem": {"readable": False, "loaded": None},
                "checks": {},
                "libraries": {},
                "nccl_env": [],
            },
        ],
    }


def test_status_exposes_the_interconnect_report_and_keeps_it_json_ready(controller):
    controller.states = [
        status(
            "SUCCEEDED",
            exit_code_known=True,
            outcome="returned",
            interconnect=interconnect_report(),
        )
    ]
    seen = Execution.attach(EXECUTION_ID).status()
    assert seen.interconnect == normalized_interconnect()
    payload = seen.as_dict()
    assert payload["succeeded"] is True
    assert payload["interconnect"] == normalized_interconnect()
    serialized = json.dumps(payload)
    for key in ("hostname", "interfaces", "topology", '"image"'):
        assert key not in serialized
    assert "NCCL_DEBUG=WARN" not in serialized
    json.dumps(payload)
    controller.states = [status("SUCCEEDED", exit_code_known=True, outcome="returned")]
    assert Execution.attach(EXECUTION_ID).status().interconnect is None


@pytest.mark.parametrize(
    ("state", "fields", "error"),
    [
        ("FAILED", {"error_kind": "slurm_job_failed"}, ExecutionFailedError),
        ("CANCELLED", {}, ExecutionCancelledError),
        (
            "UNKNOWN",
            {"error_kind": "submission_unknown", "acknowledgement": "UNKNOWN"},
            ExecutionOutcomeUnknownError,
        ),
    ],
)
def test_executions_without_a_result_raise_typed_errors(controller, state, fields, error):
    controller.states = [status(state, **fields)]
    with pytest.raises(error) as caught:
        Execution.attach(EXECUTION_ID).result()
    assert caught.value.execution_id == EXECUTION_ID
    assert caught.value.state == state


def test_a_failure_message_is_shown_or_the_absence_is_noted(controller):
    # An empty message is a Slurm failure with none or a withheld one: neither is a colon.
    controller.states = [status("FAILED", error_kind="slurm_job_failed")]
    with pytest.raises(ExecutionFailedError) as caught:
        Execution.attach(EXECUTION_ID).result()
    assert str(caught.value) == (
        f"Execution {EXECUTION_ID} failed: slurm_job_failed ({NO_MESSAGE_SHOWN})"
    )
    controller.states = [status("FAILED", error_kind="slurm_job_failed", error_message="OOM")]
    with pytest.raises(ExecutionFailedError) as caught:
        Execution.attach(EXECUTION_ID).result()
    assert str(caught.value) == f"Execution {EXECUTION_ID} failed: slurm_job_failed: OOM"


def test_a_function_that_raised_raises_its_remote_error(controller):
    controller.states = [status("FAILED", error_kind="remote_application_error")]
    controller.result = cloudpickle.dumps(
        {"__nest_remote_error_v1__": True, "type": "ValueError", "message": "no", "traceback": "tb"}
    )
    with pytest.raises(RemoteExecutionError):
        Execution.attach(EXECUTION_ID).result()


def test_wait_times_out_without_cancelling(controller):
    controller.states = [status("RUNNING")]
    with pytest.raises(TimeoutError):
        Execution.attach(EXECUTION_ID).wait(timeout=0)
    assert controller.cancels == 0


def test_cancel_reports_what_the_controller_did(controller):
    outcome = Execution.attach(EXECUTION_ID).cancel()
    assert (outcome.outcome, outcome.signalled, outcome.status.state) == (
        "CANCEL_REQUESTED",
        True,
        "RUNNING",
    )


def test_attach_validates_the_id():
    with pytest.raises(ValueError):
        Execution.attach("../etc")


def test_all_replies_lost_after_acceptance_is_recovered_without_a_second_run(controller):
    controller.unavailable_first = 4  # every reply to the first send and its resends
    with pytest.raises(SubmissionNotAcknowledgedError) as caught:
        double.submit(1)
    key = caught.value.idempotency_key
    assert set(controller.accepted) == {key}
    recovered = caught.value.recover()
    assert recovered.id == EXECUTION_ID
    # Recovery resent the identical request (same bytes, same digest), same key.
    assert {k for k, _ in controller.submissions} == {key}
    assert len({p for _, p in controller.submissions}) == 1
    assert set(controller.accepted) == {key}
    # A restarted process looks it up, or submits it again under the key.
    found = Execution.find(key)
    assert found is not None and found.id == EXECUTION_ID
    assert double.submit_with_key(key, 1).id == EXECUTION_ID
    assert set(controller.accepted) == {key}


def test_recover_keeps_the_key_while_the_controller_stays_silent(controller):
    controller.unavailable_first = 100
    with pytest.raises(SubmissionNotAcknowledgedError) as caught:
        double.submit(1)
    with pytest.raises(SubmissionNotAcknowledgedError) as again:
        caught.value.recover()
    assert again.value.idempotency_key == caught.value.idempotency_key


def test_recover_resends_the_same_key_when_nothing_was_accepted(controller):
    controller.drop_before_accept = 10
    with pytest.raises(SubmissionNotAcknowledgedError) as caught:
        double.submit(1)
    assert controller.accepted == {}
    controller.drop_before_accept = 0
    recovered = caught.value.recover()
    assert recovered.id == EXECUTION_ID
    assert set(controller.accepted) == {caught.value.idempotency_key}
    assert {key for key, _ in controller.submissions} == {caught.value.idempotency_key}


def test_find_is_scoped_to_the_project_and_misses_cleanly(controller):
    assert Execution.find("never-submitted") is None
    assert controller.lookups == [os.environ["NEST_PROJECT_ID"]]
    with pytest.raises(ValueError):
        Execution.find("has space")
    with pytest.raises(ValueError):
        double.submit_with_key("", 1)


@pytest.mark.parametrize(
    "refusal", [grpc.StatusCode.RESOURCE_EXHAUSTED, grpc.StatusCode.PERMISSION_DENIED]
)
def test_a_later_refusal_never_erases_an_earlier_ambiguous_acceptance(controller, refusal):
    # The first send is accepted but its reply is lost; the resend is refused
    # before the key is looked at (a gateway rate limit, an expired sign-in).
    controller.lose_reply_first = 1
    controller.refuse_repeat = [refusal]
    with pytest.raises(SubmissionNotAcknowledgedError) as caught:
        double.submit(1)
    key = caught.value.idempotency_key
    assert set(controller.accepted) == {key}
    # A refused recover() still keeps the uncertainty and the key.
    controller.refuse_repeat = [grpc.StatusCode.RESOURCE_EXHAUSTED]
    with pytest.raises(SubmissionNotAcknowledgedError) as again:
        caught.value.recover()
    assert again.value.idempotency_key == key
    recovered = again.value.recover()
    assert recovered.id == EXECUTION_ID
    assert {k for k, _ in controller.submissions} == {key}
    assert set(controller.accepted) == {key}


def test_a_refusal_with_no_earlier_ambiguity_is_raised_as_is(controller):
    controller.refuse_next = [grpc.StatusCode.RESOURCE_EXHAUSTED]
    with pytest.raises(grpc.RpcError) as caught:
        double.submit(1)
    assert not isinstance(caught.value, SubmissionNotAcknowledgedError)
    assert controller.accepted == {}


def test_an_argument_named_idempotency_key_reaches_the_function(controller):
    @nest.remote()
    def charge(order, idempotency_key=None):
        return order, idempotency_key

    charge.submit("o1", idempotency_key="pay-123")
    charge.submit_with_key("nest-key", "o2", idempotency_key="pay-456")
    calls = [cloudpickle.loads(p) for _, p in controller.submissions]
    assert [kwargs for _, _, kwargs in calls] == [
        {"idempotency_key": "pay-123"},
        {"idempotency_key": "pay-456"},
    ]
    assert controller.submissions[1][0] == "nest-key"
    assert controller.submissions[0][0].startswith("nest-submit-")


def test_recovery_is_never_sent_as_another_signed_in_user(controller):
    alice = SimpleNamespace(access_token="token-a", user_id="user-a")
    bob = SimpleNamespace(access_token="token-b", user_id="user-b")
    signed_in = {"session": alice}
    controller.token_users = {
        "Bearer token-a": "user-a",
        "Bearer token-a2": "user-a",
        "Bearer token-b": "user-b",
    }
    with mock.patch("nest.execution._session", lambda config, interactive: signed_in["session"]):
        controller.lose_reply_first = 1
        controller.refuse_repeat = [grpc.StatusCode.UNAVAILABLE] * 10
        with pytest.raises(SubmissionNotAcknowledgedError) as caught:
            double.submit(1)
        key = caught.value.idempotency_key
        assert set(controller.accepted_by) == {("user-a", key)}
        controller.refuse_repeat = []
        # The local sign-in switches to another User of the same Project.
        signed_in["session"] = bob
        sent = len(controller.submissions)
        with pytest.raises(SubmissionNotAcknowledgedError) as refused:
            caught.value.recover()
        assert "Sign in as the original Nest User" in str(refused.value)
        assert refused.value.idempotency_key == key
        assert len(controller.submissions) == sent  # nothing sent as Bob
        assert "Bearer token-b" not in controller.senders
        # Back as Alice (a refreshed token of her session is fine): exactly one.
        signed_in["session"] = SimpleNamespace(access_token="token-a2", user_id="user-a")
        assert refused.value.recover().id == EXECUTION_ID
        assert [k for _, k in controller.accepted_by] == [key]


def test_the_key_is_logged_and_kept_on_an_interrupt(controller, caplog):
    controller.unavailable_first = 1
    import nest.execution as execution_module

    with (
        caplog.at_level(logging.WARNING, logger="nest.execution"),
        mock.patch.object(execution_module.time, "sleep", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt) as interrupted,
    ):
        double.submit(1)
    [(key, _)] = controller.submissions
    assert any(key in record.getMessage() for record in caplog.records)
    assert any(key in note for note in getattr(interrupted.value, "__notes__", []))


def test_status_has_the_packages_of_a_run_and_warns_of_its_notice_once(controller):
    env = uuid.uuid4().hex * 2
    notice = execution_pb2.RebuildNotice(
        environment_id=env, packages=3, names=("inner", "demo", "a\x1b[31m")
    )
    download = execution_pb2.PackageDownload(phase="downloading", files=40, files_done=12, bytes=0)
    waiting = execution_pb2.PackageDownload(phase="waiting")
    controller.states = [
        status("PREPARING", package_download=download),
        status("PREPARING", package_download=waiting),
        status("SUCCEEDED", rebuild_notice=notice),
        status("SUCCEEDED", rebuild_notice=notice),
        status("SUCCEEDED"),  # Also an older Controller's answer.
    ]
    job = Execution.attach(EXECUTION_ID)
    for message, shown in (
        (download, PackageDownload("downloading", 40, 12, 0, 0)),
        (waiting, PackageDownload("waiting", None, 0, None, 0)),
    ):
        read = job.status()
        assert (read.package_download, read.rebuild_notice) == (shown, None)
        again = shown.to_proto()
        assert [again.HasField(f) for f in ("files", "bytes")] == [
            message.HasField(f) for f in ("files", "bytes")
        ]
    with pytest.warns(EnvironmentRebuildWarning, match="demo, inner and 1 more have") as caught:
        reads = [job.status() for _ in range(2)]
    assert [w.filename for w in caught] == [__file__]
    # Only valid names, sorted, and JSON-ready.
    assert reads[1].rebuild_notice == RebuildNotice(env, 3, ("demo", "inner"))
    assert json.loads(json.dumps(reads[1].as_dict()))["rebuild_notice"] == {
        "environment_id": env,
        "packages": 3,
        "names": ["demo", "inner"],
    }
    last = job.status().as_dict()
    assert (last["package_download"], last["rebuild_notice"]) == (None, None)
