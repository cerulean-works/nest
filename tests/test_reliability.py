"""Unit regressions for resource forwarding, timeout classification, and submission safety.

These are `unittest` cases so they also run inside the Controller image.
"""

import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import grpc

from nest.backends.slurm import (
    PENDING_BLOCKED,
    PENDING_LIMIT,
    PENDING_QUEUED,
    BuildProgress,
    SlurmBackend,
    SlurmConfig,
    SlurmJobInfo,
    classify_pending_reason,
    latest_job_state,
)
from nest.client import GATEWAY_CAP_WINDOW, _controller_error, execute_remote
from nest.config import PUBLIC_GATEWAY_DEADLINE_MAX, load_client_config, load_controller_config
from nest.controller import ExecutionService
from nest.errors import (
    ERROR_KIND_METADATA,
    INFRASTRUCTURE_ERRORS,
    JOB_ID_METADATA,
    PENDING_REASON_METADATA,
    ExecutionTimeoutError,
    InfrastructureError,
    JobBlockedError,
    QueueTimeoutError,
    RemoteCommandError,
    RpcTimeoutError,
    SlurmJobError,
    SSHError,
    SSHTimeoutError,
    SubmissionUnknownError,
)
from nest.proto import execution_pb2
from nest.remote import Resources


def completed(returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(["ssh"], returncode, stdout=stdout, stderr=stderr)


def backend(**config):
    return SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            time="00:05:00",
            work_root="/nest/jobs",
            worker_workdir="/nest",
            **config,
        )
    )


class SubmitTests(unittest.TestCase):
    def submit_command(self, result, **kwargs):
        slurm = backend()
        with mock.patch.object(slurm.transport, "_process", return_value=result) as run:
            job_id = slurm.submit("/work", "job.sbatch", **kwargs)
        run.assert_called_once()
        return job_id, run.call_args.args[0]

    def test_cpu_is_forwarded_as_cpus_per_task(self):
        job_id, command = self.submit_command(completed(stdout=b"42;cluster\n"), gpu=0, cpu=6)
        self.assertEqual(job_id, 42)
        self.assertIn(
            "sbatch --parsable --account=acct --partition=h200_256gpu --cpus-per-task=6 "
            "--time=00:05:00 job.sbatch",
            command,
        )

    def test_inherit_time_false_omits_only_the_default_time(self):
        _, command = self.submit_command(completed(stdout=b"42\n"), gpu=0, inherit_time=False)
        self.assertIn(
            "sbatch --parsable --account=acct --partition=h200_256gpu job.sbatch", command
        )

        _, command = self.submit_command(
            completed(stdout=b"42\n"), gpu=0, time="00:20:00", inherit_time=False
        )
        self.assertIn("--partition=h200_256gpu --time=00:20:00 job.sbatch", command)

    def test_zero_cpu_omits_the_flag(self):
        _, command = self.submit_command(completed(stdout=b"42\n"), gpu=1, cpu=0)
        self.assertNotIn("--cpus-per-task", command)
        self.assertIn("--gpus-per-node=1", command)

    def test_negative_cpu_is_rejected_without_ssh(self):
        slurm = backend()
        with (
            mock.patch.object(slurm.transport, "_process") as run,
            self.assertRaisesRegex(ValueError, "CPU count cannot be negative"),
        ):
            slurm.submit("/work", cpu=-1)
        run.assert_not_called()

    def test_job_id_is_read_from_the_last_output_line(self):
        output = b"nest-sbatch-started\nWelcome to the cluster\n77;cluster\n"
        job_id, _ = self.submit_command(completed(stdout=output))
        self.assertEqual(job_id, 77)

    def test_timeout_is_ambiguous_and_never_retried(self):
        slurm = backend(ssh_timeout=7)
        timeout = subprocess.TimeoutExpired(["ssh"], 7, output=b"nest-sbatch-started\n")
        with (
            mock.patch.object(slurm.transport, "_process", side_effect=timeout) as run,
            self.assertRaises(SubmissionUnknownError) as caught,
        ):
            slurm.submit("/work", "job.sbatch")
        run.assert_called_once()
        self.assertIn("timed out after 7 seconds", str(caught.exception))
        self.assertIn("will not resubmit", str(caught.exception))
        self.assertNotIsInstance(caught.exception, TimeoutError)

    def test_ssh_failure_before_the_remote_command_is_not_ambiguous(self):
        result = completed(255, stderr=b"ssh: connect to host hpc port 22: Connection refused")
        slurm = backend()
        with (
            mock.patch.object(slurm.transport, "_process", return_value=result),
            self.assertRaises(SSHError),
        ):
            slurm.submit("/work")

    def test_ssh_failure_after_sbatch_started_is_ambiguous(self):
        result = completed(
            255, stdout=b"nest-sbatch-started\n", stderr=b"Connection to hpc closed."
        )
        slurm = backend()
        with (
            mock.patch.object(slurm.transport, "_process", return_value=result) as run,
            self.assertRaises(SubmissionUnknownError),
        ):
            slurm.submit("/work")
        run.assert_called_once()

    def test_rejected_submission_is_a_remote_command_error(self):
        result = completed(1, stdout=b"nest-sbatch-started\n", stderr=b"Invalid account")
        slurm = backend()
        with (
            mock.patch.object(slurm.transport, "_process", return_value=result),
            self.assertRaises(RemoteCommandError) as caught,
        ):
            slurm.submit("/work")
        self.assertEqual(caught.exception.returncode, 1)
        self.assertIn("Invalid account", str(caught.exception))

    def test_successful_sbatch_without_job_id_is_ambiguous(self):
        slurm = backend()
        with (
            mock.patch.object(
                slurm.transport, "_process", return_value=completed(stdout=b"nest-sbatch-started\n")
            ),
            self.assertRaisesRegex(SubmissionUnknownError, "Unexpected sbatch output"),
        ):
            slurm.submit("/work")

    def test_submit_payload_names_the_execution_on_ambiguity(self):
        slurm = backend()
        with (
            mock.patch.object(slurm, "stage_payload", return_value="/nest/jobs/" + "a" * 32),
            mock.patch.object(slurm, "submit", side_effect=SubmissionUnknownError("lost")) as sub,
            self.assertRaises(SubmissionUnknownError) as caught,
        ):
            slurm.submit_payload(b"payload", gpu=0, cpu=2)
        sub.assert_called_once()
        self.assertEqual(sub.call_args.kwargs["cpu"], 2)
        self.assertIn("Execution ID: " + "a" * 32, str(caught.exception))
        self.assertIn("/nest/jobs/" + "a" * 32 + "/output.pkl", str(caught.exception))


