"""What a Platform without a wheel store does for a run, compared with a recording (#435).

Real gRPC calls against PostgreSQL and `FakeHpc`. Each scenario records the SSH commands,
the `sbatch` calls, every reply with its metadata, and the rows of every table, with IDs,
times and paths replaced. `fixtures/submission-golden.json` holds the recording made
before package downloads were connected to runs, for a Platform whose compute nodes have
a network (`full`) and one whose nodes have none (`none`).

A change that is meant to alter one of these records it again with
`NEST_RECORD_GOLDEN=1`, and its diff is reviewed.

Temporary: it stays until package downloads are complete (#435, Phase 2), and is then
removed or made much smaller, so that unrelated changes needn't record it again.
"""

import dataclasses
import json
import operator
import os
import re
import shutil
from datetime import date, datetime
from pathlib import Path
from typing import ClassVar, cast
from unittest import mock

import cloudpickle
import grpc
from psycopg import sql
from test_detached import _DetachedBase

from nest.admission import RegistryAdmission
from nest.backends.slurm import SlurmBackend
from nest.config import AdmissionLimits
from nest.controller import build_packages
from nest.db.packages import PackageRegistry
from nest.environment_checks import EnvironmentChecks
from nest.package_runs import PackageRuns
from nest.proto import execution_pb2
from nest.shared_preparation import Preparations
from nest.wheel_selection import WheelSelector
from nest.wheel_store import WheelStore

GOLDEN = Path(__file__).parent / "fixtures" / "submission-golden.json"
RECORD = os.environ.get("NEST_RECORD_GOLDEN") == "1"
PYPROJECT = b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.10"\n'
LOCK = b"version = 1\n"
# By reference, so the pickle is the same for every interpreter and path.
PAYLOAD = cloudpickle.dumps((operator.add, (20, 22), {}), protocol=4)

