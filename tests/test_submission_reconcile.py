"""Unit regressions for reconciling `submission_unknown` attempts from `sacct` (#314).

No database or cluster: `decide` is pure, and `SubmissionReconciler` runs against
in-memory stand-ins for the registry, backend and audit log. The registry-backed
end-to-end cases (FakeHpc + PostgreSQL) are in `test_registry_admission`.
"""

import dataclasses
import subprocess
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest import mock

from nest.backends.slurm import (
    SlurmBackend,
    SlurmConfig,
    SlurmSubmissionRecord,
    submission_tag,
)
from nest.config import load_controller_config
from nest.controller import build_reconciler
from nest.db.executions import Attempt, HPCPrincipal, InvalidTransitionError
from nest.errors import InfrastructureError, SSHTimeoutError
from nest.submission_reconcile import SubmissionReconciler, decide, evidence, request_id

EXECUTION = uuid.uuid4().hex
ENVIRONMENT = "e" * 64
STARTED = datetime(2026, 12, 10, 8, 0, 0, tzinfo=UTC)
REQUEST = "a" * 32
CANARY = "ghp_SECRETcanary0123456789abcdefABCDEF"
LATE = STARTED + timedelta(hours=1)
WORKER = "/work/releases/b1/scripts/worker.sbatch"


def attempt(*, number=1, protocol=2, started=STARTED, account="proj", attempt_id=7) -> Attempt:
    return Attempt(
        id=attempt_id,
        execution_id=EXECUTION,
        attempt_number=number,
        platform_id=uuid.uuid4(),
        endpoint=cast(Any, None),
        principal=HPCPrincipal("nestop"),
        slurm_account_id=1,
        slurm_account=account,
        slurm_account_origin="project_default",
        source_digest=None,
        environment_digest=None,
        runtime_digest=None,
        status="unknown",
        slurm_job_id=None,
        slurm_state=None,
        output_ref=None,
        usage_ref=None,
        error_kind="submission_unknown",
        error_message="sbatch over SSH timed out",
        created_at=started,
        updated_at=started,
        submitted_at=None,
        finished_at=None,
        worker_protocol=protocol,
        sbatch_fence="passed",
        sbatch_started_at=started,
    )


def worker_line(*, execution=EXECUTION, number="1", environment=True, tag=None) -> str:
    """A worker sbatch command line as SubmitLine prints it (empty words vanish)."""
    options = ["--parsable", "--account=proj", "--partition=dev"]
    if tag:
        options.append(f"--comment={tag}")
    args = [execution, ENVIRONMENT if environment else "", "/work", REQUEST, "INFO", "1"]
    args += [number, "", "", "", "", "b1"]
    return " ".join(["sbatch", *options, WORKER, *args]).replace("  ", " ").strip()


def record(job_id, line, *, at=STARTED + timedelta(seconds=70), user="nestop", account="proj"):
    comment = next((w[10:] for w in line.split() if w.startswith("--comment=")), None)
    raw = "|".join(
        [
            str(job_id),
            at.strftime("%Y-%m-%dT%H:%M:%S"),
            account,
            user,
            "FAILED",
            comment or "",
            line,
        ]
    )
    return SlurmSubmissionRecord(
        job_id=job_id,
        state="FAILED",
        raw=raw,
        submit_time=at,
        account=account,
        user=user,
        comment=comment,
        submit_line=line,
    )


def unrelated(job_id, at):
    """Another job of the same user that has nothing to do with the attempt."""
    return record(job_id, "sbatch --parsable --account=proj other.sbatch x", at=at)