class SshClassificationTests(unittest.TestCase):
    def test_timeout_raises_ssh_timeout(self):
        slurm = backend(ssh_timeout=3)
        with (
            mock.patch(
                "nest.backends.transport.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["ssh"], 3),
            ),
            self.assertRaises(SSHTimeoutError) as caught,
        ):
            slurm.status(1)
        error = caught.exception
        # Compatible with callers that caught the earlier generic exceptions.
        self.assertIsInstance(error, TimeoutError)
        self.assertIsInstance(error, RuntimeError)
        self.assertIsInstance(error, grpc.RpcError)
        self.assertEqual(error.code(), grpc.StatusCode.DEADLINE_EXCEEDED)

    def test_uploads_use_the_same_classification(self):
        slurm = backend()
        with (
            mock.patch(
                "nest.backends.transport.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["ssh"], 60),
            ),
            self.assertRaises(SSHTimeoutError),
        ):
            slurm.stage_payload(b"payload")

    def test_exit_255_is_an_ssh_error_and_others_are_command_errors(self):
        slurm = backend()
        with (
            mock.patch(
                "nest.backends.transport.subprocess.run",
                return_value=completed(255, stderr=b"denied"),
            ),
            self.assertRaises(SSHError),
        ):
            slurm.cancel(1)
        with (
            mock.patch(
                "nest.backends.transport.subprocess.run",
                return_value=completed(1, stderr=b"bad job"),
            ),
            self.assertRaises(RemoteCommandError),
        ):
            slurm.cancel(1)

    def test_ssh_timeout_comes_from_config(self):
        slurm = backend(ssh_timeout=12.5)
        with mock.patch(
            "nest.backends.transport.subprocess.run", return_value=completed(stdout=b"RUNNING\n")
        ) as run:
            self.assertEqual(slurm.status(5), "RUNNING")
        self.assertEqual(run.call_args.kwargs["timeout"], 12.5)


def job(state, reason=None, **fields):
    return SlurmJobInfo(job_id=9, state=state, reason=reason, **fields)


class Polling:
    remote: mock.Mock

    def wait(self, states, timeout=1.0, scontrol="", label="Slurm job", **config):
        """Polls job 9 through `states`; each poll advances the clock by one second."""
        slurm = backend(**config)
        clock = iter(range(1000))
        if isinstance(states, list):
            states = [job(state) if isinstance(state, str) else state for state in states]
        with (
            mock.patch.object(slurm, "job_info", side_effect=states),
            mock.patch.object(slurm, "_run_remote", return_value=scontrol) as self.remote,
            mock.patch("nest.backends.slurm.time.sleep"),
            mock.patch("nest.backends.slurm.time.monotonic", side_effect=lambda: next(clock)),
        ):
            slurm._wait_job(9, label, timeout, 0.1)


class WaitTests(Polling, unittest.TestCase):
    def test_job_that_never_starts_is_a_queue_timeout(self):
        with self.assertRaises(QueueTimeoutError) as caught:
            self.wait(["PENDING"] * 5, timeout=2)
        self.assertEqual(caught.exception.job_id, 9)
        self.assertNotIsInstance(caught.exception, ExecutionTimeoutError)

    def test_job_that_started_is_an_execution_timeout(self):
        with self.assertRaises(ExecutionTimeoutError) as caught:
            self.wait(["PENDING", "RUNNING", "COMPLETING", "COMPLETING"], timeout=3)
        self.assertIn("Last state: COMPLETING", str(caught.exception))

    def test_slurm_timeout_state_is_an_execution_timeout(self):
        with self.assertRaisesRegex(ExecutionTimeoutError, "exceeded its Slurm time limit"):
            self.wait(["RUNNING", "TIMEOUT"], timeout=100)

    def test_failure_state_is_a_job_error(self):
        with self.assertRaises(SlurmJobError) as caught:
            self.wait(["RUNNING", "NODE_FAIL"], timeout=100)
        self.assertEqual(str(caught.exception), "Slurm job 9 failed: NODE_FAIL")
        self.assertNotIsInstance(caught.exception, TimeoutError)

    def test_ssh_failure_while_polling_names_the_submitted_job(self):
        with self.assertRaises(SSHTimeoutError) as caught:
            self.wait(SSHTimeoutError("status query timed out"))
        self.assertEqual(caught.exception.job_id, 9)

    def test_defaults_come_from_config(self):
        slurm = backend(result_timeout=11, environment_timeout=22, poll_interval=0.5)
        with mock.patch.object(slurm, "_wait_job") as wait:
            slurm.wait_environment(3)
        wait.assert_called_once_with(3, "Environment build", 22, 0.5, on_started=None)
        with (
            mock.patch.object(slurm, "_wait_job") as wait,
            mock.patch.object(slurm, "_ssh", return_value=b"result"),
        ):
            self.assertEqual(slurm.wait_result(4, "/nest/jobs/x"), b"result")
        wait.assert_called_once_with(4, "Slurm job", 11, 0.5, on_observed=None)


class PendingReasonTests(unittest.TestCase):
    def test_reasons_are_classified_by_whether_waiting_clears_them(self):
        cases = {
            None: PENDING_QUEUED,
            "Priority": PENDING_QUEUED,
            "Resources": PENDING_QUEUED,
            "Dependency": PENDING_QUEUED,
            "SomethingNew": PENDING_QUEUED,
            "MaxGRESPerAccount": PENDING_LIMIT,
            "QOSMaxGRESPerUser": PENDING_LIMIT,
            "AssocGrpGRES": PENDING_LIMIT,
            "AssocGrpCPUMinutesLimit": PENDING_LIMIT,
            "QOSMaxWallDurationPerJobLimit": PENDING_BLOCKED,
            "QOSMinGRES": PENDING_BLOCKED,
            "PartitionConfig": PENDING_BLOCKED,
            "InvalidQOS": PENDING_BLOCKED,
            "JobHeldUser": PENDING_BLOCKED,
        }
        for reason, category in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(classify_pending_reason(reason), category)

    def test_job_info_parses_squeue_fields(self):
        slurm = backend()
        with mock.patch.object(
            slurm, "_run_remote", return_value="PENDING|MaxGRESPerAccount|gpu|normal|acct"
        ) as remote:
            info = slurm.job_info(9)
        self.assertEqual(
            info, job("PENDING", "MaxGRESPerAccount", partition="gpu", qos="normal", account="acct")
        )
        self.assertIn("--format='%T|%r|%P|%q|%a|%N'", remote.call_args.args[0])
        self.assertEqual(info.pending_category, PENDING_LIMIT)

    def test_job_info_reads_a_short_squeue_line(self):
        # Fields `squeue` leaves out are empty: the state alone is still an answer.
        slurm = backend()
        for line, expected in (
            ("RUNNING", job("RUNNING")),
            ("PENDING|Resources", job("PENDING", "Resources")),
        ):
            with (
                self.subTest(line=line),
                mock.patch.object(slurm, "_run_remote", return_value=line),
            ):
                self.assertEqual(slurm.job_info(9), expected)

    def test_job_info_reads_every_run_of_a_requeued_job(self):
        slurm = backend()
        # As sacct answers a job Slurm requeued: one line per run, all of them
        # only when it is asked for duplicates (-D).
        runs = "PREEMPTED\nREQUEUED\nCOMPLETED"

        def answer(command: str) -> str:
            if command.startswith("squeue"):
                return ""
            return runs if "-D" in command else runs.splitlines()[0]

        with mock.patch.object(slurm, "_run_remote", side_effect=answer) as remote:
            self.assertEqual(slurm.job_info(9), job("COMPLETED"))
        self.assertEqual(
            [call.args[0].split(" ")[0] for call in remote.call_args_list], ["squeue", "sacct"]
        )
        self.assertIn("sacct -X -n -P -D --jobs=9 --format=State", remote.call_args_list[1].args[0])

    def test_job_info_reports_a_requeued_job_still_running_as_running(self):
        slurm = backend()
        with mock.patch.object(
            slurm, "_run_remote", side_effect=["", "PREEMPTED\nREQUEUED\nRUNNING"]
        ):
            self.assertEqual(slurm.job_info(9).state, "RUNNING")
        # Only requeue markers: the next run is not in accounting yet.
        with mock.patch.object(slurm, "_run_remote", side_effect=["", "REQUEUED\nREQUEUE_HOLD"]):
            self.assertEqual(slurm.job_info(9).state, "REQUEUE_HOLD")

    def test_job_info_treats_none_as_no_reason(self):
        slurm = backend()
        with mock.patch.object(slurm, "_run_remote", return_value="RUNNING|None|gpu|normal|acct"):
            info = slurm.job_info(9)
        self.assertIsNone(info.reason)
        self.assertIsNone(info.pending_category)
        with mock.patch.object(slurm, "_run_remote", return_value="RUNNING|None|gpu|normal|acct"):
            self.assertEqual(slurm.status(9), "RUNNING")

    def test_job_info_falls_back_to_sacct_state(self):
        slurm = backend()
        with mock.patch.object(slurm, "_run_remote", side_effect=["", "COMPLETED"]):
            self.assertEqual(slurm.job_info(9), job("COMPLETED"))


