import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from contextlib import contextmanager
from pathlib import Path

import cloudpickle
import grpc

from nest.controller import (
    MAX_STATUS_DETAILS_BYTES,
    _abort_infrastructure,
    _encoded_size,
    _status_details,
)
from nest.errors import ERROR_KIND_METADATA, JOB_ID_METADATA, RemoteCommandError
from nest.proto import execution_pb2, execution_pb2_grpc


def controller_environment(**settings):
    env = os.environ.copy()
    for name in ("NEST_SLURM_HOST", "NEST_SLURM_ACCOUNT", "NEST_SLURM_WORKDIR"):
        env.pop(name, None)
    for name in [n for n in env if n.startswith(("NEST_DATABASE_", "NEST_EMAIL_", "NEST_SMTP_"))]:
        env.pop(name)
    env.update(NEST_EXECUTOR="local", PYTHONUNBUFFERED="1")
    env.update(settings)
    return env


@contextmanager
def running_controller(**settings):
    with controller_at_free_port(**settings) as (process, stub, _):
        yield process, stub


LISTENING = re.compile(r"Controller listening address=(\S+)")
START_STOP_SIGNAL = r"""
import os
import signal
import sys
from unittest import mock

from nest import controller

mode = sys.argv[1]


class StandInServer:
    def __init__(self):
        self.started = False
        self.stopped_after_start = False
        self.effective_graces = []
        self.waited = False

    def add_insecure_port(self, bind):
        return 50051

    def add_generic_rpc_handlers(self, handlers):
        pass

    def add_registered_method_handlers(self, service_name, handlers):
        pass

    def start(self):
        if mode == "during":
            os.kill(os.getpid(), signal.SIGTERM)
        self.started = True

    def stop(self, grace):
        if self.started:
            self.stopped_after_start = True
            self.effective_graces.append(grace)

    def wait_for_termination(self, timeout=None):
        self.waited = True
        if not self.stopped_after_start:
            raise RuntimeError("stop was lost before start")
        return True


server = StandInServer()
recorded = []


def add_port(server, config):
    if mode == "before":
        os.kill(os.getpid(), signal.SIGTERM)
    return server.add_insecure_port(config.bind)


def record_start(config, database):
    recorded.append("record_start")


with (
    mock.patch.object(controller, "build_server", lambda config, guard: server),
    mock.patch.object(controller, "ExecutionService", lambda *args, **kwargs: mock.Mock()),
    mock.patch.object(controller, "_add_port", add_port),
    mock.patch.object(controller, "record_start", record_start),
):
    controller.main()

if mode == "before" and server.started:
    raise SystemExit("server started after the signal")
if mode == "during" and not server.stopped_after_start:
    raise SystemExit("server was not stopped after start")
if mode == "during" and not server.waited:
    raise SystemExit("server wait was not called after the stop")
if mode == "during" and server.effective_graces[0] != 10:
    raise SystemExit("stop after start did not keep the grace period")
if recorded:
    raise SystemExit("startup continued after the stop signal")
"""

ACTIVE_CALL_SIGNAL = r"""
import os
import sys
import time
from pathlib import Path
from unittest import mock

from nest import controller

directory = Path(sys.argv[1])
port_file = directory / "port"
started = directory / "started"
go = directory / "go"
release_call = directory / "release_call"
waiting = directory / "waiting"
stop_file = directory / "stop_grace"
original_add_port = controller._add_port
original_build_server = controller.build_server


def add_port(server, config):
    port = original_add_port(server, config)
    port_file.write_text(str(port))
    return port


def build_server(config, guard=None):
    server = original_build_server(config, guard)
    stop = server.stop
    wait_for_termination = server.wait_for_termination

    def record_stop(grace):
        event = stop(grace)
        temporary = stop_file.with_name(stop_file.name + ".tmp")
        temporary.write_text(str(grace))
        os.replace(temporary, stop_file)
        return event

    def record_wait_for_termination(timeout=None):
        waiting.touch()
        return wait_for_termination(timeout)

    server.stop = record_stop
    server.wait_for_termination = record_wait_for_termination
    return server


def record_start(config, database):
    started.touch()
    while not go.exists():
        time.sleep(0.01)


with (
    mock.patch.object(controller, "_add_port", add_port),
    mock.patch.object(controller, "build_server", build_server),
    mock.patch.object(controller, "record_start", record_start),
):
    controller.main()
"""

