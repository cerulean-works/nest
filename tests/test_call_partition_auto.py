"""Automatic partition placement, `partition="auto"` (E09, #193).

A Controller with the Execution Registry and a verified capability inventory lists
`partition_auto`. For a Project whose Slurm account the operator granted
`partition_auto` (migration 0036, `nest-db account allow-slurm-grant ...
partition_auto`), a call naming `partition="auto"` is placed by the Controller:
two fixed read-only queries (`sinfo`, `scontrol show partition`) on the attempt's
login node, candidates filtered by the inventory, the Project's partition and GPU
type grants, Slurm's limits and the Controller's own admission checks, then exactly
one `sbatch`: a native `--partition=p1,p2` list when the inventory verified it and
every candidate shares one contract, otherwise the preferred candidate. Nothing is
substituted, and anything that cannot be placed is refused before `sbatch`.

The tests run against a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the `FakeHpc`
login node. No real Slurm job runs.
"""

import dataclasses
import hashlib
import uuid
from datetime import UTC, datetime
from unittest import mock

import cloudpickle
import grpc
from fake_hpc import FakeHpc
from test_admission_limits import _LimitsBase
from test_call_partition import PARTITION_LIMITS, PLATFORM_SHAPE, _PartitionMixin
from test_detached import _Limited, payload

from nest.admission import PARTITION_AUTO_GRANT, RegistryAdmission
from nest.config import AUTO_PARTITION, PartitionPolicy
from nest.db._transaction import transaction
from nest.db.executions import ResolvedOption
from nest.db.limits import set_project_limit
from nest.gpu_types import parse_inventory
from nest.proto import execution_pb2

FAKE_IMAGE = "sha256:" + hashlib.sha256(b"fake apptainer image").hexdigest()
SIXTEEN = dataclasses.replace(PLATFORM_SHAPE, max_gpus=16, max_nodes=2)
AUTO_PARTITIONS = (
    PartitionPolicy("16gpus", SIXTEEN, max_time="2:00:00"),
    PartitionPolicy("h200b", SIXTEEN, max_time="2:00:00"),
    PartitionPolicy("cpu", dataclasses.replace(PLATFORM_SHAPE, max_gpus=1)),
)


def _document(**overrides):
    """`dev` (default) has typed `h100`; `16gpus` (preferred) and `h200b` both have
    typed `h200` on one shared work directory."""

    def h200(priority):
        return {
            "architecture": "x86_64",
            "runtimes": [FAKE_IMAGE],
            "workdir": "shared",
            "priority": priority,
            "gpu_types": {"h200": {"gres_type": "nvidia_h200", "max_gpus_per_node": 16}},
        }

    document = {
        "version": 9,
        "verified_at": datetime.now(UTC).isoformat(),
        "source": "change-77",
        "partitions": {
            "dev": {
                "architecture": "x86_64",
                "runtimes": [FAKE_IMAGE],
                "gpu_types": {"h100": {"gres_type": "nvidia_h100", "max_gpus_per_node": 8}},
            },
            "16gpus": h200(10),
            "h200b": h200(20),
        },
    }
    document.update(overrides)
    return document


SINFO = {
    "dev": "dev|up|4|64|512000|1-00:00:00|gpu:nvidia_h100:8(S:0-1)|(null)|idle",
    "16gpus": "16gpus|up|2|64|512000|2:00:00|gpu:nvidia_h200:16|(null)|mixed",
    "h200b": "h200b|up|2|64|512000|2:00:00|gpu:nvidia_h200:16|(null)|idle",
    "other": "other|up|9|64|512000|infinite|gpu:nvidia_h200:16|(null)|idle",
}
SCONTROL = (
    "PartitionName=dev State=UP MaxNodes=UNLIMITED MaxTime=1-00:00:00 AllowAccounts=ALL AllowQos=ALL\n"
    "PartitionName=16gpus State=UP MaxNodes=2 MaxTime=02:00:00 AllowAccounts=ALL AllowQos=ALL\n"
    "PartitionName=h200b State=UP MaxNodes=2 MaxTime=02:00:00 AllowAccounts=ALL AllowQos=ALL\n"
    "PartitionName=other State=UP MaxNodes=UNLIMITED MaxTime=UNLIMITED AllowAccounts=ALL AllowQos=ALL\n"
)


