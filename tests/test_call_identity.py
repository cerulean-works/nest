"""What each execution attempt ran (#252): Python version, function name, runtime digest.

Registry tests serve the real gRPC `ExecutionService` against a real PostgreSQL
(`NEST_TEST_DATABASE_URL`) and the `FakeHpc` login node, as `test_detached.py`.
A request built without `function` or `python_version` is what an SDK from
before them sends.
"""

import hashlib
import json
import unittest
import uuid
from functools import partial
from unittest import mock

import cloudpickle
import grpc
import psycopg
from test_detached import _DetachedBase, payload

from nest import function_name
from nest.backends.slurm import _RUNTIME_DIGESTS, SlurmBackend
from nest.client import build_request
from nest.db import CallIdentity
from nest.proto import execution_pb2
from nest.remote import Resources

# One serialized call for every request, so retries under one key are the same call.
ANSWER = payload()
FAKE_IMAGE_DIGEST = "sha256:" + hashlib.sha256(b"fake apptainer image").hexdigest()


def train_model():
    return 42


class Model:
    def fit(self):
        def step():
            return 1

        return step


class FunctionNameTests(unittest.TestCase):
    def test_well_formed_names(self):
        for module in ("train", "__main__", "pkg.models", "café"):
            self.assertTrue(function_name.is_module(module), module)
        for qualname in ("train", "Model.fit", "Model.fit.<locals>.step", "<lambda>"):
            self.assertTrue(function_name.is_qualname(qualname), qualname)

    def test_malformed_names(self):
        for value in ("", ".", "a..b", "a b", "a\nb", "a;b", "x" * 257, "<locals>", "1abc"):
            with self.subTest(value=value):
                self.assertFalse(function_name.is_module(value))
        for value in ("", "a b", "a\x00b", "<Locals>", "<" + "a" * 21 + ">", "f()", "x" * 257):
            with self.subTest(value=value):
                self.assertFalse(function_name.is_qualname(value))

    def test_describe(self):
        self.assertEqual(function_name.describe(train_model), (__name__, "train_model"))
        self.assertEqual(
            function_name.describe(Model().fit()), (__name__, "Model.fit.<locals>.step")
        )
        self.assertEqual(
            function_name.describe(lambda: 1),
            (__name__, "FunctionNameTests.test_describe.<locals>.<lambda>"),
        )

        class Callable_:
            def __call__(self):
                return 1

        # An instance has no __qualname__ of its own: nothing is sent.
        self.assertIsNone(function_name.describe(Callable_()))

        def renamed():
            return 1

        renamed.__qualname__ = "not a name"
        self.assertIsNone(function_name.describe(renamed))

    def test_the_sdk_sends_the_name_and_version(self):
        request = build_request(train_model, Resources(), None, (), {})
        self.assertEqual(
            (request.function.module, request.function.qualname), (__name__, "train_model")
        )
        self.assertRegex(request.python_version, r"^3\.[0-9]+$")

    def test_an_old_controller_ignores_the_field(self):
        # Field 14 is additive: a reader without it keeps everything else.
        request = build_request(train_model, Resources(gpu=1), None, (), {})
        old = execution_pb2.ExecuteRequest()
        old.ParseFromString(request.SerializeToString())
        old.ClearField("function")
        self.assertEqual(old.gpu, 1)
        self.assertEqual(old.payload, request.payload)

    def test_partial_names_are_refused_by_the_record(self):
        with self.assertRaises(ValueError):
            CallIdentity("3.14", "train", None)


class _CallBase(_DetachedBase):
    def setUp(self):
        _RUNTIME_DIGESTS.clear()
        self.addCleanup(_RUNTIME_DIGESTS.clear)
        super().setUp()

    def submit_call(self, *, key=None, module=None, qualname=None, version=None):
        request = execution_pb2.ExecuteRequest(payload=ANSWER)
        if version is not None:
            request.python_version = version
        if module is not None:
            request.function.module = module
            request.function.qualname = qualname or ""
        status = self.stub.SubmitExecution(
            request,
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=key or uuid.uuid4().hex),
        )
        self.idle()
        return self.get(status.execution_id)


