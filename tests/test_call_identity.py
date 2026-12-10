"""What each run ran: its function name, Python version and runtime digest (#252).

The SDK sends `ExecuteRequest.function_name` (field 14) beside
`python_version` (field 13); the Controller records both with the attempt
(migration 0030) and, while staging, the digest of the worker runtime image. The
database tests serve the real gRPC `ExecutionService` against PostgreSQL
(`NEST_TEST_DATABASE_URL`) and the `FakeHpc` login node, as `test_detached` does.
"""

import hashlib
import unittest
import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import grpc
import psycopg
from postgres_fixture import connect
from test_detached import _DetachedBase, payload

from nest import function_name
from nest.admission import SubmissionRequest
from nest.backends.slurm import SlurmBackend
from nest.client import build_request
from nest.db import ExecutionRegistryError, upgrade
from nest.db.migrate import load_migrations
from nest.errors import RemoteCommandError
from nest.proto import execution_pb2

RESOURCES = SimpleNamespace(gpu=0, cpu=1, nodes=0)


def compute(x):
    return x * 2


class FunctionNameTests(unittest.TestCase):
    def test_the_sdk_names_the_function_by_module_and_qualified_name(self):
        def inner():
            return 1

        self.assertEqual(function_name.of(compute), f"{__name__}:compute")
        self.assertEqual(
            function_name.of(inner),
            f"{__name__}:FunctionNameTests."
            "test_the_sdk_names_the_function_by_module_and_qualified_name.<locals>.inner",
        )
        self.assertEqual(function_name.of(lambda: 1).rsplit(".", 1)[-1], "<lambda>")

    def test_a_callable_without_a_usable_name_sends_none(self):
        class Callable:
            def __call__(self):
                return 1

        nameless = Callable()
        self.assertEqual(function_name.of(nameless), "")
        broken = SimpleNamespace(__qualname__="a b", __module__="m")
        self.assertEqual(function_name.of(cast(Any, broken)), "")

    def test_only_module_colon_qualified_name_is_valid(self):
        for value in ("m:f", "__main__:compute", "pkg.mod:A.<locals>.f", "模組:函數"):
            with self.subTest(value=value):
                self.assertTrue(function_name.is_valid(value))
        too_long = "m:" + "f" * function_name.MAX_LENGTH
        for value in (
            "",
            "f",
            ":f",
            "m:",
            "m:f:g",
            "m:f g",
            "m:f\n",
            "m:f\x00",
            "m:\u202ef",  # a bidirectional override
            too_long,
        ):
            with self.subTest(value=value):
                self.assertFalse(function_name.is_valid(value))

    def test_build_request_sends_it_beside_the_python_version(self):
        request = build_request(compute, RESOURCES, None, (21,), {})
        self.assertEqual(request.function_name, f"{__name__}:compute")
        self.assertRegex(request.python_version, r"^[0-9]+\.[0-9]+$")

    def test_neither_is_part_of_the_request_digest(self):
        plain = SubmissionRequest("execution", gpu=1, source_digest="sha256:" + "0" * 64)
        named = SubmissionRequest(
            "execution",
            gpu=1,
            source_digest="sha256:" + "0" * 64,
            python_version="3.14",
            function_name="train:main",
        )
        self.assertEqual(plain.requested_options(), named.requested_options())