class _AutoMixin(_PartitionMixin):
    """Platform `nano` with `AUTO_PARTITIONS`, `_document()` as its inventory and the
    `SINFO`/`SCONTROL` view of Slurm. Project `alpha`'s default account `proj` is
    entitled to `16gpus` and `h200b`, granted `h200` on both and `h100` on `dev`, and
    holds the `partition_auto` grant."""

    hpc: FakeHpc

    def use_auto(self, document=None, **profile):
        self.use_partitions(partitions=AUTO_PARTITIONS)
        inventory = parse_inventory(document or _document(), "nano")
        self.profile = dataclasses.replace(self.profile, gpu_types=inventory, **profile)
        self.slurm_view()
        for partition in ("16gpus", "h200b"):
            self.entitle("proj", partition)
            self.grant_gpu_type("proj", partition, "h200")
        self.grant_gpu_type("proj", "dev", "h100")
        self.allow_auto()

    def slurm_view(self, **rows):
        view = {**SINFO, **rows}
        self.hpc.partitions("\n".join(row for row in view.values() if row) + "\n", SCONTROL)

    def grant_gpu_type(self, account, partition, gpu_type):
        self.accounts.allow_gpu_type(
            self.project,
            self.platform_id,
            account,
            partition,
            gpu_type,
            operator="ops-test",
            reason="auto placement tests",
        )

    def allow_auto(self, account="proj"):
        self.accounts.allow_slurm_grant(
            self.project,
            self.platform_id,
            account,
            *PARTITION_AUTO_GRANT,
            operator="ops-test",
            reason="auto placement tests",
        )

    def forbid_auto(self, account="proj"):
        self.accounts.forbid_slurm_grant(
            self.project,
            self.platform_id,
            account,
            *PARTITION_AUTO_GRANT,
            operator="ops-test",
            reason="auto placement tests",
        )


