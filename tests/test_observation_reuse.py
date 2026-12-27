"""A job ID Slurm gave to a newer job, as the batched observation reads it (#462).

Slurm has given a job ID to this attempt's job, and the accounting base holds the
earlier job's record only: dated before the submission, it must not end the attempt,
and its reservation must stay ([`backends.slurm.SlurmBackend.final_states`]; the
Commander's ruling on review 6521601394 allows no margin for a clock difference).
The job's own record, dated in the second of the submission or later, ends it. A
record of an older job with the same ID that falls into the time since the
submission cannot be told apart by its date; no test asserts that case.

The tests serve an admission with limits, as [`admission.RegistryAdmission`] writes a
reservation only for one, against a real PostgreSQL and the `FakeHpc` login node.
"""

import unittest
from datetime import UTC, datetime, timedelta

from test_observation import _Observing

from nest.admission import FINAL_ATTEMPT_STATUSES, AdmissionLimits, RegistryAdmission
from nest.proto import execution_pb2

LIMITS = AdmissionLimits(
    active_per_user=2,
    active_per_project=3,
    active_per_platform=4,
    cpu_per_request=16,
    gpu_per_request=2,
    cpu_per_project=12,
    gpu_per_project=3,
    walltime_seconds=3600,
    submissions_per_minute=50,
    environment_builds=1,
)


class ReusedJobIDTests(_Observing):
    """An earlier job's record is the only one the accounting base holds."""

    def setUp(self) -> None:
        super().setUp()
        # An admission with limits writes the attempt's reservation.
        self.admission = RegistryAdmission(
            self.db,
            self.backend,
            self.profile,
            self.platform_id,
            audit=self.audit,
            limits=LIMITS,
        )
        self.stub = self.serve(self.admission)

    def reservations(self) -> list[dict]:
        """The attempt's reservation and the status that makes it count as held.

        A reservation row is never deleted: what admission counts is a row joined
        with an attempt that is not final, so the status is part of what is kept.
        """
        return self.sql(
            "SELECT r.*, a.status FROM execution_reservations r "
            "JOIN execution_attempts a ON a.id = r.attempt_id ORDER BY r.attempt_id"
        )

    def held(self) -> list[dict]:
        """The reservations that count as held: those of attempts not final."""
        return [row for row in self.reservations() if row["status"] not in FINAL_ATTEMPT_STATUSES]

    def begun(self) -> datetime:
        """When the only attempt's own submission began, by the database's clock."""
        [attempt] = self.sql("SELECT sbatch_started_at FROM execution_attempts")
        # `sacct` prints `Submit` in UTC (the query sets `TZ=UTC`).
        return attempt["sbatch_started_at"].astimezone(UTC)

    def ended_job(self, seconds_before: float) -> int:
        """A batch job that ended, whose only accounting record Slurm dates
        `seconds_before` this attempt's own submission began."""
        job_id = self.stub.SubmitJob(
            execution_pb2.SubmitJobRequest(workdir=self.batch_dir(), script="hello.sbatch"),
            timeout=60,
            metadata=self.metadata(),
        ).job_id
        self.hpc.set_job_state(job_id, "COMPLETED")
        self.hpc.set_accounting(
            job_id,
            Submit=(self.begun() - timedelta(seconds=seconds_before)).strftime("%Y-%m-%dT%H:%M:%S"),
        )
        return job_id

    def assert_the_pass_leaves_the_attempt(self, seconds_before: float) -> int:
        """One pass reads the job's only record, dated `seconds_before` the
        submission, and applies nothing: the attempt and its reservation are as
        they were. The job's ID."""
        job_id = self.ended_job(seconds_before)
        before = self.states()
        reserved = self.reservations()
        self.assertEqual(len(reserved), 1)  # The attempt holds one reservation.
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.commands("sacct"), [[job_id]])
        with self.subTest(check="the attempt"):
            self.assertEqual(self.states(), before)
        with self.subTest(check="the reservation"):
            self.assertEqual(self.reservations(), reserved)
        self.assertIn(
            "signal observe outcome=ok observed=none changed=none", self.signals(logs.output)
        )
        return job_id

    def test_an_old_record_30_seconds_before_the_submission_leaves_the_attempt_alone(self) -> None:
        # Slurm gave the job ID to this attempt's job; the accounting base holds the
        # earlier job's record only.
        self.assert_the_pass_leaves_the_attempt(30)

    def test_an_old_record_one_second_before_the_submission_leaves_the_attempt_alone(self) -> None:
        # By however little the record is dated before the submission, it is not
        # the job's: no margin is allowed for a clock difference.
        self.assert_the_pass_leaves_the_attempt(1)

    def test_the_jobs_own_record_in_the_second_of_the_submission_counts(self) -> None:
        # `Submit` has no fraction of a second: a record of the second in which the
        # submission began is the job's own, wherever in that second it began.
        job_id = self.ended_job(0)
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.commands("sacct"), [[job_id]])
        self.assertEqual(self.states(), [("succeeded", "COMPLETED")])
        self.assertEqual(self.held(), [])  # The attempt is final: no longer held.
        self.assertIn(
            "signal observe outcome=ok observed=few changed=some", self.signals(logs.output)
        )

    def test_a_job_whose_own_record_is_dated_early_by_a_slow_clock_is_left_to_the_sweep(
        self,
    ) -> None:
        # The cluster's clock runs behind the database's, so Slurm dates the job's
        # own record before the submission. The pass cannot tell it from an older
        # job's record and leaves the attempt alone.
        self.assert_the_pass_leaves_the_attempt(30)
        before = self.states()
        # The sweep waits for its threshold, then asks for the job itself and ends it.
        self.assertEqual(self.admission.settle(timedelta(hours=1)), 0)
        self.assertEqual(self.states(), before)
        self.assertEqual(self.admission.settle(timedelta(0)), 1)
        self.assertEqual(self.states(), [("succeeded", "COMPLETED")])
        self.assertEqual(self.held(), [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