class DecideTests(unittest.TestCase):
    def test_a_single_job_tagged_with_the_attempt_is_its_job(self):
        tag = submission_tag(EXECUTION, 1)
        job = record(500, worker_line(tag=tag))
        decision = decide(attempt(), "execution", [job, unrelated(501, LATE)], now=LATE)
        self.assertEqual((decision.outcome, decision.reason), ("submitted", "single_match"))
        self.assertEqual((decision.job, decision.matched_by), (job, "comment"))

    def test_an_id_only_in_the_job_arguments_matches_a_legacy_worker_submission(self):
        for environment in (True, False):
            with self.subTest(environment=environment):
                job = record(500, worker_line(environment=environment))
                decision = decide(attempt(), "execution", [job], now=LATE)
                self.assertEqual(decision.outcome, "submitted")
                self.assertEqual(decision.matched_by, "arguments")
                self.assertEqual(request_id(attempt(), job), REQUEST)

    def test_a_pre_protocol_2_worker_matches_on_the_execution_id(self):
        job = record(500, worker_line(number=""))
        decision = decide(attempt(protocol=1), "execution", [job], now=LATE)
        self.assertEqual((decision.outcome, decision.matched_by), ("submitted", "arguments"))

    def test_another_attempt_number_is_never_matched(self):
        job = record(500, worker_line(number="2"))
        decision = decide(attempt(number=1), "execution", [job], now=LATE)
        self.assertEqual((decision.outcome, decision.reason), ("unknown", "unconfirmed_mention"))
        self.assertEqual(decision.candidates, (500,))

    def test_several_matches_are_left_unknown(self):
        tag = submission_tag(EXECUTION, 1)
        jobs = [record(500, worker_line(tag=tag)), record(502, worker_line())]
        decision = decide(attempt(), "execution", jobs, now=LATE)
        self.assertEqual((decision.outcome, decision.reason), ("unknown", "multiple_matches"))
        self.assertEqual(decision.candidates, (500, 502))

    def test_no_match_is_never_not_submitted(self):
        # However late, and however much later accounting shows: absence is no proof
        # (the target may be delayed or missing from accounting, or accepted late).
        later = [unrelated(600 + i, STARTED + timedelta(hours=i)) for i in range(1, 6)]
        for now in (STARTED + timedelta(minutes=20), LATE, STARTED + timedelta(days=3)):
            for records in ([], later):
                with self.subTest(now=now, records=len(records)):
                    decision = decide(attempt(), "execution", records, now=now)
                    self.assertEqual((decision.outcome, decision.reason), ("unknown", "no_match"))

    def test_a_batch_attempt_is_matched_by_its_tag(self):
        tag = submission_tag(EXECUTION, 1)
        batch = record(500, f"sbatch --parsable --account=proj --comment={tag} job.sbatch a")
        decision = decide(attempt(), "batch", [batch, unrelated(600, LATE)], now=LATE)
        self.assertEqual((decision.outcome, decision.matched_by), ("submitted", "comment"))

    def test_a_batch_job_cannot_pose_as_a_worker_or_carry_the_tag_in_its_arguments(self):
        tag = submission_tag(EXECUTION, 1)
        in_arguments = record(500, f"sbatch --parsable --account=proj job.sbatch --comment={tag}")
        # Only the comment field, as a script's #SBATCH directive sets it.
        plain = record(501, "sbatch --parsable --account=proj job.sbatch")
        in_comment = dataclasses.replace(plain, comment=tag, raw=plain.raw + "|" + tag)
        for job in (in_arguments, in_comment):
            with self.subTest(job=job.job_id):
                decision = decide(attempt(), "batch", [job], now=LATE)
                self.assertEqual(decision.outcome, "unknown")
        # A worker line is matched by arguments only for a worker execution.
        decision = decide(attempt(), "batch", [record(502, worker_line())], now=LATE)
        self.assertEqual((decision.outcome, decision.reason), ("unknown", "unconfirmed_mention"))

    def test_another_user_or_account_is_not_a_match(self):
        for job in (
            record(500, worker_line(), user="someone"),
            record(500, worker_line(), account="spare"),
        ):
            with self.subTest(user=job.user, account=job.account):
                decision = decide(attempt(), "execution", [job], now=LATE)
                self.assertEqual(
                    (decision.outcome, decision.reason), ("unknown", "unconfirmed_mention")
                )

    def test_a_job_submitted_before_the_window_is_not_a_match(self):
        job = record(500, worker_line(), at=STARTED - timedelta(hours=1))
        decision = decide(attempt(), "execution", [job], now=LATE)
        self.assertEqual((decision.outcome, decision.reason), ("unknown", "unconfirmed_mention"))

    def test_a_job_recorded_for_another_attempt_is_no_candidate(self):
        owned = record(500, worker_line(number=""))
        decision = decide(attempt(protocol=1), "execution", [owned], now=LATE, owned=[500])
        self.assertEqual((decision.outcome, decision.reason), ("unknown", "no_match"))
        mine = record(501, worker_line(number=""))
        decision = decide(attempt(protocol=1), "execution", [owned, mine], now=LATE, owned=[500])
        self.assertEqual((decision.outcome, decision.job), ("submitted", mine))

    def test_an_attempt_without_sbatch_started_at_is_left_alone(self):
        decision = decide(attempt(started=None), "execution", [], now=LATE)
        self.assertEqual((decision.outcome, decision.reason), ("unknown", "no_sbatch_started_at"))

    def test_audit_evidence_never_holds_the_command_line_or_comment(self):
        tag = submission_tag(EXECUTION, 1)
        line = f"sbatch --parsable --account=proj --comment={tag} job.sbatch --token={CANARY}"
        job = dataclasses.replace(
            record(500, line), comment=f"{tag} {CANARY}", state="CANCELLED by 1000"
        )
        decision = decide(attempt(), "batch", [job], now=LATE)
        self.assertEqual(decision.outcome, "submitted")
        details = evidence(attempt(), decision)
        self.assertNotIn(CANARY, repr(details))
        self.assertFalse({"submit_line", "job_comment", "comment"} & details.keys())
        self.assertEqual(details["job_state"], "CANCELLED")
        self.assertIsNone(details["job_request_id"])
        # A request ID position holding anything but the Controller's form is dropped.
        forged = record(501, worker_line().replace(REQUEST, CANARY))
        self.assertIsNone(request_id(attempt(), forged))