class RegistryAutoPlacementTests(_AutoMixin, _LimitsBase):
    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_auto()
        self.restart()

    def restart(self):
        self.admission = self.limited_admission()
        self.stub = self.serve(self.admission)

    def call(self, gpu=8, gpu_type="h200", time="", nodes=0, **extra):
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})),
            gpu=gpu,
            nodes=nodes,
            gpu_type=gpu_type,
            partition=AUTO_PARTITION,
            time=time,
        )
        # A distributed call (`nodes`) has its own RPC.
        rpc = self.stub.ExecuteDistributed if nodes else self.stub.Execute
        response = rpc(request, timeout=60, metadata=self.metadata(**extra))
        return cloudpickle.loads(response.result)

    def workers(self):
        return [c for c in self.sbatch_calls() if c["script"].endswith("scripts/worker.sbatch")]

    def recorded(self):
        [attempt] = self.attempts()[-1:]
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        return recorded

    def assert_refused_before_registration(self, call, code, kind):
        error = self.refused(call)
        self.assertEqual(error.code(), code, error.details())
        self.assertIn(f"[{kind}]", error.details())
        self.assertIn("othing was submitted", error.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])
        return error

    def get(self, execution_id):
        return self.stub.GetExecution(
            execution_pb2.ExecutionRef(execution_id=execution_id),
            timeout=30,
            metadata=self.metadata(),
        )

    def test_the_controller_lists_partition_auto_with_an_inventory(self):
        reply = self.stub.GetCapabilities(
            execution_pb2.CapabilitiesRequest(), timeout=30, metadata=self.metadata()
        )
        self.assertIn("partition_auto", reply.features)

    def test_a_single_preferred_candidate_is_submitted_once_and_recorded(self):
        self.assertEqual(self.call(), 42)
        self.assertEqual(len(self.hpc.calls("sinfo")), 1)
        [worker] = self.workers()
        self.assertEqual(len(self.sbatch_calls()), 1)
        self.assertIn("--partition=16gpus", worker["flags"])
        self.assertIn("--gpus-per-node=nvidia_h200:8", worker["flags"])
        self.assertIn("--account=proj", worker["flags"])
        recorded = self.recorded()
        self.assertEqual(
            recorded.options["partition"], ResolvedOption.defaulted("16gpus", "placement")
        )
        placement = recorded.options["partition_placement"].value
        self.assertEqual(placement["requested"]["partition"], "auto")
        self.assertEqual(placement["candidates"], ["16gpus", "h200b"])
        self.assertEqual(placement["submitted_partitions"], ["16gpus"])
        self.assertEqual(placement["mode"], "single")
        self.assertEqual(placement["inventory"]["version"], 9)
        self.assertEqual(placement["observation"]["source"], "sinfo+scontrol")
        reasons = {e["partition"]: e["reason"] for e in placement["exclusions"]}
        self.assertEqual(reasons, {"dev": "not_entitled", "other": "not_allowlisted"})
        [execution] = self.sql("SELECT execution_id, requested_options FROM executions")
        # The request digest keeps the request's own partition.
        self.assertEqual(execution["requested_options"]["partition"], "auto")
        status = self.get(execution["execution_id"])
        self.assertEqual(status.placement.mode, "single")
        self.assertEqual(list(status.placement.candidates), ["16gpus", "h200b"])
        self.assertEqual(list(status.placement.submitted_partitions), ["16gpus"])
        self.assertEqual(
            (status.placement.gpu_type, status.placement.gpu_type_origin), ("h200", "request")
        )
        # Partitions the operator did not approve or the Project may not use stay hidden.
        self.assertEqual(list(status.placement.exclusions), [])
        [admitted] = [
            e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"
        ]
        self.assertEqual(admitted.details["partition_origin"], "auto")
        self.assertEqual(admitted.details["placement_candidates"], "16gpus,h200b")

    def test_a_native_list_is_one_submission_holding_every_entitlement(self):
        self.use_auto(_document(native_multi_partition=True))
        self.restart()
        self.assertEqual(self.call(), 42)
        [worker] = self.workers()
        self.assertEqual(len(self.sbatch_calls()), 1)
        self.assertIn("--partition=16gpus,h200b", worker["flags"])
        self.assertEqual(
            [f for f in worker["flags"] if f.startswith("--gpus")],
            ["--gpus-per-node=nvidia_h200:8"],
        )
        recorded = self.recorded()
        self.assertEqual(recorded.options["partition"].value, "16gpus,h200b")
        self.assertEqual(recorded.options["partition_placement"].value["mode"], "native")

    def test_a_partition_admission_refuses_is_an_exclusion_not_a_refusal(self):
        # `h200b`'s own job shape holds at most 4 GPUs: admission excludes it before
        # the choice, and a native list never mixes shapes.
        partitions = (
            AUTO_PARTITIONS[0],
            PartitionPolicy("h200b", dataclasses.replace(SIXTEEN, max_gpus=4), max_time="2:00:00"),
            AUTO_PARTITIONS[2],
        )
        self.use_auto(_document(native_multi_partition=True))
        self.profile = dataclasses.replace(self.profile, partitions=partitions)
        self.restart()
        self.assertEqual(self.call(), 42)
        [worker] = self.workers()
        self.assertIn("--partition=16gpus", worker["flags"])
        placement = self.recorded().options["partition_placement"].value
        self.assertEqual(placement["candidates"], ["16gpus"])
        [excluded] = [e for e in placement["exclusions"] if e["partition"] == "h200b"]
        self.assertTrue(excluded["reason"].startswith("admission:"), excluded)

    def _sixteen_with(self, **shape):
        """`16gpus` with its own job shape defaults; `h200b` keeps `SIXTEEN`'s."""
        partitions = (
            PartitionPolicy("16gpus", dataclasses.replace(SIXTEEN, **shape), max_time="2:00:00"),
            *AUTO_PARTITIONS[1:],
        )
        self.profile = dataclasses.replace(self.profile, partitions=partitions)

    def test_each_partition_is_checked_with_the_allocation_it_would_get(self):
        # 8 x 100000M of `16gpus`'s own default memory exceeds its 512000M nodes.
        self._sixteen_with(memory_per_gpu_mb=100_000)
        self.restart()
        self.assertEqual(self.call(), 42)
        [worker] = self.workers()
        self.assertIn("--partition=h200b", worker["flags"])
        placement = self.recorded().options["partition_placement"].value
        self.assertEqual(placement["candidates"], ["h200b"])
        self.assertEqual(placement["allocations"]["h200b"]["memory_mb"], 8 * 1024)
        [excluded] = [e for e in placement["exclusions"] if e["partition"] == "16gpus"]
        self.assertEqual(excluded["reason"], "nodes")

    def test_a_request_limit_one_partition_breaks_falls_back_to_another(self):
        # `16gpus`'s default memory fits its nodes but not NEST_LIMIT_MEMORY_PER_NODE.
        self._sixteen_with(memory_per_gpu_mb=20_000)
        self.limits = dataclasses.replace(PARTITION_LIMITS, memory_per_node_mb=100_000)
        self.restart()
        self.assertEqual(self.call(), 42)
        [worker] = self.workers()
        self.assertIn("--partition=h200b", worker["flags"])
        placement = self.recorded().options["partition_placement"].value
        [excluded] = [e for e in placement["exclusions"] if e["partition"] == "16gpus"]
        self.assertTrue(excluded["reason"].startswith("admission:limit_"), excluded)

    def test_an_unknown_default_qos_never_lands_on_a_restricted_partition(self):
        self.hpc.partitions(
            "\n".join(SINFO.values()) + "\n",
            SCONTROL.replace(
                "PartitionName=16gpus State=UP MaxNodes=2 MaxTime=02:00:00 AllowAccounts=ALL "
                "AllowQos=ALL",
                "PartitionName=16gpus State=UP MaxNodes=2 MaxTime=02:00:00 AllowAccounts=ALL "
                "AllowQos=gold",
            ),
        )
        self.assertEqual(self.call(), 42)
        [worker] = self.workers()
        self.assertIn("--partition=h200b", worker["flags"])

    def project_limit(self, name, value):
        with transaction(self.db, None, "set a test Project limit") as cursor:
            current = cursor.execute(
                "SELECT version FROM project_usage_limits WHERE project_id = %s "
                "AND platform_id IS NULL AND limit_name = %s",
                (self.project, name),
            ).fetchone()
            set_project_limit(
                cursor,
                self.project,
                None,
                name,
                value,
                expected_version=current["version"] if current else 0,
                actor_user_id=self.owner,
            )

    def test_a_stored_project_ceiling_one_partition_breaks_falls_back_to_another(self):
        # One node of 8 ranks: `16gpus` gives each rank 8 CPUs (64), `h200b` 4 (32).
        # The Project's own cpu_per_request of 32 (F02c, stored) admits only `h200b`.
        self._sixteen_with(distributed_cpus=8)
        self.profile = dataclasses.replace(
            self.profile,
            partitions=(
                self.profile.partitions[0],
                PartitionPolicy(
                    "h200b", dataclasses.replace(SIXTEEN, distributed_cpus=4), max_time="2:00:00"
                ),
                AUTO_PARTITIONS[2],
            ),
        )
        self.project_limit("cpu_per_request", 32)
        self.restart()
        self.assertEqual(self.call(nodes=1), 42)
        [worker] = self.workers()
        self.assertEqual(len(self.sbatch_calls()), 1)
        self.assertIn("--partition=h200b", worker["flags"])
        placement = self.recorded().options["partition_placement"].value
        self.assertEqual(placement["allocations"]["h200b"]["cpus"], 32)
        self.assertEqual(self.sql("SELECT cpu, gpu FROM execution_reservations"), [
            {"cpu": 32, "gpu": 8}
        ])  # fmt: skip
        [excluded] = [e for e in placement["exclusions"] if e["partition"] == "16gpus"]
        self.assertEqual(excluded["reason"], "admission:limit_cpu_per_request")
        self.assertIn("the Project's own limit of 32", excluded["detail"])

    def test_a_ceiling_lowered_after_placement_refuses_at_admission(self):
        original = RegistryAdmission._place

        def lower_after_placement(admission, *args, **kwargs):
            decision = original(admission, *args, **kwargs)
            self.project_limit("gpu_per_request", 4)
            return decision

        with mock.patch.object(RegistryAdmission, "_place", lower_after_placement):
            error = self.refused(self.call)
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("[limit_gpu_per_request]", error.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])

    def test_drained_nodes_do_not_count(self):
        self.slurm_view(**{"16gpus": SINFO["16gpus"].replace("|mixed", "|idle+drain")})
        self.assertEqual(self.call(), 42)
        [worker] = self.workers()
        self.assertIn("--partition=h200b", worker["flags"])

    def test_the_inventory_default_type_applies_to_a_call_without_one(self):
        self.use_auto(_document(default_gpu_type="h200"))
        self.restart()
        self.assertEqual(self.call(gpu_type=""), 42)
        [worker] = self.workers()
        self.assertIn("--gpus-per-node=nvidia_h200:8", worker["flags"])
        resolution = self.recorded().options["gpu_type_resolution"].value
        self.assertEqual((resolution["requested"], resolution["origin"]), (None, "default"))

    def test_an_untyped_call_without_a_default_type_has_no_candidate(self):
        self.assert_refused_before_registration(
            lambda: self.call(gpu_type=""),
            grpc.StatusCode.FAILED_PRECONDITION,
            "partition_auto_no_candidates",
        )

    def test_a_time_no_partition_allows_is_refused_never_shortened(self):
        error = self.assert_refused_before_registration(
            lambda: self.call(time="3:00:00"),
            grpc.StatusCode.FAILED_PRECONDITION,
            "partition_auto_no_candidates",
        )
        self.assertIn("16gpus: time", error.details())

    def test_a_type_no_partition_offers_is_never_substituted(self):
        # Granted on `16gpus` but not offered there; `dev` offers h100 but at most 8.
        self.grant_gpu_type("proj", "16gpus", "h100")
        self.assert_refused_before_registration(
            lambda: self.call(gpu_type="h100", gpu=16),
            grpc.StatusCode.FAILED_PRECONDITION,
            "partition_auto_no_candidates",
        )

    def test_without_the_grant_nothing_is_discovered(self):
        self.forbid_auto()
        self.assert_refused_before_registration(
            self.call, grpc.StatusCode.PERMISSION_DENIED, "partition_auto_not_permitted"
        )
        self.assertEqual(self.hpc.calls("sinfo"), [])

    def test_unavailable_discovery_is_refused_before_anything_is_recorded(self):
        self.hpc.partitions(None, None)
        self.assert_refused_before_registration(
            self.call, grpc.StatusCode.UNAVAILABLE, "partition_auto_discovery_unavailable"
        )

    def test_a_cpu_only_call_is_refused(self):
        self.assert_refused_before_registration(
            lambda: self.call(gpu=0, gpu_type=""),
            grpc.StatusCode.INVALID_ARGUMENT,
            "partition_auto_invalid",
        )

    def test_the_database_rechecks_the_grant_with_the_attempt(self):
        original = RegistryAdmission._place

        def revoke_after_placement(admission, *args, **kwargs):
            decision = original(admission, *args, **kwargs)
            self.forbid_auto()
            return decision

        with mock.patch.object(RegistryAdmission, "_place", revoke_after_placement):
            error = self.refused(self.call)
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("[slurm_option_not_permitted]", error.details())
        self.assertEqual(self.sbatch_calls(), [])

    def test_a_revoked_partition_entitlement_is_never_a_candidate(self):
        self.accounts.forbid_partition(
            self.project, self.platform_id, "proj", "16gpus", operator="ops-test", reason="t"
        )
        self.assertEqual(self.call(), 42)
        [worker] = self.workers()
        self.assertIn("--partition=h200b", worker["flags"])


