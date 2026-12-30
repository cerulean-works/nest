"""Contract tests for the shared Slurm execution core and its connection transports.

The same operations (prepare, submit, status, logs, result, cancel, accounting) run
through the Controller's own SSH (trusted Mode A) and through the client-owned local
OpenSSH transport (for future Mode B), both against `FakeHpc`. An in-memory fake
transport covers error classification and the offline/interactive limitations a
user-owned session advertises.
"""

import hashlib
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

import fake_hpc
from fake_hpc import FakeHpc, _kill_hung_commands

from nest.backends.slurm import RUNTIME_READY_MARK, SlurmAccounting, SlurmBackend, SlurmConfig
from nest.backends.transport import (
    CONTROLLER_SSH_CAPABILITIES,
    LOCAL_OPENSSH_CAPABILITIES,
    CommandResult,
    ControllerSSHTransport,
    ExecutionAuthority,
    LocalOpenSSHTransport,
    Operation,
    SlurmTransport,
    TransportCapabilities,
)
from nest.errors import (
    INFRASTRUCTURE_ERRORS,
    RemoteCommandError,
    SessionUnavailableError,
    SSHError,
    SSHTimeoutError,
    SubmissionUnknownError,
)

CONTRACT_SCRIPT = """#!/bin/bash
#SBATCH --job-name=nest-contract
#SBATCH --output=worker-%j.out
echo contract-output
"""


class FakeTransport(SlurmTransport):
    """An in-memory transport: answers commands from a handler and records them."""

    def __init__(self, handler, *, capabilities=CONTROLLER_SSH_CAPABILITIES, active=True):
        self.handler = handler
        self.capabilities = capabilities
        self.active = active
        self.target = "fake-login"
        self.timeout = 5
        self.commands: list[str] = []

    def session_active(self) -> bool:
        return self.active

    def run(self, command, input=None, *, timeout=None):
        self.commands.append(command)
        return self.handler(command)

    def for_endpoint(self, host, port):
        moved = FakeTransport(self.handler, capabilities=self.capabilities, active=self.active)
        moved.target = host
        return moved


USER_OWNED = LOCAL_OPENSSH_CAPABILITIES


def _config(**overrides: Any) -> SlurmConfig:
    base = SlurmConfig(
        ssh_host="fake-login", account="acct", work_root="/nest/jobs", worker_workdir="/nest"
    )
    return replace(base, **overrides)


# The contract runs only through its concrete subclasses, which are TestCases.
_ContractBase = unittest.TestCase if TYPE_CHECKING else object