class FakeRegistry:
    def __init__(self, *attempts: Attempt, kind="execution", owners=None):
        self.attempts = {a.id: a for a in attempts}
        self.kind = kind
        self.owners = owners or {}
        self.reconciled: list[tuple[int, dict]] = []
        self.refuse = False

    def live_attempts(self, platform_id=None):
        return [a for a in self.attempts.values() if a.status == "unknown"]

    def kind_of(self, execution_id):
        return self.kind

    def job_owner(self, platform_id, job_id):
        return self.owners.get(job_id)

    def project_of(self, execution_id):
        return uuid.UUID(int=1)

    def reconcile(self, attempt_id, *, evidence, slurm_job_id=None, not_submitted=False):
        if self.refuse:
            raise InvalidTransitionError("Only an unknown attempt is reconciled")
        self.reconciled.append(
            (attempt_id, {"evidence": evidence, "job": slurm_job_id, "not": not_submitted})
        )
        current = self.attempts[attempt_id]
        settled = dataclasses.replace(current, status="submitted", slurm_job_id=slurm_job_id)
        self.attempts[attempt_id] = settled
        return settled


class FakeAudit:
    def __init__(self):
        self.events: list[dict] = []

    def record(self, event, outcome, **fields):
        self.events.append({"event": event, "outcome": outcome, **fields})