class UnknownAutoPlacementTests(_AutoMixin, _LimitsBase):
    limits = PARTITION_LIMITS
    ssh_timeout = 1.0

    def setUp(self):
        super().setUp()
        self.use_auto()
        self.admission = self.limited_admission()
        self.stub = self.serve(self.admission)

    def test_a_lost_sbatch_response_is_unknown_and_never_resubmitted(self):
        self.enterContext(self.hpc.timeout_from_hung_command())
        self.hpc.hang_ssh("sbatch --parsable", after=True)
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})),
            gpu=8,
            gpu_type="h200",
            partition=AUTO_PARTITION,
        )

        def call():
            return self.stub.Execute(
                request, timeout=60, metadata=self.metadata(x_nest_idempotency_key="auto-1")
            )

        error = self.refused(call)
        self.assertEqual(error.code(), grpc.StatusCode.UNKNOWN)
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "unknown")
        self.assertEqual(self.hpc.wait_for_hung_command(), 0)
        self.assertEqual(len(self.hpc.sbatch_ssh_attempts()), 1)
        self.assertEqual(len(self.sbatch_calls()), 1)
        (self.hpc.state / "ssh-fault.json").unlink()
        retry = self.refused(call)
        self.assertEqual(retry.code(), grpc.StatusCode.ABORTED)
        self.assertEqual(len(self.sbatch_calls()), 1)
        self.assertEqual(len(self.attempts()), 1)