REAL_START_SIGNAL = r"""
import os
import signal
from unittest import mock

import grpc._server

from nest import controller

original_request_registered_call = grpc._server._request_registered_call
signalled = False


def request_registered_call(state, method):
    global signalled
    if not signalled:
        signalled = True
        assert state.stage is grpc._server._ServerStage.STARTED
        os.kill(os.getpid(), signal.SIGTERM)
    return original_request_registered_call(state, method)


with mock.patch.object(grpc._server, "_request_registered_call", request_registered_call):
    controller.main()
"""


class _ControllerOutput:
    """
    Drains a Controller's output on a thread, so the pipe never fills, and records
    the address its `Controller listening` line reports.
    """

    def __init__(self, stream):
        self.lines: list[str] = []
        self.address: str | None = None
        self.settled = threading.Event()
        self._thread = threading.Thread(target=self._drain, args=(stream,), daemon=True)
        self._thread.start()

    def _drain(self, stream):
        for line in stream:
            self.lines.append(line)
            if self.address is None and (match := LISTENING.search(line)):
                self.address = match.group(1)
                self.settled.set()
        # The process ended: nobody waits for a line that will never come.
        self.settled.set()

    def text(self) -> str:
        return "".join(self.lines)

    def join(self):
        self._thread.join(timeout=15)