class ReconcilerTests(unittest.TestCase):
    def reconciler(self, registry, records=None, error=None, retry_after=600.0):
        backend = mock.Mock()
        if error is not None:
            backend.submission_records.side_effect = error
        else:
            backend.submission_records.return_value = records or []
        audit = FakeAudit()
        reconciler = SubmissionReconciler(
            cast(Any, registry),
            backend,
            cast(Any, audit),
            uuid.uuid4(),
            clock=lambda: LATE,
            retry_after=retry_after,
        )
        return reconciler, backend, audit

    def test_a_single_match_is_recorded_and_audited_once(self):
        registry = FakeRegistry(attempt())
        job = record(500, worker_line(tag=submission_tag(EXECUTION, 1)))
        reconciler, backend, audit = self.reconciler(registry, [job])
        [settled] = reconciler.run()
        self.assertEqual((settled.status, settled.slurm_job_id), ("submitted", 500))
        user, start, end = backend.submission_records.call_args.args
        self.assertEqual(user, "nestop")
        self.assertLess(start, STARTED)
        self.assertEqual(end, LATE)
        [event] = audit.events
        self.assertEqual(event["event"], "execution.reconciled")
        self.assertEqual((event["interface"], event["reason"]), ("controller", "sacct_match"))
        details = event["details"]
        self.assertEqual(details["via"], "automatic")
        self.assertEqual((details["slurm_job_id"], details["matched_by"]), (500, "comment"))
        self.assertEqual(details["window_end"], "2026-12-10T09:00:00Z")
        self.assertEqual(details["job_request_id"], REQUEST)
        self.assertIn("sacct job 500", registry.reconciled[0][1]["evidence"])
        self.assertFalse(registry.reconciled[0][1]["not"])
        # Repeated runs change nothing more: the attempt is no longer unknown.
        self.assertEqual(reconciler.run(), [])
        self.assertEqual((len(registry.reconciled), len(audit.events)), (1, 1))

    def test_no_match_is_left_unknown_and_never_reconciled_not_submitted(self):
        registry = FakeRegistry(attempt())
        later = [unrelated(600, STARTED + timedelta(minutes=50))]
        reconciler, _, audit = self.reconciler(registry, later)
        with self.assertLogs("nest.submission_reconcile", "WARNING") as logs:
            self.assertEqual(reconciler.run(), [])
        self.assertIn("reason=no_match", logs.output[0])
        self.assertEqual((registry.reconciled, audit.events), ([], []))

    def test_a_job_that_reaches_accounting_late_is_found_on_a_later_run(self):
        registry = FakeRegistry(attempt())
        reconciler, backend, _ = self.reconciler(registry, [], retry_after=0)
        self.assertEqual(reconciler.run(), [])
        backend.submission_records.return_value = [record(500, worker_line())]
        [settled] = reconciler.run()
        self.assertEqual(settled.slurm_job_id, 500)

    def test_sacct_unavailable_or_malformed_leaves_the_attempt_and_backs_off(self):
        for error in (SSHTimeoutError("sacct timed out"), InfrastructureError("unreadable")):
            with self.subTest(error=type(error).__name__):
                registry = FakeRegistry(attempt())
                reconciler, backend, audit = self.reconciler(registry, error=error)
                with self.assertLogs("nest.submission_reconcile", "WARNING") as logs:
                    self.assertEqual(reconciler.run(), [])
                self.assertIn("reason=sacct_unavailable", logs.output[0])
                self.assertEqual((registry.reconciled, audit.events), ([], []))
                # Not queried again before retry_after.
                reconciler.run()
                self.assertEqual(backend.submission_records.call_count, 1)

    def test_multiple_matches_change_nothing(self):
        registry = FakeRegistry(attempt())
        jobs = [record(500, worker_line()), record(501, worker_line())]
        reconciler, _, audit = self.reconciler(registry, jobs)
        self.assertEqual(reconciler.run(), [])
        self.assertEqual((registry.reconciled, audit.events), ([], []))

    def test_a_concurrent_reconciliation_wins_without_a_second_audit(self):
        registry = FakeRegistry(attempt())
        registry.refuse = True
        reconciler, _, audit = self.reconciler(registry, [record(500, worker_line())])
        self.assertEqual(reconciler.run(), [])
        self.assertEqual(audit.events, [])

    def test_a_job_owned_by_another_attempt_is_ignored(self):
        registry = FakeRegistry(attempt(protocol=1), owners={500: {"attempt_id": 3}})
        reconciler, _, audit = self.reconciler(registry, [record(500, worker_line(number=""))])
        self.assertEqual(reconciler.run(), [])
        self.assertEqual(audit.events, [])

    def test_only_submission_unknown_attempts_are_queried(self):
        other = dataclasses.replace(attempt(), error_kind="controller_interrupted")
        registry = FakeRegistry(other)
        reconciler, backend, _ = self.reconciler(registry)
        self.assertEqual(reconciler.run(), [])
        backend.submission_records.assert_not_called()

    def test_a_run_queries_at_most_batch_attempts(self):
        registry = FakeRegistry(*(attempt(attempt_id=i) for i in range(1, 9)))
        reconciler, backend, _ = self.reconciler(registry, [])
        reconciler.run()
        self.assertEqual(backend.submission_records.call_count, reconciler.batch)