class RecordedTests(_CallBase):
    def test_a_new_run_records_and_returns_what_it_ran(self):
        status = self.submit_call(module="train", qualname="Model.fit", version="3.14")
        self.assertEqual(status.state, "SUCCEEDED")
        self.assertEqual(status.python_version, "3.14")
        self.assertEqual((status.function.module, status.function.qualname), ("train", "Model.fit"))
        self.assertEqual(status.runtime_digest, FAKE_IMAGE_DIGEST)
        [attempt] = self.attempts()
        self.assertEqual(
            (
                attempt["python_version"],
                attempt["function_module"],
                attempt["function_name"],
                attempt["runtime_digest"],
            ),
            ("3.14", "train", "Model.fit", FAKE_IMAGE_DIGEST),
        )
        # Never in the requested options, so never in the request digest.
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("Model.fit", json.dumps(execution["requested_options"]))
        self.assertNotIn("python_version", execution["requested_options"])

    def test_an_old_sdk_still_runs_and_records_no_name_or_version(self):
        status = self.submit_call()
        self.assertEqual(status.state, "SUCCEEDED")
        self.assertEqual(status.python_version, "")
        self.assertFalse(status.HasField("function"))
        # The Controller learns the runtime itself, whatever the SDK.
        self.assertEqual(status.runtime_digest, FAKE_IMAGE_DIGEST)
        [attempt] = self.attempts()
        self.assertIsNone(attempt["function_name"])
        self.assertIsNone(attempt["python_version"])

    def test_idempotency_is_unchanged_by_the_name_and_version(self):
        key = uuid.uuid4().hex
        first = self.submit_call(key=key)
        # The same call retried by a newer SDK under the same key is the same execution.
        again = self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(
                payload=ANSWER,
                python_version="3.14",
                function=execution_pb2.FunctionName(module="train", qualname="train_model"),
            ),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=key),
        )
        self.assertEqual(again.execution_id, first.execution_id)
        self.assertEqual(len(self.sql("SELECT 1 FROM executions")), 1)
        # And two keys, with and without them, hold one request digest.
        self.submit_call(module="train", qualname="train_model", version="3.14")
        digests = {
            row["request_digest"] for row in self.sql("SELECT request_digest FROM executions")
        }
        self.assertEqual(len(digests), 1)

    def test_a_malformed_name_is_refused_before_anything_is_recorded(self):
        for module, qualname in (("train", "a b"), ("", "train"), ("x" * 257, "f"), ("t", "")):
            with self.subTest(module=module, qualname=qualname):
                error = self.refused(partial(self.submit_call, module=module, qualname=qualname))
                self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertEqual(
                    dict(error.trailing_metadata() or ())["nest-error-kind"],
                    "invalid_function_name",
                )
        self.assertEqual(self.sql("SELECT 1 FROM executions"), [])
        self.assertEqual(self.sbatch_calls(), [])

    def test_the_blocking_call_records_them_too(self):
        response = self.stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=ANSWER,
                python_version="3.14",
                function=execution_pb2.FunctionName(module="train", qualname="train_model"),
            ),
            timeout=60,
            metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
        )
        self.assertEqual(cloudpickle.loads(response.result), 42)
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["function_name"], attempt["python_version"], attempt["runtime_digest"]),
            ("train_model", "3.14", FAKE_IMAGE_DIGEST),
        )

    def test_an_unreadable_image_records_no_digest_and_the_run_goes_on(self):
        self.hpc.image.unlink()
        status = self.submit_call(module="train", qualname="train_model", version="3.14")
        # Only the record is skipped; the fake worker does not need the image.
        self.assertEqual(status.runtime_digest, "")
        self.assertEqual(len(self.sbatch_calls()), 1)
        [attempt] = self.attempts()
        self.assertIsNone(attempt["runtime_digest"])
        self.assertEqual(attempt["function_name"], "train_model")


class RuntimeDigestTests(_CallBase):
    def test_the_image_is_hashed_once_until_it_changes(self):
        backend = self.backend
        outputs: list[str] = []
        original = SlurmBackend._run_remote

        def recorded(self, command):
            outputs.append(original(self, command))
            return outputs[-1]

        with mock.patch.object(SlurmBackend, "_run_remote", autospec=True, side_effect=recorded):
            self.assertEqual(backend.runtime_digest(), FAKE_IMAGE_DIGEST)
            self.assertEqual(backend.runtime_digest(), FAKE_IMAGE_DIGEST)
            # A replaced image (a new inode) is hashed again.
            replacement = self.hpc.image.with_suffix(".new")
            replacement.write_bytes(b"another image")
            replacement.replace(self.hpc.image)
            self.assertEqual(
                backend.runtime_digest(), "sha256:" + hashlib.sha256(b"another image").hexdigest()
            )
        # One SSH command each; the unchanged image answered only its stat key.
        self.assertEqual([len(o.split()) for o in outputs], [2, 1, 2])

    def test_the_remote_output_is_checked(self):
        backend = self.backend
        for output in ("", "1:2:3:4.0:5.0\nnot-hex", "garbage\n" + "a" * 64):
            _RUNTIME_DIGESTS.clear()
            with (
                self.subTest(output=output),
                mock.patch.object(SlurmBackend, "_run_remote", return_value=output),
                self.assertRaises(ValueError),
            ):
                backend.runtime_digest()


class SchemaTests(_CallBase):
    def test_the_database_keeps_them_as_recorded(self):
        self.submit_call(module="train", qualname="train_model", version="3.14")
        [attempt] = self.attempts()
        for column, value in (
            ("python_version", "3.13"),
            ("function_module", "other"),
            ("function_name", "other"),
            ("runtime_digest", "sha256:" + "0" * 64),
            ("runtime_digest", None),
        ):
            with (
                self.subTest(column=column, value=value),
                self.assertRaises(psycopg.errors.IntegrityError),
            ):
                self.sql(
                    f"UPDATE execution_attempts SET {column} = %s WHERE id = %s",
                    value,
                    attempt["id"],
                )
        # The registry no longer records a digest for a submitted attempt.
        self.assertFalse(self.registry.record_runtime_digest(attempt["id"], "sha256:" + "1" * 64))
        with self.assertRaises(ValueError):
            self.registry.record_runtime_digest(attempt["id"], "sha256:short")

    def test_values_are_checked(self):
        self.submit_call()
        [attempt] = self.attempts()
        self.sql(
            "ALTER TABLE execution_attempts DISABLE TRIGGER execution_attempts_identity_immutable"
        )
        try:
            for column, value in (
                ("python_version", "three"),
                ("function_module", "a b"),
                ("function_name", "x" * 257),
            ):
                with self.subTest(column=column), self.assertRaises(psycopg.errors.CheckViolation):
                    self.sql(
                        f"UPDATE execution_attempts SET {column} = %s WHERE id = %s",
                        value,
                        attempt["id"],
                    )
            # A module without a name (or the reverse) is refused.
            with self.assertRaises(psycopg.errors.CheckViolation):
                self.sql(
                    "UPDATE execution_attempts SET function_module = 'train' WHERE id = %s",
                    attempt["id"],
                )
        finally:
            self.sql(
                "ALTER TABLE execution_attempts ENABLE TRIGGER execution_attempts_identity_immutable"
            )