@contextmanager
def controller_at_free_port(*, entrypoint=None, **settings):
    """
    Starts `nest.controller` and yields its process, stub, and address.

    The Controller binds `127.0.0.1:0` itself and the address comes from its own
    `Controller listening` line. Choosing a free port here and handing it over would
    leave a gap in which another test's Controller can take the port: this one then
    fails to bind, and the stub reaches the other Controller instead.

    Args:
        entrypoint (`list[str]`, *optional*): Command that runs the Controller,
            instead of `python -m nest.controller`.
    """
    env = controller_environment(NEST_CONTROLLER_BIND="127.0.0.1:0", **settings)
    process = subprocess.Popen(
        entrypoint or [sys.executable, "-m", "nest.controller"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert process.stdout is not None
    output = _ControllerOutput(process.stdout)
    try:
        if not output.settled.wait(timeout=30) or output.address is None:
            raise AssertionError("Controller did not start:\n" + output.text())
        address = output.address
        with grpc.insecure_channel(address) as channel:
            try:
                grpc.channel_ready_future(channel).result(timeout=5)
            except grpc.FutureTimeoutError:
                raise AssertionError("Controller is not serving:\n" + output.text())
            yield process, execution_pb2_grpc.ExecutionServiceStub(channel), address
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        output.join()


class ControllerTests(unittest.TestCase):
    def test_local_rpc_executes_a_function(self):
        with running_controller() as (_, stub):
            payload = cloudpickle.dumps((lambda value: value * 2, (21,), {}))
            response = stub.Execute(execution_pb2.ExecuteRequest(payload=payload), timeout=5)
            self.assertEqual(cloudpickle.loads(response.result), 42)

    def test_port_zero_binds_a_free_port_and_the_listening_line_reports_it(self):
        with controller_at_free_port() as (process, _, address):
            host, _, port = address.rpartition(":")
            self.assertEqual(host, "127.0.0.1")
            self.assertNotEqual(int(port), 0)
            self.assertIsNone(process.poll())

    def test_a_second_controller_on_a_taken_port_exits_instead_of_sharing_it(self):
        # Why the test harness must not hand a Controller a port it chose earlier:
        # the late Controller exits, while a client of that port reaches the first.
        with controller_at_free_port() as (process, stub, address):
            result = subprocess.run(
                [sys.executable, "-m", "nest.controller"],
                check=False,
                env=controller_environment(NEST_CONTROLLER_BIND=address),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertRegex(result.stderr, rf"(?i)bind[^\n]*{re.escape(address)}")
            self.assertIsNone(process.poll())
            payload = cloudpickle.dumps((lambda value: value * 2, (21,), {}))
            response = stub.Execute(execution_pb2.ExecuteRequest(payload=payload), timeout=5)
            self.assertEqual(cloudpickle.loads(response.result), 42)

    def test_remote_exception_record_survives_rpc(self):
        def fail():
            raise ValueError("worker failure")

        with running_controller() as (_, stub):
            response = stub.Execute(
                execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((fail, (), {}))),
                timeout=5,
            )
            error = cloudpickle.loads(response.result)
            self.assertTrue(error["__nest_remote_error_v1__"])
            self.assertEqual(error["type"], "builtins.ValueError")
            self.assertEqual(error["message"], "worker failure")

    def test_sigterm_and_sigint_exit_cleanly(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum), running_controller() as (process, _):
                process.send_signal(signum)
                self.assertEqual(process.wait(timeout=5), 0)

    def test_sigterm_allows_an_active_rpc_to_finish(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = os.path.join(temporary, "started")

            def slow_call():
                import time
                from pathlib import Path

                Path(marker).touch()
                time.sleep(1)
                return 42

            with running_controller() as (process, stub):
                future = stub.Execute.future(
                    execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((slow_call, (), {}))),
                    timeout=8,
                )
                deadline = time.monotonic() + 5
                while not os.path.exists(marker) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(os.path.exists(marker), "Worker never started")
                process.terminate()
                self.assertEqual(cloudpickle.loads(future.result().result), 42)
                self.assertEqual(process.wait(timeout=5), 0)

    def test_sigterm_during_start_exits_cleanly_without_listening_log(self):
        env = controller_environment(NEST_CONTROLLER_BIND="127.0.0.1:0")
        for mode in ("before", "during"):
            with self.subTest(mode=mode):
                result = subprocess.run(
                    [sys.executable, "-c", START_STOP_SIGNAL, mode],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("Controller stopping signal=15", output)
                self.assertNotIn("Controller listening", output)
                self.assertIn("Controller stopped", output)

    def test_sigterm_after_start_before_listening_lets_an_active_call_finish(self):
        with tempfile.TemporaryDirectory() as temporary:
            started = os.path.join(temporary, "started")
            port_file = os.path.join(temporary, "port")
            call_started = os.path.join(temporary, "call_started")
            go = os.path.join(temporary, "go")
            release_call = os.path.join(temporary, "release_call")
            waiting = os.path.join(temporary, "waiting")
            stop_file = os.path.join(temporary, "stop_grace")

            def slow_call():
                import time
                from pathlib import Path

                Path(call_started).touch()
                deadline = time.monotonic() + 4
                while not Path(release_call).exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("the call was not released within the grace period")
                    time.sleep(0.02)
                return 42

            env = controller_environment(NEST_CONTROLLER_BIND="127.0.0.1:0")
            process = subprocess.Popen(
                [sys.executable, "-c", ACTIVE_CALL_SIGNAL, temporary],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            assert process.stdout is not None
            output = _ControllerOutput(process.stdout)
            try:
                deadline = time.monotonic() + 30
                while (
                    not os.path.exists(started)
                    and process.poll() is None
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.02)
                self.assertTrue(os.path.exists(started), output.text())
                port = int(Path(port_file).read_text().strip())
                with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
                    grpc.channel_ready_future(channel).result(timeout=5)
                    stub = execution_pb2_grpc.ExecutionServiceStub(channel)
                    future = stub.Execute.future(
                        execution_pb2.ExecuteRequest(
                            payload=cloudpickle.dumps((slow_call, (), {}))
                        ),
                        timeout=8,
                    )
                    deadline = time.monotonic() + 5
                    while not os.path.exists(call_started) and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(os.path.exists(call_started), "Worker never started")
                    process.terminate()
                    deadline = time.monotonic() + 5
                    while (
                        not os.path.exists(stop_file)
                        and process.poll() is None
                        and time.monotonic() < deadline
                    ):
                        time.sleep(0.02)
                    self.assertTrue(os.path.exists(stop_file), output.text())
                    self.assertEqual(Path(stop_file).read_text().strip(), "10")
                    Path(go).touch()
                    deadline = time.monotonic() + 5
                    while (
                        not os.path.exists(waiting)
                        and process.poll() is None
                        and time.monotonic() < deadline
                    ):
                        time.sleep(0.02)
                    self.assertTrue(os.path.exists(waiting), output.text())
                    Path(release_call).touch()
                    self.assertEqual(cloudpickle.loads(future.result().result), 42)
                    self.assertEqual(process.wait(timeout=10), 0)
            finally:
                Path(go).touch()
                Path(release_call).touch()
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                output.join()
            self.assertNotIn("Controller listening", output.text())
            self.assertIn("Controller stopped", output.text())

    def test_sigterm_inside_real_server_start_exits_cleanly(self):
        result = subprocess.run(
            [sys.executable, "-c", REAL_START_SIGNAL],
            env=controller_environment(NEST_CONTROLLER_BIND="127.0.0.1:0"),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("Controller stopping signal=15", output)
        self.assertNotIn("Controller listening", output)
        self.assertNotIn("Controller stopped unexpectedly", output)
        self.assertIn("Controller stopped", output)

    def test_slurm_requires_each_deployment_setting(self):
        settings = {
            "NEST_SLURM_HOST": "hpc",
            "NEST_SLURM_ACCOUNT": "test-account",
            "NEST_SLURM_WORKDIR": "/home/test/nest",
        }
        for missing in settings:
            with self.subTest(missing=missing):
                env = controller_environment(NEST_EXECUTOR="slurm", **settings)
                env[missing] = ""
                result = subprocess.run(
                    [sys.executable, "-m", "nest.controller"],
                    check=False,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(missing, result.stderr)

    def test_slurm_rejects_a_relative_workdir(self):
        env = controller_environment(
            NEST_EXECUTOR="slurm",
            NEST_SLURM_HOST="hpc",
            NEST_SLURM_ACCOUNT="test-account",
            NEST_SLURM_WORKDIR="relative/path",
        )
        result = subprocess.run(
            [sys.executable, "-m", "nest.controller"],
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must be an absolute HPC path", result.stderr)

    def test_complete_slurm_config_starts_without_contacting_hpc(self):
        with running_controller(
            NEST_EXECUTOR="slurm",
            NEST_SLURM_HOST="hpc",
            NEST_SLURM_ACCOUNT="test-account",
            NEST_SLURM_WORKDIR="/home/test/nest",
        ) as (process, _):
            self.assertIsNone(process.poll())


class StatusDetailsTest(unittest.TestCase):
    def test_short_message_is_unchanged(self):
        message = "Remote command failed:\nsbatch: error: Invalid account"
        self.assertEqual(_status_details(message), message)

    def test_long_message_keeps_head_and_tail_within_limit(self):
        for filler in ("x", "é", "日本"):
            with self.subTest(filler=filler):
                message = "Remote command failed:\n" + filler * 30_000 + "\nthe actual cause"
                details = _status_details(message)
                self.assertLessEqual(_encoded_size(details), MAX_STATUS_DETAILS_BYTES)
                self.assertTrue(details.startswith("Remote command failed:\n"))
                self.assertTrue(details.endswith("\nthe actual cause"))
                self.assertRegex(
                    details, r"\[\.\.\. \d+ characters omitted; see the Controller log"
                )

    def test_omitted_count_matches_dropped_characters(self):
        message = "a" * 5_000 + "é" * 5_000
        details = _status_details(message)
        omitted = int(details.split("[... ", 1)[1].split(" characters", 1)[0])
        marker = f"\n[... {omitted} characters omitted; see the Controller log ...]\n"
        head, tail = details.split(marker)
        self.assertEqual(message, head + message[len(head) : len(head) + omitted] + tail)

    def test_abort_keeps_status_kind_and_job_id_for_long_messages(self):
        context = unittest.mock.Mock()
        error = RemoteCommandError("Remote command failed:\n" + "é" * 30_000, job_id=1234)
        _abort_infrastructure(context, error, grpc.StatusCode.FAILED_PRECONDITION)
        context.set_trailing_metadata.assert_called_once_with(
            ((ERROR_KIND_METADATA, "remote_command_error"), (JOB_ID_METADATA, "1234"))
        )
        [(status, details)] = [call.args for call in context.abort.call_args_list]
        self.assertEqual(status, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertLessEqual(_encoded_size(details), MAX_STATUS_DETAILS_BYTES)

    def test_encoded_size_counts_percent_encoded_bytes(self):
        self.assertEqual(_encoded_size("ab"), 2)
        self.assertEqual(_encoded_size("%\n"), 6)
        self.assertEqual(_encoded_size("é"), 6)


if __name__ == "__main__":
    unittest.main()