class _FakeHpcContract(_ContractBase):
    """Operations every transport must perform identically against a login node."""

    def make_backend(self, **config) -> SlurmBackend:
        raise NotImplementedError

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        # No worker container runs here, so no fake NVIDIA driver (or C compiler)
        # is needed; the Controller image has none.
        self.hpc = FakeHpc(root, nvidia_driver=False)
        settings = self.hpc.controller_settings()
        patcher = mock.patch.dict(
            os.environ, {k: v for k, v in settings.items() if k.startswith(("PATH", "FAKE_"))}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.hpc.base / "contract.sbatch").write_text(CONTRACT_SCRIPT)
        self.known_hosts = root / "known_hosts"
        self.known_hosts.write_text("fake-hpc ssh-ed25519 AAAA\n")
        self.backend = self.make_backend()

    def submit(self, backend=None) -> int:
        return (backend or self.backend).submit(str(self.hpc.base), "contract.sbatch", gpu=0)

    def test_submit_then_status_logs_and_accounting(self):
        job_id = self.submit()
        self.assertEqual(self.backend.status(job_id), "COMPLETED")
        self.assertEqual(self.backend.read_log(job_id), b"contract-output\n")
        self.assertEqual(self.backend.read_log(job_id, limit=7), b"output\n")
        accounting = self.backend.accounting(job_id)
        assert accounting is not None
        self.assertEqual(accounting.job_id, job_id)
        self.assertEqual(accounting.state, "COMPLETED")
        self.assertEqual(accounting.account, "acct")
        self.assertEqual(accounting.exit_code, "0:0")
        self.assertEqual(accounting.node_list, "fake-node1")

    def test_the_queue_answers_one_job_and_a_list_with_the_state_fields(self):
        self.hpc.hold_jobs("PENDING", reason="Resources")
        first, second = self.submit(), self.submit()
        [first_info] = self.backend.queue_batch([first]).values()
        [one, two] = self.backend.queue_batch([first, second]).values()
        # The same fields the per-job query reports for it.
        single = self.backend.job_info(second)
        for info in (first_info, one, two):
            self.assertEqual(
                (info.state, info.reason, info.partition, info.qos, info.account),
                ("PENDING", "Resources", single.partition, "normal", "acct"),
            )
            self.assertEqual(info.node_list, None)
        self.assertEqual((one.job_id, two.job_id), (first, second))
        # A job that left the queue is absent, never UNKNOWN; the other stays.
        self.hpc.set_job_state(first, "COMPLETED")
        self.assertEqual(list(self.backend.queue_batch([first, second])), [second])
        self.assertEqual(self.backend.queue_batch([first, second])[second].state, "PENDING")

    def test_missing_log_and_accounting_are_none_not_empty(self):
        self.assertIsNone(self.backend.read_log(424242))
        self.assertIsNone(self.backend.accounting(424242))

    def test_result_is_downloaded(self):
        job_id = self.submit()
        job_dir = self.backend.stage_payload(b"payload", "a" * 32)
        self.backend._ssh(f"cat > {job_dir}/output.pkl", input=b"result-bytes")
        self.assertEqual(self.backend.wait_result(job_id, job_dir, timeout=1), b"result-bytes")

    def test_cancel_a_pending_job(self):
        self.hpc.hold_jobs("PENDING", "Priority")
        job_id = self.submit()
        self.assertEqual(self.backend.status(job_id), "PENDING")
        self.backend.cancel(job_id)
        self.assertTrue(self.backend.status(job_id).startswith("CANCELLED"))
        self.assertEqual([c["job_id"] for c in self.hpc.calls("scancel")], [str(job_id)])

    def test_failed_remote_command_is_a_remote_command_error(self):
        with self.assertRaises(RemoteCommandError):
            self.backend.cancel(999999)

    def test_unreachable_login_node_is_an_ssh_error(self):
        backend = self.make_backend(ssh_host="unknown-host")
        with self.assertRaises(SSHError):
            backend.status(1)

    def test_sbatch_timeout_is_unknown_and_never_resubmitted(self):
        self.enterContext(self.hpc.timeout_from_hung_command())
        backend = self.make_backend(ssh_timeout=1)
        self.hpc.hang_ssh("sbatch --parsable", after=True)
        with self.assertRaises(SubmissionUnknownError):
            self.submit(backend)
        self.assertEqual(self.hpc.wait_for_hung_command(), 0)
        self.assertEqual(len(self.hpc.sbatch_ssh_attempts()), 1)
        self.assertEqual(len(self.hpc.calls("sbatch")), 1)

    def test_prepare_reads_the_runtime(self):
        self.assertRegex(self.backend.runtime_id(), r"^[0-9a-f]{64}$")

    def test_runtime_is_named_after_the_compute_nodes_architecture(self):
        # The build and the worker hash `image:$(uname -m)` on the compute node, so a
        # Controller whose login node differs must name the runtime the same way.
        image = hashlib.sha256(self.hpc.image.read_bytes()).hexdigest()
        for architecture in ("x86_64", "aarch64"):
            with self.subTest(architecture=architecture):
                expected = hashlib.sha256(f"{image}:{architecture}".encode()).hexdigest()
                self.assertEqual(self.backend.runtime_id(architecture), expected)
        login = hashlib.sha256(f"{image}:{os.uname().machine}".encode()).hexdigest()
        self.assertEqual(self.backend.runtime_id(), login)

    def test_a_compute_node_build_is_found_from_a_login_node_of_another_architecture(self):
        # The build ran on compute nodes of another architecture than the login node.
        login = os.uname().machine
        compute = "aarch64" if login != "aarch64" else "x86_64"
        env_dir = f"{self.hpc.base}/environments/{'d' * 64}"
        runtime = Path(env_dir) / "runtimes" / self.backend.runtime_id(compute)
        (runtime / ".venv" / "bin").mkdir(parents=True)
        (runtime / ".venv" / "bin" / "python").write_text("")
        (runtime / ".ready").write_text(RUNTIME_READY_MARK + "\n")
        self.assertTrue(self.backend.environment_ready(env_dir, architecture=compute))
        # Named after the login node, the same build is a miss.
        self.assertFalse(self.backend.environment_ready(env_dir))
        self.assertFalse(self.backend.environment_ready(env_dir, architecture=login))

    def test_runtime_refuses_an_unknown_architecture(self):
        for architecture in ("arm64", "x86_64; touch /tmp/pwned", ""):
            with self.subTest(architecture=architecture), self.assertRaises(ValueError):
                self.backend.runtime_id(architecture)