class BackendTests(unittest.TestCase):
    def backend(self):
        return SlurmBackend(
            SlurmConfig(
                ssh_host="hpc", account="acct", work_root="/nest/jobs", worker_workdir="/nest"
            )
        )

    def test_submission_search_is_one_bounded_read_only_sacct(self):
        slurm = self.backend()
        line = worker_line()
        output = (
            f"500|2026-12-10T08:01:10|proj|nestop|FAILED|a|b|{line}\n"
            "502|Unknown|proj|nestop|PENDING||sbatch job.sbatch\n"
        ).encode()
        with mock.patch.object(slurm, "_ssh_bounded", return_value=output) as run:
            records = slurm.submission_records("nestop", STARTED, LATE)
        command, limit = run.call_args.args
        self.assertEqual(
            command,
            "TZ=UTC sacct -X -n -P --user=nestop --starttime=2026-12-10T08:00:00 "
            "--endtime=2026-12-10T09:00:00 "
            "--format=JobIDRaw,Submit,Account,User,State,Comment,SubmitLine",
        )
        self.assertEqual(limit, SlurmBackend.SUBMISSION_SEARCH_BYTES)
        self.assertEqual([r.job_id for r in records], [500, 502])
        # A `|` in Comment only shifts free text; the fixed fields never move.
        self.assertEqual((records[0].account, records[0].comment), ("proj", "a"))
        self.assertEqual(records[0].submit_line, f"b|{line}")
        self.assertIsNone(records[1].submit_time)

    def test_a_malformed_sacct_line_fails_the_whole_search(self):
        slurm = self.backend()
        for bad in ("501.batch|2026-12-10T08:01:10|proj|nestop|FAILED||x", "garbage", "502|x"):
            output = f"500|2026-12-10T08:01:10|proj|nestop|FAILED||sbatch a\n{bad}\n".encode()
            with (
                self.subTest(line=bad),
                mock.patch.object(slurm, "_ssh_bounded", return_value=output),
                self.assertRaises(InfrastructureError),
            ):
                slurm.submission_records("nestop", STARTED, LATE)

    def test_submission_search_refuses_bad_input_before_ssh(self):
        slurm = self.backend()
        with mock.patch.object(slurm, "_ssh_bounded") as run:
            for user, start, end in (
                ("x; rm -rf /", STARTED, LATE),
                ("nestop", LATE, STARTED),
                ("nestop", STARTED.replace(tzinfo=None), LATE),
            ):
                with self.subTest(user=user), self.assertRaises(ValueError):
                    slurm.submission_records(user, start, end)
        run.assert_not_called()

    def test_submit_puts_the_tag_on_the_command_line(self):
        slurm = self.backend()
        tag = submission_tag(EXECUTION, 3)
        done = subprocess.CompletedProcess(["ssh"], 0, stdout=b"42\n", stderr=b"")
        with mock.patch.object(slurm.transport, "_process", return_value=done) as run:
            slurm.submit("/work", "job.sbatch", gpu=0, comment=tag)
        self.assertIn(f"--comment={tag} ", run.call_args.args[0])
        with self.assertRaises(ValueError):
            slurm.submit("/work", "job.sbatch", gpu=0, comment="nest-attempt:x;id:1")

    def test_submission_tag_is_validated(self):
        self.assertEqual(submission_tag(EXECUTION, 2), f"nest-attempt:{EXECUTION}:2")
        for bad in (("X" * 32, 1), (EXECUTION, 0), (EXECUTION + " ", 1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                submission_tag(*bad)


class ConfigurationTests(unittest.TestCase):
    def test_setting(self):
        self.assertTrue(load_controller_config({}).submission_reconcile)
        off = load_controller_config({"NEST_SUBMISSION_RECONCILE": "false"})
        self.assertFalse(off.submission_reconcile)
        self.assertFalse(off.summary()["submission_reconcile"])
        with self.assertRaisesRegex(ValueError, "NEST_SUBMISSION_RECONCILE"):
            load_controller_config({"NEST_SUBMISSION_RECONCILE": "sometimes"})

    def test_build_reconciler_follows_the_setting(self):
        admission = mock.Mock(platform_id=uuid.uuid4())
        reconciler = build_reconciler(load_controller_config({}), admission)
        assert reconciler is not None
        self.assertIs(reconciler.backend, admission.backend)
        off = load_controller_config({"NEST_SUBMISSION_RECONCILE": "0"})
        self.assertIsNone(build_reconciler(off, admission))


if __name__ == "__main__":
    unittest.main()