class QueueBatchTests(unittest.TestCase):
    ROW = "8|RUNNING|None|gpu|normal|acct|fake-node1\n"
    LOST = "slurm_load_jobs error: Socket timed out on send/recv operation\n"
    DEPARTED = "slurm_load_jobs error: Invalid job id specified\n"
    WELL = "nest-rc=0\n"
    BADLY = "nest-rc=1\n"

    def answer(self, slurm, output):
        return mock.patch.object(slurm, "_ssh_bounded", return_value=output.encode())

    def test_the_queue_names_how_it_ended_after_its_rows(self):
        slurm = backend()
        with self.answer(slurm, self.ROW + self.WELL) as remote:
            self.assertEqual(list(slurm.queue_batch([7, 8])), [8])
        self.assertIn(
            "{ squeue --noheader --jobs=7,8 --format='%i|%T|%r|%P|%q|%a|%N'; "
            'echo "nest-rc=$?"; } 2>&1',
            remote.call_args.args[0],
        )

    def test_a_job_that_ended_well_without_a_row_has_left_the_queue(self):
        slurm = backend()
        for output, listed in ((self.ROW, [8]), ("", [])):
            with self.subTest(output=output), self.answer(slurm, output + self.WELL):
                self.assertEqual(list(slurm.queue_batch([7, 8])), listed)

    def test_a_job_slurm_no_longer_knows_has_left_the_queue(self):
        slurm = backend()
        with self.answer(slurm, self.DEPARTED + self.BADLY):
            self.assertEqual(slurm.queue_batch([8]), {})

    def test_an_answer_that_failed_without_saying_why_fails_the_chunk(self):
        # No row, no error line and an error status: a `squeue` that was killed or
        # gave up says nothing about any job, so none is known to have left.
        slurm = backend()
        for output in (self.BADLY, self.ROW + self.BADLY, ""):
            with self.subTest(output=output), self.answer(slurm, output):
                with self.assertRaises(RemoteCommandError) as caught:
                    slurm.queue_batch([7, 8])
                self.assertNotIn("Socket timed out", str(caught.exception))

    def test_an_answer_without_its_exit_status_fails_the_chunk(self):
        slurm = backend()
        for output in (self.ROW, ""):
            with (
                self.subTest(output=output),
                self.answer(slurm, output),
                self.assertRaises(RemoteCommandError),
            ):
                slurm.queue_batch([7, 8])

    def test_another_error_fails_the_chunk_whatever_was_listed(self):
        # The row of one job, then an error, and no row of the other: the job left
        # out is not known to have left the queue, so nothing of the chunk is read.
        slurm = backend()
        for output in (
            self.ROW + self.LOST + self.WELL,
            self.LOST + self.ROW + self.WELL,
            self.LOST + self.BADLY,
            self.DEPARTED + self.LOST + self.BADLY,
        ):
            with self.subTest(output=output), self.answer(slurm, output):
                with self.assertRaises(RemoteCommandError) as caught:
                    slurm.queue_batch([7, 8])
                self.assertIn("Socket timed out", str(caught.exception))

    def test_a_row_beside_an_error_that_is_not_explained_fails_the_chunk(self):
        # Rows printed, then an error that `Invalid job id specified` explains:
        # a job that is missing may be the one the error is about, or not.
        slurm = backend()
        for output in (self.ROW + self.BADLY, self.ROW + self.DEPARTED + self.BADLY):
            with self.subTest(output=output), self.answer(slurm, output):
                with self.assertRaises(RemoteCommandError) as caught:
                    slurm.queue_batch([7, 8])
                self.assertIn("status 1", str(caught.exception))

    def test_a_departed_job_line_among_rows_that_ended_well_costs_them_nothing(self):
        slurm = backend()
        for output in (self.ROW + self.DEPARTED + self.WELL, self.DEPARTED + self.ROW + self.WELL):
            with self.subTest(output=output), self.answer(slurm, output):
                self.assertEqual(list(slurm.queue_batch([7, 8])), [8])


class LatestJobStateTests(unittest.TestCase):
    def test_the_newest_record_is_the_jobs_whatever_it_says(self):
        # `sacct -D` prints a job's records oldest first.
        for states, expected in (
            (["PREEMPTED", "REQUEUED"], "REQUEUED"),
            (["FAILED", "REQUEUED"], "REQUEUED"),
            (["PREEMPTED", "REQUEUED", "RUNNING"], "RUNNING"),
            (["COMPLETED"], "COMPLETED"),
            (["UNKNOWN", "COMPLETED"], "COMPLETED"),
        ):
            with self.subTest(states=states):
                self.assertEqual(latest_job_state(states), expected)

    def test_empty_lines_are_skipped_and_nothing_is_raised(self):
        for states, expected in (
            (["COMPLETED", ""], "COMPLETED"),
            (["", "COMPLETED"], "COMPLETED"),
            (["COMPLETED", "", "RUNNING"], "RUNNING"),
            (["", "REQUEUED"], "REQUEUED"),
        ):
            with self.subTest(states=states):
                self.assertEqual(latest_job_state(states), expected)

    def test_only_empty_lines_or_no_line_gives_no_state(self):
        for states in ([], [""], ["", ""]):
            with self.subTest(states=states):
                self.assertEqual(latest_job_state(states), "")

    def test_a_newest_requeue_marker_hides_no_older_record(self):
        # Not final yet: the next run is not in accounting, and the older record
        # is a run that ended.
        self.assertEqual(latest_job_state(["PREEMPTED", "REQUEUED"]), "REQUEUED")
        self.assertEqual(latest_job_state(["COMPLETED", "REQUEUE_FED"]), "REQUEUE_FED")
        self.assertNotEqual(latest_job_state(["PREEMPTED", "REQUEUED"]), "PREEMPTED")