@unittest.skipUnless(Path("/proc/self/cmdline").exists(), "needs /proc")
class HungCommandCleanupTests(unittest.TestCase):
    """`FakeHpc` ends the hung commands it started, and no other process."""

    def start(self, argv, **options) -> subprocess.Popen:
        process = subprocess.Popen(argv, start_new_session=True, **options)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def test_only_a_shell_of_this_fakes_own_commands_is_killed(self):
        with tempfile.TemporaryDirectory() as directory:
            hpc = FakeHpc(Path(directory) / "hpc", nvidia_driver=False)
            hpc.hang_ssh("exec sleep 60", after=True)
            self.start(
                ["ssh", hpc.host, "exec sleep 60"],
                env={**os.environ, **hpc.controller_settings()},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 20
            while not (markers := list(hpc.state.glob("after-*.running"))):
                self.assertLess(time.monotonic(), deadline, "the command never started")
                time.sleep(0.02)
            [marker] = markers
            hung = Path("/proc", marker.name.removeprefix("after-").removesuffix(".running"))
            self.assertTrue(hung.exists())

            # The PIDs of stale files: another program, and the shell of another fake.
            # (It waits in a builtin, so killing it leaves no child behind.)
            hang = ["bash", "-c", "read -r _; :", "remote", "command", "fifo"]
            waits, held = os.pipe()
            self.addCleanup(os.close, held)
            self.addCleanup(os.close, waits)
            others = [
                self.start(["sleep", "60"]),
                self.start([*hang, str(hpc.state.with_name("other"))], stdin=waits),
            ]
            for other in others:
                (hpc.state / f"after-{other.pid}.running").touch()
            _kill_hung_commands(hpc.state)
            while hung.exists():
                self.assertLess(time.monotonic(), deadline, "the hung command still runs")
                time.sleep(0.02)
            for other in others:
                self.assertIsNone(other.poll(), other.args)


class SSHReadyGuardTests(unittest.TestCase):
    """The timeout guard cleans up failed spawns."""

    def test_a_missing_marker_kills_reaps_the_child_and_closes_its_pipes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hpc = FakeHpc(root / "hpc", nvidia_driver=False, project_checkout=False)
            script = hpc.bin / "ssh"
            script.write_text("#!/bin/sh\nexec sleep 60\n")
            script.chmod(0o755)
            with (
                mock.patch.object(
                    fake_hpc, "_kill_and_reap_process", wraps=fake_hpc._kill_and_reap_process
                ) as cleanup,
                hpc.timeout_from_hung_command(ready_timeout=0.2),
                self.assertRaisesRegex(AssertionError, "did not start"),
            ):
                subprocess.Popen(
                    [str(script), hpc.host, "true"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            self.assertIsNotNone(cleanup.call_args, "the guard did not clean up the child")
            process = cleanup.call_args.args[0]
            self.assertEqual(process.returncode, -signal.SIGKILL)
            self.assertTrue(process.stdin.closed)
            self.assertTrue(process.stdout.closed)
            self.assertTrue(process.stderr.closed)

    def test_a_short_transport_limit_keeps_explicit_and_hung_timeouts(self):
        with tempfile.TemporaryDirectory() as directory:
            hpc = FakeHpc(Path(directory) / "hpc", nvidia_driver=False, project_checkout=False)
            settings = hpc.controller_settings()
            with (
                mock.patch.dict(
                    os.environ,
                    {k: v for k, v in settings.items() if k.startswith(("PATH", "FAKE_"))},
                ),
                hpc.timeout_from_hung_command(),
            ):
                transport = ControllerSSHTransport(_config(ssh_host=hpc.host, ssh_timeout=1.0))
                result = transport.run("sleep 2; echo ok")
                self.assertEqual((result.returncode, result.stdout), (0, b"ok\n"))
                self.assertEqual(transport.run_bounded("sleep 2; echo ok", 100), b"ok\n")
                with self.assertRaisesRegex(SSHTimeoutError, "after 0.5 seconds"):
                    transport.run("exec sleep 60", timeout=0.5)
                hpc.hang_ssh("sleep 60")
                with self.assertRaisesRegex(SSHTimeoutError, "after 1 seconds"):
                    transport.run("sleep 60")
                with self.assertRaisesRegex(SSHTimeoutError, "after 1 seconds"):
                    transport.run_bounded("sleep 60", 100)


class ControllerSSHContractTests(_FakeHpcContract, unittest.TestCase):
    """The Controller's own SSH, as the Controller builds it today (Mode A)."""

    def make_backend(self, **config) -> SlurmBackend:
        base = _config(
            ssh_host=FakeHpc.host,
            work_root=f"{self.hpc.base}/jobs",
            worker_workdir=str(self.hpc.base),
        )
        return SlurmBackend(replace(base, **config))

    def test_default_transport_is_the_controllers_noninteractive_ssh(self):
        self.assertIsInstance(self.backend.transport, ControllerSSHTransport)
        self.assertEqual(self.backend.capabilities, CONTROLLER_SSH_CAPABILITIES)
        self.backend.status(1)
        argv = self.hpc.calls("ssh")[-1]["argv"]
        self.assertEqual(argv[:3], ["-o", "BatchMode=yes", FakeHpc.host])


class LocalOpenSSHContractTests(_FakeHpcContract, unittest.TestCase):
    """The user's local OpenSSH on the client (for future Mode B), with a terminal."""

    def make_backend(self, **config) -> SlurmBackend:
        timeout = config.pop("ssh_timeout", 30)
        host = config.pop("ssh_host", FakeHpc.host)
        transport = LocalOpenSSHTransport(
            host,
            "alice",
            str(self.known_hosts),
            timeout=timeout,
            login_timeout=timeout,
            has_terminal=lambda: True,
        )
        self.addCleanup(transport.close)
        config = _config(
            ssh_host=FakeHpc.host,
            work_root=f"{self.hpc.base}/jobs",
            worker_workdir=str(self.hpc.base),
            **config,
        )
        return SlurmBackend(config, transport)

    def test_commands_run_as_the_user_with_pinned_host_keys_and_no_key(self):
        self.backend.status(1)
        calls = [call["argv"] for call in self.hpc.calls("ssh")]
        login = next(argv for argv in calls if argv[-1] == "true")
        login_options = [login[i + 1] for i, a in enumerate(login) if a == "-o"]
        self.assertIn("ControlMaster=yes", login_options)  # a new connection, never reused
        self.assertNotIn("BatchMode=yes", login_options)  # OpenSSH may prompt for password/MFA
        argv = calls[-1]
        options = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
        self.assertEqual(argv[:2], ["-F", "none"])
        self.assertIn("StrictHostKeyChecking=yes", options)
        self.assertIn(f"UserKnownHostsFile={self.known_hosts}", options)
        self.assertIn("ForwardAgent=no", options)
        # Commands only use the login's connection and never authenticate themselves.
        self.assertIn("ControlMaster=no", options)
        self.assertIn("BatchMode=yes", options)
        self.assertIn("ProxyCommand=false", options)  # can never open its own connection
        self.assertNotIn("ProxyCommand=false", login_options)
        for option in (
            "PreferredAuthentications=keyboard-interactive,password",
            "PubkeyAuthentication=no",
            "IdentitiesOnly=yes",
            "IdentityFile=none",
            "IdentityAgent=none",
            "HostbasedAuthentication=no",
            "GSSAPIAuthentication=no",
        ):
            self.assertIn(option, options)  # never an ambient key, agent or ticket
        self.assertNotIn("-i", argv)
        self.assertEqual(argv[argv.index("-l") + 1], "alice")
        self.assertEqual(self.backend.capabilities.execution_authority, "user_owned")


class OfflineLimitationTests(unittest.TestCase):
    """A user-owned session that is not active refuses operations before any command."""

    def setUp(self):
        self.transport = FakeTransport(
            lambda command: CommandResult(0, b"RUNNING|None|gpu|normal|acct\n"),
            capabilities=USER_OWNED,
            active=False,
        )
        self.backend = SlurmBackend(_config(), self.transport)

    def assert_refused(self, operation, call, job_id=None):
        with self.assertRaises(SessionUnavailableError) as caught:
            call()
        error = caught.exception
        self.assertEqual(error.operation, operation)
        self.assertTrue(error.interactive_required)
        self.assertEqual(error.job_id, job_id)
        self.assertIn("does not use the Controller's SSH", str(error))
        self.assertEqual(self.transport.commands, [])

    def test_every_operation_is_refused_without_the_session(self):
        backend = self.backend
        self.assert_refused("status", lambda: backend.status(7), 7)
        self.assert_refused("cancel", lambda: backend.cancel(7), 7)
        self.assert_refused("logs", lambda: backend.read_log(7), 7)
        self.assert_refused("accounting", lambda: backend.accounting(7), 7)
        self.assert_refused("result", lambda: backend.wait_result(7, "/nest/jobs/x"), 7)
        self.assert_refused("submit", lambda: backend.submit("/nest", "job.sbatch"))
        self.assert_refused("submit", lambda: backend.submit_payload(b"p", execution_id="b" * 32))
        self.assert_refused(
            "prepare",
            lambda: backend.prepare_environment_bytes(pyproject_toml=b"x", uv_lock=b"y"),
        )

    def test_an_active_session_runs_the_operation(self):
        self.transport.active = True
        self.assertEqual(self.backend.status(7), "RUNNING")
        self.assertEqual(len(self.transport.commands), 1)

    def test_offline_capability_skips_the_session_check(self):
        queries_only = TransportCapabilities(
            execution_authority=ExecutionAuthority.USER_OWNED,
            interactive_required=True,
            can_query_offline=True,
            can_cancel_offline=False,
            can_submit_offline=False,
        )
        self.transport.capabilities = queries_only
        self.assertEqual(self.backend.status(7), "RUNNING")
        with self.assertRaises(SessionUnavailableError):
            self.backend.cancel(7)

    def test_capabilities_are_advertised(self):
        self.assertEqual(self.backend.capabilities, USER_OWNED)
        for operation in Operation:
            self.assertFalse(USER_OWNED.allows_offline(operation))
            self.assertTrue(CONTROLLER_SSH_CAPABILITIES.allows_offline(operation))

    def test_session_unavailable_is_a_known_error_kind(self):
        self.assertIs(INFRASTRUCTURE_ERRORS["session_unavailable"], SessionUnavailableError)

    def test_headless_local_openssh_fails_clearly_without_running_ssh(self):
        transport = LocalOpenSSHTransport(
            "login.example.edu", "alice", "/etc/nest/known_hosts", has_terminal=lambda: False
        )
        backend = SlurmBackend(_config(ssh_host="login.example.edu"), transport)
        with (
            mock.patch("nest.backends.transport.subprocess.run") as run,
            self.assertRaises(SessionUnavailableError) as caught,
        ):
            backend.status(3)
        run.assert_not_called()
        self.assertIn("interactive terminal", str(caught.exception))


class ErrorClassificationTests(unittest.TestCase):
    """The core classifies a transport's outcomes the same way for every transport."""

    def backend(self, handler, **kwargs):
        return SlurmBackend(_config(), FakeTransport(handler, **kwargs))

    def test_exit_255_is_an_ssh_error_and_others_are_command_errors(self):
        with self.assertRaises(SSHError):
            self.backend(lambda c: CommandResult(255, stderr=b"denied")).cancel(1)
        with self.assertRaises(RemoteCommandError) as caught:
            self.backend(lambda c: CommandResult(1, stderr=b"bad job")).cancel(1)
        self.assertEqual(caught.exception.returncode, 1)

    def test_submission_timeout_is_unknown(self):
        def hang(command):
            raise SSHTimeoutError("timed out")

        with self.assertRaises(SubmissionUnknownError):
            self.backend(hang).submit("/nest", "job.sbatch")

    def test_disconnect_after_sbatch_started_is_unknown(self):
        def drop(command):
            return CommandResult(255, b"nest-sbatch-started\n", b"closed")

        with self.assertRaises(SubmissionUnknownError):
            self.backend(drop).submit("/nest", "job.sbatch")

    def test_disconnect_before_sbatch_is_an_ssh_error(self):
        with self.assertRaises(SSHError):
            self.backend(lambda c: CommandResult(255, stderr=b"no route")).submit("/n", "j")

    def test_submission_returns_the_parsed_job_id(self):
        backend = self.backend(lambda c: CommandResult(0, b"nest-sbatch-started\n42;cluster\n"))
        self.assertEqual(backend.submit("/nest", "job.sbatch"), 42)
        command = backend.transport.commands[0]
        self.assertIn("--account=acct", command)

    def test_accounting_keeps_unset_fields_none(self):
        backend = self.backend(lambda c: CommandResult(0, b"5|PENDING|0:0|00:00:00|acct||None|\n"))
        self.assertEqual(
            backend.accounting(5),
            SlurmAccounting(
                job_id=5, state="PENDING", exit_code="0:0", elapsed="00:00:00", account="acct"
            ),
        )

    def test_read_log_rejects_unknown_jobs_and_limits(self):
        backend = self.backend(lambda c: CommandResult(0))
        with self.assertRaises(ValueError):
            backend.read_log(1, job="other")
        with self.assertRaises(ValueError):
            backend.read_log(1, limit=0)


class CredentialIsolationTests(unittest.TestCase):
    """A user-owned transport never reaches Controller (Mode A) SSH credentials."""

    def local(self, **kwargs):
        return LocalOpenSSHTransport("login.example.edu", "alice", "/pins", **kwargs)

    def test_user_owned_transport_refuses_controller_credentials(self):
        managed = {
            "ssh_mode": "B",
            "ssh_user": "svc-nest",
            "identity_file": "/run/nest/id_ed25519",
            "known_hosts_file": "/run/nest/known_hosts",
        }
        for overrides in (managed, {"identity_file": "/run/nest/id"}, {"known_hosts_file": "/k"}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                SlurmBackend(_config(**overrides), self.local())

    def test_controller_transport_still_accepts_managed_credentials(self):
        config = _config(
            ssh_mode="B",
            ssh_user="svc-nest",
            identity_file="/run/nest/id",
            known_hosts_file="/run/nest/known_hosts",
        )
        backend = SlurmBackend(config)
        transport = backend.transport
        assert isinstance(transport, ControllerSSHTransport)
        self.assertIn("/run/nest/id", transport.ssh_argv())

    def test_local_openssh_requires_pinned_host_keys_and_a_safe_user(self):
        with self.assertRaises(ValueError):
            LocalOpenSSHTransport("login", "alice", "")
        for user in ("", "-oProxyCommand=x", "a b"):
            with self.subTest(user=user), self.assertRaises(ValueError):
                LocalOpenSSHTransport("login", user, "/pins")

    def test_local_openssh_environment_drops_nest_secrets_agent_and_askpass(self):
        transport = self.local(has_terminal=lambda: True)
        self.addCleanup(transport.close)
        agent = {
            "SSH_AUTH_SOCK": "/run/agent.sock",
            "SSH_AGENT_PID": "42",
            "SSH_ASKPASS": "/usr/bin/answer-for-me",
            "SSH_ASKPASS_REQUIRE": "force",
            "DISPLAY": ":0",
        }
        with (
            mock.patch.dict(os.environ, {"NEST_DATABASE_PASSWORD": "s3cret", **agent}),
            mock.patch(
                "nest.backends.transport.subprocess.run",
                return_value=mock.Mock(returncode=0, stdout=b"", stderr=b""),
            ) as run,
        ):
            transport.run("true")
        self.assertEqual(len(run.call_args_list), 2)  # the login and the command
        for call in run.call_args_list:
            env = call.kwargs["env"]
            self.assertNotIn("NEST_DATABASE_PASSWORD", env)
            for name in ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_ASKPASS", "DISPLAY"):
                self.assertNotIn(name, env)
            self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "never")  # prompts only on the tty

    def test_controller_ssh_keeps_the_operators_agent(self):
        transport = ControllerSSHTransport(_config())
        with (
            mock.patch.dict(os.environ, {"SSH_AUTH_SOCK": "/run/agent.sock"}),
            mock.patch(
                "nest.backends.transport.subprocess.run",
                return_value=mock.Mock(returncode=0, stdout=b"", stderr=b""),
            ) as run,
        ):
            transport.run("true")
        self.assertEqual(run.call_args.kwargs["env"]["SSH_AUTH_SOCK"], "/run/agent.sock")

    def test_for_endpoint_keeps_the_transport_and_identity(self):
        backend = SlurmBackend(
            _config(ssh_host="login1", allowed_hosts=("login1", "login2")),
            LocalOpenSSHTransport("login1", "alice", "/pins", has_terminal=lambda: True),
        )
        moved = backend.for_endpoint("login2", 2222)
        transport = moved.transport
        assert isinstance(transport, LocalOpenSSHTransport)
        self.assertEqual(
            (transport.target, transport.port, transport.user), ("login2", 2222, "alice")
        )
        with self.assertRaises(ValueError):
            backend.for_endpoint("elsewhere", None)


MACOS_TMPDIR = "/var/folders/zz/zyxvpxvq6csfxvn_n0000000000000/T"
"""A typical per-user macOS `$TMPDIR`, about 49 bytes long."""


def _control_path(transport: LocalOpenSSHTransport) -> str:
    option = next(a for a in transport.ssh_argv() if a.startswith("ControlPath="))
    return option.split("=", 1)[1]


class LocalSessionLifecycleTests(unittest.TestCase):
    """The control socket fits every platform, prompts reach the user, and runs clean up."""

    def local(self, **kwargs):
        transport = LocalOpenSSHTransport("login.example.edu", "alice", "/pins", **kwargs)
        self.addCleanup(transport.close)
        return transport

    def test_default_control_path_fits_macos_with_a_long_tmpdir(self):
        with (
            mock.patch.dict(os.environ, {"TMPDIR": MACOS_TMPDIR}),
            mock.patch.object(tempfile, "tempdir", None),
        ):
            transport = self.local()
            path = _control_path(transport)
        self.assertTrue(transport.control_dir.startswith("/tmp/nest-"))
        expanded = path.replace("%C", "c" * 40) + "." + "r" * 16
        self.assertLessEqual(len(expanded), 103)  # macOS sun_path, without its NUL
        self.assertEqual(os.stat(transport.control_dir).st_mode & 0o777, 0o700)

    def test_a_control_dir_too_long_for_a_socket_is_refused(self):
        long_dir = tempfile.mkdtemp(prefix="d" * 60)
        self.addCleanup(shutil.rmtree, long_dir, True)
        transport = self.local()
        with (
            mock.patch("nest.backends.transport.tempfile.mkdtemp", return_value=long_dir),
            self.assertRaises(ValueError) as caught,
        ):
            transport.ssh_argv()
        self.assertIn("too long for a Unix socket", str(caught.exception))
        self.assertFalse(os.path.exists(long_dir))  # the unusable directory is removed

    @unittest.skipUnless(shutil.which("ssh"), "requires OpenSSH")
    def test_openssh_resolves_the_default_control_path(self):
        transport = self.local()
        argv = transport.ssh_argv()
        resolved = subprocess.run(
            [argv[0], "-G", *argv[1:]], capture_output=True, text=True, check=True
        ).stdout
        line = next(l for l in resolved.splitlines() if l.startswith("controlpath "))
        self.assertTrue(line.split(" ", 1)[1].startswith(transport.control_dir + "/"))
        self.assertLessEqual(len(line.split(" ", 1)[1]) + 17, 103)
        settings = [l.split(" ", 1) for l in resolved.splitlines() if " " in l]
        resolved_values = {key: value for key, value in settings}
        # OpenSSH prints this option as "false" (9.x) or "no".
        self.assertIn(resolved_values["pubkeyauthentication"], ("no", "false"))
        self.assertEqual(
            resolved_values["preferredauthentications"], "keyboard-interactive,password"
        )
        self.assertEqual(resolved_values["identityagent"], "none")
        self.assertEqual(resolved_values["gssapiauthentication"], "no")
        identity_files = [value for key, value in settings if key == "identityfile"]
        self.assertFalse([f for f in identity_files if f != "none"])  # no ~/.ssh/id_* keys
        self.assertEqual(resolved_values["batchmode"], "yes")  # commands never prompt
        self.assertIn(resolved_values["controlmaster"], ("false", "no"))
        login = transport.login_argv()
        login_resolved = subprocess.run(
            [login[0], "-G", *login[1:]], capture_output=True, text=True, check=True
        ).stdout
        login_values = dict(l.split(" ", 1) for l in login_resolved.splitlines() if " " in l)
        self.assertEqual(login_values["batchmode"], "no")
        self.assertIn(login_values["controlmaster"], ("true", "yes"))
        self.assertEqual(resolved_values["proxycommand"], "false")
        self.assertNotIn("proxycommand", login_values)
        self.assertEqual(
            login_values["pubkeyauthentication"], resolved_values["pubkeyauthentication"]
        )

    def calls_with(self, connected: bool, login=None):
        transport = self.local(has_terminal=lambda: True, timeout=7, login_timeout=99)
        login = login or mock.Mock(returncode=0)
        command = mock.Mock(returncode=0, stdout=b"ok", stderr=b"")

        def run(argv, **kwargs):
            return login if argv[-1] == "true" else command

        with (
            mock.patch.object(transport, "connected", return_value=connected),
            mock.patch("nest.backends.transport.subprocess.run", side_effect=run) as patched,
        ):
            self.assertEqual(transport.check("squeue --me"), b"ok")
        return [(call.args[0][-1], call.kwargs) for call in patched.call_args_list]

    def test_login_shows_openssh_messages_then_commands_capture_output(self):
        (login, login_kwargs), (command, kwargs) = self.calls_with(connected=False)
        self.assertEqual(login, "true")
        self.assertIsNone(login_kwargs["stderr"])  # banner and MFA instructions are shown
        self.assertEqual(login_kwargs["timeout"], 99)
        self.assertEqual(command, "squeue --me")
        self.assertTrue(kwargs["capture_output"])  # remote errors stay classifiable
        self.assertEqual(kwargs["timeout"], 7)

    def test_one_command_can_have_a_longer_timeout(self):
        transport = self.local(has_terminal=lambda: True, timeout=7, login_timeout=99)
        expired = subprocess.TimeoutExpired("ssh", 600)
        with (
            mock.patch.object(transport, "connected", return_value=True),
            mock.patch("nest.backends.transport.subprocess.run", side_effect=expired) as run,
        ):
            with self.assertRaisesRegex(SSHTimeoutError, "after 600 seconds"):
                transport.run("sha256sum", timeout=600)
            with self.assertRaisesRegex(SSHTimeoutError, "after 7 seconds"):
                transport.run("true")
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [600, 7])

    def test_remote_commands_never_read_the_users_terminal(self):
        _, kwargs = self.calls_with(connected=True)[0]
        self.assertEqual(kwargs["input"], b"")  # stdin is an empty pipe, not the terminal

    def test_controller_ssh_stdin_is_unchanged(self):
        transport = ControllerSSHTransport(_config())
        with mock.patch(
            "nest.backends.transport.subprocess.run",
            return_value=mock.Mock(returncode=0, stdout=b"", stderr=b""),
        ) as run:
            transport.run("true")
        self.assertIsNone(run.call_args.kwargs["input"])

    def test_an_open_connection_is_reused_without_logging_in(self):
        self.assertEqual([c for c, _ in self.calls_with(connected=True)], ["squeue --me"])

    def test_a_failed_or_slow_login_is_an_ssh_error_before_any_command(self):
        for outcome in ([mock.Mock(returncode=255)], subprocess.TimeoutExpired(["ssh"], 99)):
            transport = self.local(has_terminal=lambda: True)
            backend = SlurmBackend(_config(ssh_host="login.example.edu"), transport)
            with (
                self.subTest(outcome=outcome),
                mock.patch.object(transport, "connected", return_value=False),
                mock.patch("nest.backends.transport.subprocess.run", side_effect=outcome) as run,
                self.assertRaises(SSHError) as caught,
            ):
                backend.submit("/nest", "job.sbatch")  # definitely not submitted
            self.assertNotIsInstance(caught.exception, SubmissionUnknownError)
            self.assertIn("no remote command ran", str(caught.exception).lower())
            self.assertEqual([c.args[0][-1] for c in run.call_args_list], ["true"])

    def ok(self, **kwargs):
        return mock.patch(
            "nest.backends.transport.subprocess.run",
            return_value=mock.Mock(returncode=0, stdout=b"", stderr=b""),
            **kwargs,
        )

    def test_close_ends_the_connection_and_removes_its_own_directory(self):
        with self.ok() as run, self.local(has_terminal=lambda: True) as transport:
            transport.run("true")
            directory = transport.control_dir
            self.assertTrue(os.path.isdir(directory))
        self.assertFalse(os.path.exists(directory))
        self.assertEqual(run.call_args.args[0][-3:], ["-O", "exit", "login.example.edu"])

    def test_close_ignores_ssh_failures(self):
        transport = self.local(has_terminal=lambda: True)
        with self.ok():
            transport.run("true")
        directory = transport.control_dir
        with mock.patch(
            "nest.backends.transport.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["ssh"], 1),
        ):
            transport.close()
        self.assertFalse(os.path.exists(directory))

    def test_a_derived_transport_survives_the_parent_closing(self):
        parent = self.local()
        parent_dir = parent.control_dir
        child = parent.for_endpoint("login2.example.edu", 22)
        self.addCleanup(child.close)
        self.assertNotEqual(child.control_dir, parent_dir)
        with self.ok():
            parent.close()
        self.assertFalse(os.path.exists(parent_dir))
        self.assertTrue(os.path.isdir(child.control_dir))

    def test_every_transport_uses_a_new_private_directory(self):
        first, second = self.local(), self.local()
        derived = first.for_endpoint("login.example.edu", 22)  # same user, host and port
        self.addCleanup(derived.close)
        directories = {first.control_dir, second.control_dir, derived.control_dir}
        self.assertEqual(len(directories), 3)
        for directory in directories:
            self.assertEqual(os.stat(directory).st_mode & 0o777, 0o700)
            self.assertEqual(os.listdir(directory), [])

    def test_an_existing_master_is_never_reused_before_this_transports_login(self):
        # Even if `ssh -O check` would succeed, a transport that has not logged in
        # does not treat any connection as its own: it logs in itself.
        transport = self.local(has_terminal=lambda: True)
        with self.ok() as run:
            self.assertFalse(transport.connected())
            run.assert_not_called()
            transport.run("squeue --me")
        login = run.call_args_list[0].args[0]
        self.assertEqual(login[-1], "true")
        self.assertIn("ControlMaster=yes", login)

    def test_login_without_a_terminal_runs_nothing(self):
        transport = self.local(has_terminal=lambda: False)
        for call in (transport.login, lambda: transport.run("true")):
            with (
                mock.patch("nest.backends.transport.subprocess.run") as run,
                self.assertRaises(SessionUnavailableError) as caught,
            ):
                call()
            run.assert_not_called()
            self.assertTrue(caught.exception.interactive_required)

    def test_a_lost_connection_fails_the_command_instead_of_authenticating(self):
        # The connection passed `-O check`, then went away before the command ran.
        transport = self.local(has_terminal=lambda: True)
        lost = mock.Mock(returncode=255, stdout=b"", stderr=b"Permission denied")
        with (
            mock.patch.object(transport, "connected", return_value=True),
            mock.patch("nest.backends.transport.subprocess.run", return_value=lost) as run,
            self.assertRaises(SSHError),
        ):
            transport.check("squeue --me")
        (argv,) = [call.args[0] for call in run.call_args_list]
        self.assertEqual(argv[-1], "squeue --me")  # no login was attempted
        self.assertIn("BatchMode=yes", argv)  # so OpenSSH could not prompt or use askpass
        self.assertIn("ControlMaster=no", argv)
        self.assertIn("ProxyCommand=false", argv)  # and could not reach the login node

    def test_close_without_any_command_runs_nothing(self):
        with mock.patch("nest.backends.transport.subprocess.run") as run:
            self.local().close()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