# Each distinct value of these gets a number in the order it appears, so the recording
# still shows which IDs are equal.
_NUMBERED = (
    ("uuid", re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")),
    ("sha256", re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")),
    ("id", re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")),
)
_TIME = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?")
# The image's `stat` key: device, inode, size and times.
_STAT = re.compile(r"\b\d+:\d+:\d+:\d+\.\d{9}:\d+\.\d{9}\b")

# The audit log's hash chain, added to a row at some later write.
_SEAL = ("chain_seq", "prev_hash", "row_hash")


class _Normalizer:
    """Replaces what differs between two identical runs."""

    def __init__(self, paths: dict[str, str]):
        self.paths = sorted(paths.items(), key=lambda item: -len(item[0]))
        self.seen: dict[str, dict[str, str]] = {name: {} for name, _ in _NUMBERED}

    def text(self, value: str) -> str:
        for path, name in self.paths:
            value = value.replace(path, name)
        value = _STAT.sub("<stat>", _TIME.sub("<time>", value))
        for name, pattern in _NUMBERED:
            seen = self.seen[name]
            value = pattern.sub(
                lambda m, seen=seen, name=name: seen.setdefault(
                    m.group(), f"<{name} {len(seen) + 1}>"
                ),
                value,
            )
        return value

    def __call__(self, value):
        if isinstance(value, dict):
            return {self.text(str(k)): self(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self(v) for v in value]
        if isinstance(value, datetime | date):
            return "<time>"
        if value is None or isinstance(value, bool | int | float):
            return value
        if isinstance(value, bytes | memoryview):
            return self.text(bytes(value).hex())
        return self.text(str(value))


def _dump(value, depth: int = 0) -> str:
    """JSON with one command, reply or row per line, so a diff shows what changed."""
    if depth == 4 or not value or not isinstance(value, dict | list):
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    pad = "\n" + " " * (depth + 1)
    if isinstance(value, dict):
        items = [f"{json.dumps(k)}: {_dump(v, depth + 1)}" for k, v in value.items()]
        return "{" + pad + ("," + pad).join(items) + "\n" + " " * depth + "}"
    return "[" + pad + ("," + pad).join(_dump(v, 4) for v in value) + "\n" + " " * depth + "]"


class _GoldenBase(_DetachedBase):
    """The Platform `nano` with `compute_network`, admission limits and no wheel store."""

    __test__ = False
    network: ClassVar[str]
    maxDiff = None

    def serve(self, admission, backend=None):
        self.profile = dataclasses.replace(self.profile, compute_network=self.network)
        self.backend = SlurmBackend(
            dataclasses.replace(self.backend.config, compute_network=self.network)
        )
        self.admission = RegistryAdmission(
            self.db,
            self.backend,
            self.profile,
            self.platform_id,
            audit=self.audit,
            limits=AdmissionLimits(active_per_user=8, environment_builds=1),
        )
        self.replies: list = []
        return super().serve(self.admission, self.backend)

    def setUp(self):
        # Without a wheel store nothing that provides packages exists.
        for made in (
            PackageRuns,
            Preparations,
            WheelStore,
            WheelSelector,
            PackageRegistry,  # Nothing reads downloads or notices either.
            EnvironmentChecks,
        ):
            patcher = mock.patch.object(made, "__init__", side_effect=AssertionError(made))
            self.addCleanup(patcher.start().assert_not_called)
            self.addCleanup(patcher.stop)
        super().setUp()
        self.assertIsNone(build_packages(mock.Mock(), self.admission, self.runner))
        if self.network == "none":
            self.fill_cache()
        self.seeded = self.rows()

    def fill_cache(self) -> None:
        """Puts the fake uv's package in the deployment's cache, as an earlier build would."""
        cache = self.hpc.base / "cache" / "uv"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "fake_package.py").write_text("VALUE = 1\n")

    # Calls --------------------------------------------------------------------

    def call(self, rpc: str, request, key: str | None = None):
        """Calls `rpc` and records its whole answer."""
        extra = {"x_nest_idempotency_key": key} if key else {}
        try:
            reply, call = getattr(self.stub, rpc).with_call(
                request, timeout=60, metadata=self.metadata(**extra)
            )
            fields = [
                (field.name, str(value) if field.message_type else value)
                for field, value in reply.ListFields()
            ]
        except grpc.RpcError as error:
            reply, call, fields = None, cast(grpc.Call, error), []
        self.replies.append(
            {
                "rpc": rpc,
                "code": call.code().name,
                "details": call.details(),
                "initial": sorted(tuple(m) for m in call.initial_metadata() or ()),
                "trailing": sorted(tuple(m) for m in call.trailing_metadata() or ()),
                "reply": dict(fields),
            }
        )
        return reply

    def request(self, environment: bool = True) -> execution_pb2.ExecuteRequest:
        request = execution_pb2.ExecuteRequest(payload=PAYLOAD)
        if environment:
            request.environment.pyproject_toml = PYPROJECT
            request.environment.uv_lock = LOCK
        return request

    def detached(self, key: str, **kwargs) -> str:
        status = self.call("SubmitExecution", self.request(**kwargs), key)
        self.idle()
        return status.execution_id if status is not None else ""

    def ref(self, execution_id: str) -> execution_pb2.ExecutionRef:
        return execution_pb2.ExecutionRef(execution_id=execution_id)

    # Comparison ---------------------------------------------------------------

    def rows(self) -> dict[str, list]:
        """Every row of every table, without its empty columns, except the migrations' own."""
        tables = self.sql(
            "SELECT table_name AS name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY 1"
        )
        found = {}
        for name in (t["name"] for t in tables if "migration" not in t["name"]):
            rows = self.sql(sql.SQL("SELECT * FROM {}").format(sql.Identifier(name)))
            found[name] = [
                {k: v for k, v in row.items() if v is not None and k not in _SEAL} for row in rows
            ]
        return found

    def written(self) -> dict[str, list]:
        """The rows added or changed since the test was set up."""
        rows = {
            name: [row for row in rows if row not in self.seeded[name]]
            for name, rows in self.rows().items()
        }
        return {name: found for name, found in rows.items() if found}

    def compare(self, scenario: str) -> None:
        normal = _Normalizer({str(self.hpc.base): "<workdir>", str(self.hpc.base.parent): "<root>"})
        found = {
            "replies": normal(self.replies),
            "ssh": normal([" ".join(call["argv"]) for call in self.hpc.calls("ssh")]),
            "sbatch": normal(self.sbatch_calls()),
            "tables": normal(self.written()),
        }
        name = f"{self.network}: {scenario}"
        recorded = json.loads(GOLDEN.read_text(encoding="utf-8")) if GOLDEN.exists() else {}
        if RECORD:
            recorded[name] = found
            GOLDEN.write_text(_dump(dict(sorted(recorded.items()))) + "\n", encoding="utf-8")
            return
        for part, value in recorded[name].items():
            with self.subTest(part=part):
                self.assertEqual(json.loads(json.dumps(found[part])), value)


class _Scenarios(_GoldenBase):
    def test_blocking_build_then_ready(self):
        self.call("Execute", self.request())
        self.call("Execute", self.request())
        self.compare("blocking build, then ready")

    def test_detached_build_then_ready(self):
        for key in ("first", "second"):
            ref = self.ref(self.detached(key))
            self.call("GetExecution", ref)
            self.call("GetExecutionResult", ref)
        self.compare("detached build, then ready")

    def test_packages_that_cannot_be_reached(self):
        shutil.rmtree(self.hpc.base / "cache" / "uv", ignore_errors=True)
        self.call("Execute", self.request())
        ref = self.ref(self.detached("unreachable"))
        self.call("GetExecution", ref)
        self.call("GetExecutionResult", ref)
        self.compare("empty package cache")

    def test_without_an_environment(self):
        self.call("Execute", self.request(environment=False))
        self.call("GetExecution", self.ref(self.detached("plain", environment=False)))
        self.compare("no environment")

    def test_a_repeated_key(self):
        self.call("Execute", self.request(), "blocking")
        self.call("Execute", self.request(), "blocking")
        self.detached("detached")
        self.detached("detached")
        self.call("SubmitExecution", self.request(environment=False), "detached")
        self.compare("repeated key")

    def test_a_failed_build(self):
        self.hpc.hold_jobs("FAILED")
        self.call("Execute", self.request())
        self.call("GetExecution", self.ref(self.detached("failed")))
        self.compare("failed build")

    def test_a_cancel_before_the_build(self):
        gate = self.gate(SlurmBackend, "build_environment")
        status = self.call("SubmitExecution", self.request(), "cancelled")
        self.assertTrue(gate.reached.wait(30))
        self.call("CancelExecution", self.ref(status.execution_id))
        gate.release.set()
        self.idle()
        self.call("GetExecution", self.ref(status.execution_id))
        self.compare("cancel before the build")

    def test_no_free_build_slot(self):
        slot = self.admission.environment_slot()
        self.call("Execute", self.request())
        self.call("SubmitExecution", self.request(), "refused")
        slot.release()
        self.compare("no free build slot")

    def test_no_free_preparation_thread(self):
        for _ in range(self.capacity):
            self.assertTrue(self.runner.reserve())
        self.call("SubmitExecution", self.request(), "refused")
        for _ in range(self.capacity):
            self.runner.release()
        self.compare("no free preparation thread")

    def test_a_batch_job(self):
        self.call(
            "SubmitJob",
            execution_pb2.SubmitJobRequest(workdir=self.batch_dir(), script="hello.sbatch"),
        )
        self.compare("batch job")


class FullNetworkGoldenTests(_Scenarios):
    __test__ = True
    network = "full"


class NoNetworkGoldenTests(_Scenarios):
    __test__ = True
    network = "none"