class DetachedAutoPlacementTests(_AutoMixin, _Limited):
    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_auto(_document(native_multi_partition=True))
        self.stub = self.serve(None)

    def submit_auto(self, key):
        return self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(
                payload=payload(), gpu=8, gpu_type="h200", partition=AUTO_PARTITION
            ),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=key),
        )

    def test_one_key_is_one_placement_and_one_job(self):
        key = uuid.uuid4().hex
        first = self.submit_auto(key)
        self.idle()
        second = self.submit_auto(key)
        self.idle()
        self.assertEqual(first.execution_id, second.execution_id)
        [worker] = self.sbatch_calls()
        self.assertIn("--partition=16gpus,h200b", worker["flags"])
        status = self.get(first.execution_id)
        self.assertEqual(status.state, "SUCCEEDED")
        self.assertEqual(list(status.placement.submitted_partitions), ["16gpus", "h200b"])

    def test_a_pending_native_job_is_cancelled_by_its_job_id(self):
        self.hpc.hold_jobs("PENDING", "Priority")
        status = self.submit_auto(uuid.uuid4().hex)
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertIn("--partition=16gpus,h200b", worker["flags"])
        cancelled = self.cancel(status.execution_id)
        self.assertEqual(cancelled.outcome, "CANCEL_REQUESTED")
        [scancel] = self.hpc.calls("scancel")
        self.assertEqual(str(scancel["job_id"]), str(worker["job_id"]))
        self.assertEqual(len(self.sbatch_calls()), 1)