class CallIdentityTests(_DetachedBase):
    def submit_call(self, key=None, **fields):
        return self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(), **fields),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=key or uuid.uuid4().hex),
        )

    def settled(self, **fields):
        """Submits, waits for the preparation, and reads the run once."""
        status = self.submit_call(**fields)
        self.idle()
        return self.get(status.execution_id)

    def image_digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.hpc.image.read_bytes()).hexdigest()

    def hashes(self) -> int:
        """SSH commands that hashed the runtime image."""
        return sum(
            "uv-python314.sif" in c["argv"][-1] and "sha256sum" in c["argv"][-1]
            for c in self.hpc.calls("ssh")
        )

    def test_a_new_run_records_its_function_python_and_runtime(self):
        seen = self.settled(python_version="3.14", function_name="train:main.<locals>.step")
        self.assertEqual(seen.state, "SUCCEEDED")
        self.assertEqual(
            (seen.function_name, seen.python_version, seen.runtime_digest),
            ("train:main.<locals>.step", "3.14", self.image_digest()),
        )
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["function_name"], attempt["python_version"], attempt["runtime_digest"]),
            ("train:main.<locals>.step", "3.14", self.image_digest()),
        )
        # Neither reaches the request's options, so the digest is unchanged.
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("function_name", execution["requested_options"])
        self.assertNotIn("python_version", execution["requested_options"])

    def test_an_old_sdk_without_them_still_runs_and_shows_none(self):
        seen = self.settled()
        self.assertEqual(seen.state, "SUCCEEDED")
        self.assertEqual((seen.function_name, seen.python_version), ("", ""))
        # The runtime is the Controller's own observation, whatever the SDK.
        self.assertEqual(seen.runtime_digest, self.image_digest())
        [attempt] = self.attempts()
        self.assertIsNone(attempt["function_name"])
        self.assertIsNone(attempt["python_version"])

    def test_the_same_key_with_another_function_name_is_the_same_request(self):
        key = uuid.uuid4().hex
        first = self.submit_call(key=key, function_name="train:main")
        self.idle()
        # Not an idempotency conflict: the name is not part of the request.
        again = self.submit_call(key=key, function_name="train:other")
        self.assertEqual(again.execution_id, first.execution_id)
        digests = self.sql("SELECT request_digest FROM executions")
        self.assertEqual(len(digests), 1)
        self.assertEqual([a["function_name"] for a in self.attempts()], ["train:main"])

    def test_a_malformed_function_name_is_refused_before_anything_is_sent(self):
        for value in ("no-colon", "m:f g", "m:" + "f" * 400, "m:\u202ef"):
            with self.subTest(value=value):
                error = self.refused(lambda v=value: self.submit_call(function_name=v))
                self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertEqual(
                    dict(error.trailing_metadata())["nest-error-kind"], "invalid_function_name"
                )
                # The refusal never echoes what was sent.
                self.assertNotIn(value, error.details() or "")
        self.assert_nothing_sent()
        self.assertEqual(self.attempts(), [])

    def test_the_image_is_hashed_again_only_when_it_changes(self):
        first = self.settled()
        hashed = self.hashes()
        self.assertGreaterEqual(hashed, 1)
        second = self.settled()
        self.assertEqual(second.runtime_digest, first.runtime_digest)
        self.assertEqual(self.hashes(), hashed)
        # A replaced image is a new runtime.
        replacement = self.hpc.image.with_name("new.sif")
        replacement.write_bytes(self.hpc.image.read_bytes() + b"\nreplaced\n")
        replacement.replace(self.hpc.image)
        third = self.settled()
        self.assertEqual(third.runtime_digest, self.image_digest())
        self.assertNotEqual(third.runtime_digest, first.runtime_digest)

    def test_an_unreadable_runtime_never_stops_the_run(self):
        # The fake image is still there for the worker; only reading its digest fails.
        with mock.patch.object(
            SlurmBackend,
            "runtime_image_digest",
            side_effect=RemoteCommandError("the image is unreadable"),
        ):
            seen = self.settled(function_name="train:main")
        self.assertEqual(seen.state, "SUCCEEDED")
        self.assertEqual((seen.function_name, seen.runtime_digest), ("train:main", ""))
        self.assertIsNone(self.attempts()[0]["runtime_digest"])

    def test_the_identity_is_recorded_once_and_never_rewritten(self):
        self.settled(python_version="3.14", function_name="train:main")
        [attempt] = self.attempts()
        with self.assertRaises(ExecutionRegistryError):
            self.registry.record_runtime_digest(attempt["id"], "sha256:" + "1" * 64)
        with self.assertRaises(ValueError):
            self.registry.record_runtime_digest(attempt["id"], "sha256:short")
        for column, value in (
            ("runtime_digest", "sha256:" + "1" * 64),
            ("python_version", "3.13"),
            ("function_name", "train:other"),
        ):
            with self.subTest(column=column), self.assertRaises(psycopg.errors.IntegrityError):
                self.sql(
                    f"UPDATE execution_attempts SET {column} = %s WHERE id = %s",
                    value,
                    attempt["id"],
                )
        self.assertEqual(
            (self.attempts()[0]["runtime_digest"], self.attempts()[0]["function_name"]),
            (self.image_digest(), "train:main"),
        )

    def test_the_schema_refuses_malformed_values(self):
        self.settled()
        [attempt] = self.attempts()
        self.sql("ALTER TABLE execution_attempts DISABLE TRIGGER USER")
        try:
            for column, value in (
                ("python_version", "three"),
                ("function_name", "m:f g"),
                ("function_name", "nocolon"),
                ("function_name", "m:" + "f" * 400),
            ):
                with (
                    self.subTest(column=column, value=value),
                    self.assertRaises(psycopg.errors.CheckViolation),
                ):
                    self.sql(
                        f"UPDATE execution_attempts SET {column} = %s WHERE id = %s",
                        value,
                        attempt["id"],
                    )
        finally:
            self.sql("ALTER TABLE execution_attempts ENABLE TRIGGER USER")


class UpgradeTests(_DetachedBase):
    """A run recorded before 0030, then the upgrade (`nest-db upgrade`)."""

    def setUp(self):
        before = [m for m in load_migrations() if m.version < 30]
        with mock.patch("test_registry_admission.upgrade", lambda conn: upgrade(conn, before)):
            super().setUp()

    def test_an_earlier_run_keeps_nothing_recorded_and_a_new_one_records_all(self):
        # On the earlier schema the call runs; nothing of 0030 is written, and the
        # runtime digest (immutable from insert there) is refused without harm.
        old = self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(
                payload=payload(), python_version="3.14", function_name="train:main"
            ),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
        )
        self.idle()
        self.assertEqual(self.get(old.execution_id).state, "SUCCEEDED")
        self.assertIsNone(self.attempts()[0]["runtime_digest"])
        with connect(self.url) as conn:
            self.assertEqual([m.label for m in upgrade(conn)], ["0030_attempt_call_identity"])
        seen = self.get(old.execution_id)
        self.assertEqual(
            (seen.function_name, seen.python_version, seen.runtime_digest), ("", "", "")
        )
        new = self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(
                payload=payload(), python_version="3.14", function_name="train:main"
            ),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
        )
        self.idle()
        seen = self.get(new.execution_id)
        self.assertEqual((seen.function_name, seen.python_version), ("train:main", "3.14"))
        self.assertRegex(seen.runtime_digest, r"^sha256:[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