class FinalStatesTests(unittest.TestCase):
    """The batched read of a job's final state, with the time its own submission began."""

    BEGUN = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)
    OLD = "12|2020-01-01T00:00:00|COMPLETED"
    OWN = "12|2026-12-27T10:00:00|RUNNING"

    def final_states(self, output, since=None):
        slurm = backend()
        with mock.patch.object(slurm, "_ssh_bounded", return_value=output.encode()) as remote:
            result = slurm.final_states([12], {12: self.BEGUN} if since is None else since)
        self.assertEqual(
            remote.call_args.args[0],
            "TZ=UTC sacct -X -n -P -D --jobs=12 --format=JobID,Submit,State",
        )
        return result

    def test_the_submit_time_is_asked_for_and_parsed(self):
        self.assertEqual(self.final_states("12|2026-12-27T10:00:01|COMPLETED\n"), {12: "COMPLETED"})

    def test_a_record_from_before_the_attempts_own_submission_is_not_the_jobs(self):
        # Slurm gave the ID to a newer job; the older job's record must not end it.
        self.assertEqual(self.final_states(self.OLD), {})
        self.assertEqual(self.final_states(self.OLD + "\n" + self.OWN), {12: "RUNNING"})
        # Wherever it comes among the job's records, by the file's order.
        self.assertEqual(self.final_states(self.OWN + "\n" + self.OLD), {12: "RUNNING"})

    def test_no_margin_is_allowed_for_a_clock_difference(self):
        # A wrong final state cannot be taken back: a record dated before the second
        # of the submission is not the job's, by however little.
        second_before = (self.BEGUN - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")
        self.assertEqual(self.final_states(f"12|{second_before}|COMPLETED\n"), {})
        # The database's time may have a fraction of a second; `Submit` has none, so
        # the job's own record of that same second counts.
        begun = self.BEGUN.replace(microsecond=130125)
        same_second = self.BEGUN.strftime("%Y-%m-%dT%H:%M:%S")
        self.assertEqual(
            self.final_states(f"12|{same_second}|COMPLETED\n", {12: begun}), {12: "COMPLETED"}
        )
        self.assertEqual(self.final_states(f"12|{second_before}|COMPLETED\n", {12: begun}), {})

    def test_a_record_without_a_readable_submit_time_leaves_the_job_alone(self):
        for stamp in ("Unknown", "None", "", "not a time", "2026-13-45T99:00:00"):
            with self.subTest(stamp=stamp):
                self.assertEqual(self.final_states(f"12|{stamp}|COMPLETED\n"), {})
                # Also when it is newer than a record that could be read.
                self.assertEqual(self.final_states(f"{self.OWN}\n12|{stamp}|COMPLETED"), {})
        self.assertEqual(self.final_states("12|COMPLETED\n"), {})

    def test_a_job_without_the_time_its_submission_began_is_left_alone(self):
        self.assertEqual(self.final_states(self.OWN + "\n12|2026-12-27T10:00:01|COMPLETED", {}), {})
        self.assertEqual(
            self.final_states(self.OWN + "\n12|2026-12-27T10:00:01|COMPLETED", {7: self.BEGUN}), {}
        )

    def test_without_submission_times_every_record_counts(self):
        slurm = backend()
        with mock.patch.object(slurm, "_ssh_bounded", return_value=(self.OLD + "\n").encode()):
            self.assertEqual(slurm.final_states([12]), {12: "COMPLETED"})

    def test_a_maybe_requeued_run_is_left_to_the_sweep_and_a_requeue_marker_is_reported(self):
        # `PREEMPTED` alone may be a run Slurm requeued: not read as final here.
        self.assertEqual(self.final_states("12|2026-12-27T10:00:00|PREEMPTED\n"), {})
        # `REQUEUED` says the job is not final yet; the caller applies nothing.
        self.assertEqual(self.final_states("12|2026-12-27T10:00:00|REQUEUED\n"), {12: "REQUEUED"})


class PendingWaitTests(Polling, unittest.TestCase):
    gpu_limit = job("PENDING", "MaxGRESPerAccount", partition="gpu", qos="normal", account="acct")
    bad_partition = job("PENDING", "PartitionConfig", partition="gpu", qos="normal", account="a")

    def test_normal_congestion_only_ends_in_the_queue_deadline(self):
        with self.assertRaises(QueueTimeoutError) as caught:
            self.wait([job("PENDING", "Priority")] * 3 + [job("PENDING", "Resources")] * 3, 4)
        error = caught.exception
        self.assertNotIsInstance(error, JobBlockedError)
        self.assertEqual(error.pending_reason, "Resources")
        self.assertIn("did not start within 4 seconds. Last state: PENDING.", str(error))
        self.assertIn("Pending reason: Resources", str(error))
        self.assertIn("Pending reasons seen: Priority, Resources.", str(error))

    def test_congestion_shorter_than_the_deadline_completes(self):
        self.wait([job("PENDING", "Priority")] * 3 + [job("RUNNING"), job("COMPLETED")], 10)

    def test_gpu_limit_waits_until_the_deadline_and_explains_why(self):
        with (
            self.assertLogs("nest.backends.slurm", "WARNING") as logs,
            self.assertRaises(QueueTimeoutError) as caught,
        ):
            self.wait([self.gpu_limit] * 5, 3, scontrol="JobId=9 ReqTRES=cpu=1,gres/gpu=8")
        error = caught.exception
        self.assertNotIsInstance(error, JobBlockedError)
        self.assertEqual((error.job_id, error.pending_reason), (9, "MaxGRESPerAccount"))
        message = str(error)
        self.assertIn(
            "Pending reason: MaxGRESPerAccount (partition=gpu qos=normal account=acct "
            "requested=cpu=1,gres/gpu=8)",
            message,
        )
        self.assertIn("QoS or association limit", message)
        self.assertIn("The job was not cancelled.", message)
        # Warned once, when the reason first appeared, with the job's context.
        [warning] = logs.output
        self.assertIn("reason=MaxGRESPerAccount", warning)
        self.assertIn("requested=cpu=1,gres/gpu=8", warning)

    def test_scontrol_is_queried_once_per_reason(self):
        with self.assertRaises(QueueTimeoutError):
            self.wait([self.gpu_limit] * 5, 3, scontrol="ReqTRES=gres/gpu=8")
        self.remote.assert_called_once_with("scontrol show job --oneliner 9")

    def test_scontrol_failure_does_not_hide_the_reason(self):
        slurm = backend()
        clock = iter(range(1000))
        with (
            mock.patch.object(slurm, "job_info", side_effect=[self.gpu_limit] * 3),
            mock.patch.object(slurm, "_run_remote", side_effect=RemoteCommandError("no")),
            mock.patch("nest.backends.slurm.time.sleep"),
            mock.patch("nest.backends.slurm.time.monotonic", side_effect=lambda: next(clock)),
            self.assertRaises(QueueTimeoutError) as caught,
        ):
            slurm._wait_job(9, "Slurm job", 2, 0.1)
        self.assertEqual(caught.exception.pending_reason, "MaxGRESPerAccount")
        self.assertNotIn("requested=", str(caught.exception))

    def test_gpu_limit_stops_early_when_a_limit_timeout_is_set(self):
        with self.assertRaises(JobBlockedError) as caught:
            self.wait([self.gpu_limit] * 10, 100, limit_timeout=2)
        error = caught.exception
        self.assertIsInstance(error, QueueTimeoutError)
        self.assertEqual(error.pending_reason, "MaxGRESPerAccount")
        self.assertIn("after 2 seconds pending on a QoS or association limit", str(error))
        self.assertIn("scancel 9", str(error))

    def test_incompatible_partition_stops_before_the_deadline(self):
        with self.assertRaises(JobBlockedError) as caught:
            self.wait(
                [job("PENDING", "Priority")] + [self.bad_partition] * 10, 600, blocked_timeout=3
            )
        error = caught.exception
        self.assertEqual(error.job_id, 9)
        self.assertEqual(error.pending_reason, "PartitionConfig")
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        message = str(error)
        self.assertIn(
            "after 3 seconds pending for a reason it cannot outwait: PartitionConfig", message
        )
        self.assertIn("does not fit partition gpu", message)
        self.assertIn("The job was not cancelled", message)

    def test_blocked_timer_restarts_when_the_job_moves_on(self):
        states = [self.bad_partition, self.bad_partition, job("PENDING", "Priority")]
        states += [self.bad_partition, self.bad_partition, job("RUNNING"), job("COMPLETED")]
        self.wait(states, 100, blocked_timeout=2)

    def test_blocked_job_is_cancelled_only_when_configured(self):
        slurm = backend(blocked_timeout=0, cancel_blocked=True)
        with (
            mock.patch.object(slurm, "job_info", return_value=self.bad_partition),
            mock.patch.object(slurm, "_run_remote", return_value="") as remote,
            self.assertRaises(JobBlockedError) as caught,
        ):
            slurm._wait_job(9, "Slurm job", 100, 0.1)
        remote.assert_any_call("scancel 9")
        self.assertIn("requested its cancellation and will not resubmit it", str(caught.exception))

    def test_failed_cancellation_keeps_the_diagnostic(self):
        slurm = backend(blocked_timeout=0, cancel_blocked=True)
        with (
            mock.patch.object(slurm, "job_info", return_value=self.bad_partition),
            mock.patch.object(slurm, "_with_details", side_effect=lambda info: info),
            mock.patch.object(slurm, "cancel", side_effect=SSHError("unreachable")),
            self.assertRaises(JobBlockedError) as caught,
        ):
            slurm._wait_job(9, "Slurm job", 100, 0.1)
        self.assertEqual(caught.exception.pending_reason, "PartitionConfig")
        self.assertIn("Cancelling it failed, so it may still be queued", str(caught.exception))

    def test_a_job_that_started_reports_no_pending_reasons_when_it_times_out(self):
        # Waiting in the queue before it ran does not explain a started job's end (#376).
        with self.assertRaises(ExecutionTimeoutError) as caught:
            self.wait([self.gpu_limit, job("RUNNING"), job("RUNNING"), job("RUNNING")], 3)
        self.assertIn("did not finish within 3 seconds", str(caught.exception))
        self.assertNotIn("Pending reasons seen", str(caught.exception))

    def test_a_started_then_failed_build_leads_with_its_own_failure(self):
        down = job("PENDING", "Priority")
        for states in (
            [down, job("RUNNING"), job("FAILED")],
            # Ended between two polls: FAILED is reached only by a job that ran.
            [down, job("FAILED")],
            [down, job("OUT_OF_MEMORY")],
        ):
            with self.subTest(states=[s.state for s in states]):
                with self.assertRaises(SlurmJobError) as caught:
                    self.wait(states, 10, label="Environment build")
                self.assertEqual(
                    str(caught.exception), f"Environment build 9 failed: {states[-1].state}"
                )

    def test_a_started_job_past_its_time_limit_reports_no_pending_reasons(self):
        with self.assertRaises(ExecutionTimeoutError) as caught:
            self.wait([job("PENDING", "Priority"), job("TIMEOUT")], 10)
        self.assertNotIn("Pending reasons seen", str(caught.exception))

    def test_a_job_that_never_started_keeps_its_pending_reasons(self):
        with self.assertRaises(SlurmJobError) as caught:
            self.wait([self.gpu_limit, job("CANCELLED")], 10)
        self.assertIn(
            "failed: CANCELLED Pending reasons seen: MaxGRESPerAccount.", str(caught.exception)
        )

    def test_zero_timeouts_from_the_environment_stop_at_the_first_observation(self):
        from nest.controller import build_backend

        config = load_controller_config(
            {
                "NEST_EXECUTOR": "slurm",
                "NEST_SLURM_HOST": "hpc",
                "NEST_SLURM_ACCOUNT": "acct",
                "NEST_SLURM_WORKDIR": "/nest",
                "NEST_PENDING_BLOCKED_TIMEOUT": "0",
                "NEST_PENDING_LIMIT_TIMEOUT": "0",
            }
        )
        slurm = build_backend(config)
        assert slurm is not None
        self.assertEqual((slurm.config.blocked_timeout, slurm.config.limit_timeout), (0, 0))
        for info in (self.bad_partition, self.gpu_limit):
            with (
                self.subTest(reason=info.reason),
                mock.patch.object(slurm, "job_info", return_value=info) as poll,
                mock.patch.object(slurm, "_with_details", side_effect=lambda job: job),
                mock.patch("nest.backends.slurm.time.sleep"),
                self.assertRaises(JobBlockedError),
            ):
                slurm._wait_job(9, "Slurm job", 600, 0.1)
            poll.assert_called_once()

    def test_negative_pending_timeouts_are_rejected(self):
        with self.assertRaises(ValueError):
            backend(blocked_timeout=-1)
        with self.assertRaises(ValueError):
            backend(limit_timeout=-1)


GATEWAY_RESET = "Stream removed (RST_STREAM (Received RST_STREAM with error code 0))"
"""The details grpc gave for Envoy's reset at the deadline (CI, #204 and dev 3f5c4c1)."""


class FakeCall(grpc.RpcError):
    def __init__(self, code, details="", metadata=()):
        self._code, self._details, self._metadata = code, details, metadata

    def code(self):
        return self._code

    def details(self):
        return self._details

    def trailing_metadata(self):
        return self._metadata


class ClientClassificationTests(unittest.TestCase):
    def test_every_kind_round_trips(self):
        for kind, error_class in INFRASTRUCTURE_ERRORS.items():
            with self.subTest(kind=kind):
                call = FakeCall(
                    error_class.status,
                    "message",
                    ((ERROR_KIND_METADATA, kind), (JOB_ID_METADATA, "123")),
                )
                error = _controller_error(call, "addr", 900)
                self.assertIs(type(error), error_class)
                assert isinstance(error, InfrastructureError)
                self.assertEqual(error.job_id, 123)
                self.assertEqual(str(error), "message")
                self.assertEqual(error.code(), error_class.status)

    def test_pending_reason_round_trips(self):
        call = FakeCall(
            grpc.StatusCode.FAILED_PRECONDITION,
            "blocked",
            (
                (ERROR_KIND_METADATA, "job_blocked"),
                (JOB_ID_METADATA, "5"),
                (PENDING_REASON_METADATA, "MaxGRESPerAccount"),
            ),
        )
        error = _controller_error(call, "addr", 900)
        assert isinstance(error, JobBlockedError)
        self.assertEqual((error.job_id, error.pending_reason), (5, "MaxGRESPerAccount"))
        queued = FakeCall(
            grpc.StatusCode.DEADLINE_EXCEEDED, "q", ((ERROR_KIND_METADATA, "queue_timeout"),)
        )
        error = _controller_error(queued, "addr", 900)
        assert isinstance(error, QueueTimeoutError)
        self.assertIsNone(error.pending_reason)

    def test_deadline_without_kind_is_an_rpc_timeout(self):
        error = _controller_error(FakeCall(grpc.StatusCode.DEADLINE_EXCEEDED), "addr", 12)
        self.assertIsInstance(error, RpcTimeoutError)
        self.assertIn("within 12 seconds", str(error))

    def test_unavailable_without_kind_is_a_controller_connection_error(self):
        error = _controller_error(FakeCall(grpc.StatusCode.UNAVAILABLE), "addr", 900)
        self.assertIs(type(error), ConnectionError)

    def test_unclassified_errors_are_reraised(self):
        self.assertIsNone(_controller_error(FakeCall(grpc.StatusCode.INTERNAL), "addr", 900))

    def test_a_stream_reset_at_the_deadline_is_an_rpc_timeout(self):
        # The gateway enforces the same grpc-timeout; after response headers it can
        # only reset the stream, which grpc reports as INTERNAL.
        reset = FakeCall(grpc.StatusCode.INTERNAL, GATEWAY_RESET)
        for elapsed in (5.0, 5.2, 4.95):  # 4.95: grpc's millisecond truncation of the header
            error = _controller_error(reset, "addr", 5, elapsed=elapsed)
            self.assertIsInstance(error, RpcTimeoutError)
            self.assertIn("within 5 seconds", str(error))
        # A reset with time left (well before the deadline, or just outside the
        # slack), or one the caller did not time, stays an INTERNAL error.
        for elapsed in (3.0, 4.85, None):
            self.assertIsNone(_controller_error(reset, "addr", 5, elapsed=elapsed))
        # Nor is any other status that arrives at the deadline.
        other = FakeCall(grpc.StatusCode.UNKNOWN, "boom")
        self.assertIsNone(_controller_error(other, "addr", 5, elapsed=5.0))

    def test_a_genuine_internal_error_at_the_deadline_is_not_a_timeout(self):
        # Only the peer's NO_ERROR reset is the gateway's deadline. The Controller's
        # own INTERNAL, or a reset with an error code, stays as it came, even at or
        # past the deadline.
        for details in (
            "Exception iterating responses: boom",
            "Stream removed (RST_STREAM (Received RST_STREAM with error code 2))",
            "",
        ):
            call = FakeCall(grpc.StatusCode.INTERNAL, details)
            for elapsed in (4.95, 5.0, 6.0):
                with self.subTest(details=details, elapsed=elapsed):
                    self.assertIsNone(_controller_error(call, "addr", 5, elapsed=elapsed))
        # A classified INTERNAL keeps its own type at the deadline.
        failed = FakeCall(
            grpc.StatusCode.INTERNAL, GATEWAY_RESET, ((ERROR_KIND_METADATA, "slurm_job_failed"),)
        )
        self.assertIsInstance(_controller_error(failed, "addr", 5, elapsed=5.0), SlurmJobError)

    def test_a_reset_at_the_gateway_limit_with_time_left_is_an_rpc_timeout(self):
        # Through a gateway the SDK does not know, a deadline above the gateway's
        # grpc_timeout_header_max still ends there, with the same NO_ERROR reset.
        cap = PUBLIC_GATEWAY_DEADLINE_MAX
        reset = FakeCall(grpc.StatusCode.INTERNAL, GATEWAY_RESET)
        for elapsed in (cap - 0.05, cap, cap + 1.5):
            with self.subTest(elapsed=elapsed):
                error = _controller_error(reset, "addr", 1800, elapsed=elapsed)
                self.assertIsInstance(error, RpcTimeoutError)
                self.assertIn(f"was ended after {cap:g} seconds", str(error))
                self.assertIn("NEST_RPC_TIMEOUT (1800 seconds) still had time left", str(error))
                self.assertIn("a gateway in front of this Controller likely ended it", str(error))
                self.assertIn(f"at most {cap:g} seconds", str(error))
        # A reset away from the limit, untimed, or any other INTERNAL at it, stays.
        for elapsed in (cap - 50, cap + GATEWAY_CAP_WINDOW, 1500.0, None):
            with self.subTest(elapsed=elapsed):
                self.assertIsNone(_controller_error(reset, "addr", 1800, elapsed=elapsed))
        for details in ("Exception iterating responses", GATEWAY_RESET.replace("0)", "2)")):
            call = FakeCall(grpc.StatusCode.INTERNAL, details)
            self.assertIsNone(_controller_error(call, "addr", 1800, elapsed=cap))
        # At or below the limit, the reset at the limit is the call's own deadline.
        error = _controller_error(reset, "addr", cap, elapsed=cap)
        self.assertIsInstance(error, RpcTimeoutError)
        self.assertIn(f"within {cap:g} seconds", str(error))

    def test_deadline_exceeded_at_the_gateway_limit_with_time_left_is_the_limit(self):
        # The gateway's limit can also end the call as DEADLINE_EXCEEDED from a
        # peer (the gateway's reply, or the Controller's when the capped deadline
        # reaches it first), long before the client's own deadline.
        cap = PUBLIC_GATEWAY_DEADLINE_MAX
        expired = FakeCall(grpc.StatusCode.DEADLINE_EXCEEDED, "Deadline Exceeded")
        for elapsed in (cap - 0.05, cap, cap + 1.5):
            with self.subTest(elapsed=elapsed):
                error = _controller_error(expired, "addr", 1800, elapsed=elapsed)
                self.assertIsInstance(error, RpcTimeoutError)
                self.assertIn(f"was ended after {cap:g} seconds", str(error))
                self.assertIn("NEST_RPC_TIMEOUT (1800 seconds) still had time left", str(error))
        # Away from the limit or untimed, it is still the client's deadline message.
        for elapsed in (cap - 50, cap + GATEWAY_CAP_WINDOW, 1799.95, None):
            with self.subTest(elapsed=elapsed):
                error = _controller_error(expired, "addr", 1800, elapsed=elapsed)
                self.assertIsInstance(error, RpcTimeoutError)
                self.assertIn("within 1800 seconds", str(error))
        # A NEST_RPC_TIMEOUT just above the limit that expires inside the window is
        # the call's own deadline, whichever way it ended.
        reset = FakeCall(grpc.StatusCode.INTERNAL, GATEWAY_RESET)
        for call in (expired, reset):
            with self.subTest(code=call.code()):
                error = _controller_error(call, "addr", cap + 1, elapsed=cap + 1)
                self.assertIsInstance(error, RpcTimeoutError)
                self.assertIn(f"within {cap + 1:g} seconds", str(error))
        # A classified DEADLINE_EXCEEDED keeps its own type at the limit.
        queued = FakeCall(
            grpc.StatusCode.DEADLINE_EXCEEDED, "q", ((ERROR_KIND_METADATA, "queue_timeout"),)
        )
        self.assertIsInstance(
            _controller_error(queued, "addr", 1800, elapsed=cap), QueueTimeoutError
        )

    def test_an_unmatched_internal_near_the_deadline_is_logged_at_debug(self):
        secret = "Exception iterating responses: token=nest_secret_payload"
        cases = [
            (FakeCall(grpc.StatusCode.INTERNAL, secret), 5, 4.0, "reset_code=none"),
            (FakeCall(grpc.StatusCode.INTERNAL, secret), 5, 6.5, "reset_code=none"),
            (
                FakeCall(grpc.StatusCode.INTERNAL, GATEWAY_RESET.replace("0)", "2)")),
                5,
                5.0,
                "reset_code=2",
            ),
            (FakeCall(grpc.StatusCode.INTERNAL, ""), 1800, PUBLIC_GATEWAY_DEADLINE_MAX, ""),
        ]
        for call, timeout, elapsed, expected in cases:
            with (
                self.subTest(details=call.details(), elapsed=elapsed),
                self.assertLogs("nest.client", "DEBUG") as logs,
            ):
                self.assertIsNone(_controller_error(call, "addr", timeout, elapsed=elapsed))
            [line] = logs.output
            self.assertTrue(line.startswith("DEBUG:"), line)
            self.assertIn("not a deadline reset", line)
            self.assertIn(f"elapsed={elapsed:.3f} timeout={timeout:g}", line)
            self.assertIn(expected, line)
            self.assertIn(f"details_length={len(call.details())}", line)
            self.assertNotIn("nest_secret", line)
            self.assertNotIn("Exception iterating", line)
        # Nothing is logged for the reset it maps, far from the deadline, untimed,
        # or for a classified or non-INTERNAL error.
        quiet = [
            (FakeCall(grpc.StatusCode.INTERNAL, GATEWAY_RESET), 5.0),
            (FakeCall(grpc.StatusCode.INTERNAL, secret), 2.9),
            (FakeCall(grpc.StatusCode.INTERNAL, secret), None),
            (FakeCall(grpc.StatusCode.UNKNOWN, secret), 5.0),
            (
                FakeCall(
                    grpc.StatusCode.INTERNAL, secret, ((ERROR_KIND_METADATA, "slurm_job_failed"),)
                ),
                5.0,
            ),
        ]
        for call, elapsed in quiet:
            with self.subTest(elapsed=elapsed), self.assertNoLogs("nest.client", "DEBUG"):
                _controller_error(call, "addr", 5, elapsed=elapsed)
        # Far past either deadline (here between the gateway's limit and a longer
        # NEST_RPC_TIMEOUT, or long after the call's own), nothing is logged either.
        for timeout, elapsed in ((1800, 1500.0), (5, 7.5)):
            call = FakeCall(grpc.StatusCode.INTERNAL, secret)
            with (
                self.subTest(timeout=timeout, elapsed=elapsed),
                self.assertNoLogs("nest.client", "DEBUG"),
            ):
                self.assertIsNone(_controller_error(call, "addr", timeout, elapsed=elapsed))

    def run_reset(self, *, execute_takes=None, select_takes=None, details=None):
        """`execute_remote` with a 5 s timeout and an INTERNAL error (the gateway's
        reset unless `details` says otherwise) raised by the Execute call
        (`execute_takes` seconds after it is sent) or by Project selection
        (`select_takes` seconds in), on a fake monotonic clock."""
        now = [100.0]
        reset = FakeCall(grpc.StatusCode.INTERNAL, GATEWAY_RESET if details is None else details)

        def after(seconds):
            def fail(*args, **kwargs):
                now[0] += seconds
                raise reset

            return fail

        execute = mock.MagicMock()
        execute.initial_metadata.return_value = ()
        if execute_takes is not None:
            execute.__iter__.side_effect = after(execute_takes)
        channel = mock.MagicMock()
        channel.unary_stream.return_value = mock.Mock(return_value=execute)
        opened = mock.MagicMock()
        opened.__enter__.return_value = channel
        request = SimpleNamespace(
            payload=b"",
            nodes=0,
            time="",
            memory="",
            partition="",
            job_name="",
            gpu_type="",
            HasField=lambda _name: False,
        )
        config = load_client_config({"NEST_RPC_TIMEOUT": "5"})
        with (
            mock.patch("nest.client.time", SimpleNamespace(monotonic=lambda: now[0])),
            mock.patch("nest.client.build_request", return_value=request),
            mock.patch("nest.client.required_features", return_value=()),
            mock.patch("nest.client.load_client_config", return_value=config),
            mock.patch("nest.client._session", return_value=None),
            mock.patch("nest.client._channel", return_value=opened),
            mock.patch("nest.client.ControllerFeatures"),
            mock.patch(
                "nest.client.select_project",
                side_effect=after(select_takes) if select_takes is not None else None,
                return_value=None,
            ),
            self.assertRaises(grpc.RpcError) as caught,
        ):
            execute_remote(lambda: None, Resources(), None)
        return caught.exception, reset

    def test_execute_remote_times_the_reset_from_the_execute_call(self):
        error, reset = self.run_reset(execute_takes=5.0)
        self.assertIsInstance(error, RpcTimeoutError)
        self.assertIs(error.__cause__, reset)
        # With time left on the call, the reset is raised as it came.
        error, reset = self.run_reset(execute_takes=3.0)
        self.assertIs(error, reset)
        # An INTERNAL error before Execute was sent is never its timeout, however
        # long that step took.
        error, reset = self.run_reset(select_takes=6.0)
        self.assertIs(error, reset)
        # The Controller's own INTERNAL from Execute at the deadline stays INTERNAL.
        error, reset = self.run_reset(execute_takes=5.0, details="Exception iterating responses")
        self.assertIs(error, reset)

    def test_rpc_timeout_setting(self):
        def timeout(value):
            return load_client_config({"NEST_RPC_TIMEOUT": value}).rpc_timeout

        self.assertEqual(timeout(""), 900)
        self.assertEqual(timeout("2.5"), 2.5)
        for bad in ("0", "-1", "soon", "inf", "nan"):
            with self.assertRaises(ValueError):
                timeout(bad)


class Aborted(Exception):
    pass


class FakeContext:
    def __init__(self):
        self.metadata = ()
        self.status = None

    def invocation_metadata(self):
        return ()

    def set_trailing_metadata(self, metadata):
        self.metadata = metadata

    def abort(self, code, details):
        self.status, self._details = code, details
        raise Aborted

    def code(self):
        return self.status

    def details(self):
        return getattr(self, "_details", None)


class ControllerTests(unittest.TestCase):
    def execute(self, backend, **fields):
        context = FakeContext()
        service = ExecutionService(backend)
        with mock.patch.dict("os.environ", {"NEST_EXECUTOR": "slurm"}):
            try:
                result = service.Execute(execution_pb2.ExecuteRequest(**fields), context)
            except Aborted:
                result = None
        return result, context

    def test_cpu_and_gpu_are_forwarded_to_worker_only(self):
        calls = {}

        def submit_payload(payload, **kwargs):
            calls["submit"] = kwargs
            return 5, "/nest/jobs/x"

        def prepare(**kwargs):
            calls["prepare"] = kwargs
            return "/nest/environments/" + "b" * 64

        fake = SimpleNamespace(
            submit_payload=submit_payload,
            prepare_environment_bytes=prepare,
            wait_result=lambda job_id, job_dir: b"result",
        )
        environment = execution_pb2.EnvironmentFiles(pyproject_toml=b"p", uv_lock=b"l")
        result, _ = self.execute(fake, payload=b"x", gpu=2, cpu=4, environment=environment)
        assert result is not None
        self.assertEqual(result.result, b"result")
        self.assertEqual((calls["submit"]["gpu"], calls["submit"]["cpu"]), (2, 4))
        self.assertIsInstance(calls["prepare"].pop("progress"), BuildProgress)
        self.assertEqual(calls["prepare"], {"pyproject_toml": b"p", "uv_lock": b"l"})

    def test_negative_resources_are_invalid_arguments(self):
        fake = SimpleNamespace(submit_payload=mock.Mock())
        _, context = self.execute(fake, payload=b"x", cpu=-1)
        self.assertEqual(context.status, grpc.StatusCode.INVALID_ARGUMENT)
        fake.submit_payload.assert_not_called()

    def test_infrastructure_errors_carry_status_kind_and_job_id(self):
        cases = [
            (SSHTimeoutError("ssh"), grpc.StatusCode.DEADLINE_EXCEEDED),
            (QueueTimeoutError("queued", job_id=8), grpc.StatusCode.DEADLINE_EXCEEDED),
            (ExecutionTimeoutError("running", job_id=8), grpc.StatusCode.DEADLINE_EXCEEDED),
            (SubmissionUnknownError("unknown"), grpc.StatusCode.UNKNOWN),
            (SSHError("unreachable"), grpc.StatusCode.UNAVAILABLE),
            (SlurmJobError("failed", job_id=8), grpc.StatusCode.INTERNAL),
        ]
        for error, status in cases:
            with self.subTest(kind=error.kind):
                fake = SimpleNamespace(submit_payload=mock.Mock(side_effect=error))
                _, context = self.execute(fake, payload=b"x")
                self.assertEqual(context.status, status)
                metadata = dict(context.metadata)
                self.assertEqual(metadata[ERROR_KIND_METADATA], error.kind)
                if error.job_id is None:
                    self.assertNotIn(JOB_ID_METADATA, metadata)
                else:
                    self.assertEqual(metadata[JOB_ID_METADATA], "8")
                fake.submit_payload.assert_called_once()

    def test_pending_reason_is_sent_as_metadata(self):
        error = JobBlockedError("blocked", job_id=8, pending_reason="PartitionConfig")
        fake = SimpleNamespace(submit_payload=mock.Mock(side_effect=error))
        _, context = self.execute(fake, payload=b"x")
        self.assertEqual(context.status, grpc.StatusCode.FAILED_PRECONDITION)
        metadata = dict(context.metadata)
        self.assertEqual(metadata[ERROR_KIND_METADATA], "job_blocked")
        self.assertEqual(metadata[PENDING_REASON_METADATA], "PartitionConfig")

    def test_unprintable_pending_reason_is_not_sent(self):
        error = QueueTimeoutError("queued", job_id=8, pending_reason="bad\nreason")
        fake = SimpleNamespace(submit_payload=mock.Mock(side_effect=error))
        _, context = self.execute(fake, payload=b"x")
        self.assertNotIn(PENDING_REASON_METADATA, dict(context.metadata))

    def test_pending_settings(self):
        config = load_controller_config({})
        self.assertEqual(config.pending_blocked_timeout, 120)
        self.assertIsNone(config.pending_limit_timeout)
        self.assertFalse(config.cancel_blocked_jobs)
        config = load_controller_config(
            {
                "NEST_PENDING_BLOCKED_TIMEOUT": "30",
                "NEST_PENDING_LIMIT_TIMEOUT": "900",
                "NEST_CANCEL_BLOCKED_JOBS": "true",
            }
        )
        self.assertEqual(config.pending_blocked_timeout, 30)
        self.assertEqual(config.pending_limit_timeout, 900)
        self.assertTrue(config.cancel_blocked_jobs)
        zero = load_controller_config(
            {"NEST_PENDING_BLOCKED_TIMEOUT": "0", "NEST_PENDING_LIMIT_TIMEOUT": "0"}
        )
        self.assertEqual((zero.pending_blocked_timeout, zero.pending_limit_timeout), (0, 0))
        for name in ("NEST_PENDING_BLOCKED_TIMEOUT", "NEST_PENDING_LIMIT_TIMEOUT"):
            for bad in ("-1", "soon", "inf", "nan"):
                with self.subTest(name=name, value=bad), self.assertRaisesRegex(ValueError, name):
                    load_controller_config({name: bad})
        # Other deadlines still reject zero.
        with self.assertRaisesRegex(ValueError, "NEST_RESULT_TIMEOUT must be a positive"):
            load_controller_config({"NEST_RESULT_TIMEOUT": "0"})

    def test_timeout_settings_are_validated(self):
        def timeout(value):
            return load_controller_config({"NEST_SSH_TIMEOUT": value}).ssh_timeout

        self.assertEqual(timeout(""), 60)
        self.assertEqual(timeout("0.25"), 0.25)
        for bad in ("0", "-5", "ten", "inf"):
            with self.assertRaisesRegex(ValueError, "NEST_SSH_TIMEOUT"):
                timeout(bad)


class ResourcesTests(unittest.TestCase):
    def test_counts_are_validated(self):
        self.assertEqual(Resources(gpu=0, cpu=0), Resources(0, 0))
        with self.assertRaises(ValueError):
            Resources(cpu=-1)
        with self.assertRaises(ValueError):
            Resources(gpu=-1)
        with self.assertRaises(TypeError):
            Resources(cpu=1.5)  # ty: ignore[invalid-argument-type]
        with self.assertRaises(TypeError):
            Resources(cpu=True)


if __name__ == "__main__":
    unittest.main()
