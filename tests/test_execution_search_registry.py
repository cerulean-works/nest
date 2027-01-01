"""Searching a Project's runs in the registry (#491).

Every test runs against a real PostgreSQL (see `test_executions._Base`). A search
narrows what [`db.ExecutionRegistry.list_latest`] lists and never widens it: a run
of another Project answers exactly like a run that does not exist.
"""

import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from test_executions import OPS, _Base

from nest.db import (
    EXECUTION_AUTHORITIES,
    AuthorityPin,
    HPCAccessStore,
    HPCPrincipal,
    ResolvedOption,
    ServicePrincipalStore,
)
from nest.db.executions import CallIdentity
from nest.execution_search import QueryTerms, Search, like_pattern, parse_query

LIMIT = 100
CREATED = datetime(2026, 1, 1, tzinfo=UTC)
ID_ONLY = {"names": False}
DIGEST_A = "sha256:" + "ab" * 32
DIGEST_B = "sha256:" + "cd" * 32


class SearchTests(_Base):
    def setUp(self):
        super().setUp()
        self.made = 0
        self.open_project(self.other_project, policy=False)

    def open_project(self, project, *, policy=True):
        """
        Lets `project` record attempts on alpha: a Platform grant and an account.
        Its authority policy is set too, unless the base fixture already set it.
        """
        self.platforms.grant_project(self.alpha.id, project, **OPS)
        self.accounts.link_project(project, self.alpha.id, "shared", modes=["A"], **OPS)
        if policy:
            HPCAccessStore(self.db).set_project_policy(
                project, self.alpha.id, EXECUTION_AUTHORITIES, **OPS
            )

    # Fixtures ------------------------------------------------------------------

    def attempt(self, execution_id, job, *, endpoint=None, state="failed", user=None, **named):
        """One finished attempt of `execution_id`, which Slurm gave the job ID `job`."""
        owned = (
            {}
            if user is None
            else {
                # Only the fixture's owner has a verified binding.
                "principal": HPCPrincipal("alice", 1001),
                "authority": AuthorityPin("controller_owned", 1, 1),
            }
        )
        attempt = self.begin(execution_id, endpoint=endpoint, account="shared", **owned, **named)
        self.registry.record_submission(attempt.id, job)
        self.registry.finish_attempt(attempt.id, state)
        return attempt

    def make_run(self, jobs=(4242,), **named) -> str:
        """
        A run with one attempt per job ID in `jobs`: the last is the latest and
        ends `succeeded` (or `failed`). `function`, `job_name` and `partition`
        are the latest attempt's alone; `user` is a User other than the fixture's
        owner; `created_at` is when the run was created. Returns its Execution ID.
        """
        project = named.get("project")
        user = named.get("user")
        execution, _ = self.registry.register(
            project or self.project, user or self.owner, "execution", {"gpu": 1}
        )
        latest = {"endpoint": named.get("endpoint")}
        if function := named.get("function"):
            latest["call"] = CallIdentity("3.14", *function)
        options = {"gpu": ResolvedOption.requested(1)}
        for option in ("job_name", "partition"):
            if named.get(option):
                options[option] = ResolvedOption.requested(named[option])
        latest["options"] = options
        for job in jobs[:-1]:
            self.attempt(execution.execution_id, job, user=user)
        self.attempt(
            execution.execution_id,
            jobs[-1],
            state=named.get("state", "succeeded"),
            user=user,
            **latest,
        )
        self.made += 1
        self.set_created(
            execution.execution_id, named.get("created_at", CREATED + timedelta(minutes=self.made))
        )
        return execution.execution_id

    def set_created(self, execution_id, created_at):
        self.conn.execute("ALTER TABLE executions DISABLE TRIGGER executions_identity_immutable")
        self.conn.execute(
            "UPDATE executions SET created_at = %s WHERE execution_id = %s",
            (created_at, execution_id),
        )
        self.conn.execute("ALTER TABLE executions ENABLE TRIGGER executions_identity_immutable")

    def rows(self, search=None, limit=LIMIT, **fields):
        """The Project's runs on alpha matching `search` and the other filters."""
        return self.registry.list_latest(
            self.project, platform_id=self.alpha.id, limit=limit, search=search, **fields
        )

    def ids(self, search=None, **fields) -> list[str]:
        return [row.execution.execution_id for row in self.rows(search, **fields)]

    def found(self, projects, search) -> list[str]:
        return [
            row.execution.execution_id
            for row in self.registry.find_runs(
                projects, platform_id=self.alpha.id, search=search, limit=LIMIT
            )
        ]

    # Filters -------------------------------------------------------------------

    def test_a_job_id_matches_any_attempt_of_the_run(self):
        retried = self.make_run((4101, 4102))
        self.make_run((4103,))
        for job, number in ((4102, 2), (4101, 1)):
            with self.subTest(job=job):
                [row] = self.rows(Search(slurm_job_id=job))
                self.assertEqual(
                    (row.execution.execution_id, row.attempt.attempt_number, row.matched_attempt),
                    (retried, 2, number),
                )
        # Every job ID the search names is reported by its largest matching attempt.
        [row] = self.rows(Search(query=parse_query("4101", **ID_ONLY), slurm_job_id=4102))
        self.assertEqual(
            (row.execution.execution_id, row.matched_attempt, row.rank), (retried, 2, 0)
        )
        # No job ID is searched: none is reported.
        named = self.make_run(function=("lab", "train_step"))
        [row] = self.rows(Search(name=like_pattern("train")))
        self.assertEqual((row.execution.execution_id, row.matched_attempt, row.rank), (named, 0, 0))

    def test_a_reused_job_id_lists_each_of_its_runs_newest_first(self):
        first = self.make_run((4104,))
        self.make_run((4105,))
        second = self.make_run((4104,))
        self.assertEqual(self.ids(Search(slurm_job_id=4104)), [second, first])
        [row] = self.rows(Search(slurm_job_id=4104), limit=1)
        self.assertEqual(row.execution.execution_id, second)

    def test_a_job_id_is_matched_on_the_listed_platform_only(self):
        self.make_run((4201,))
        self.make_run((4202,), endpoint=self.B1)
        self.assertEqual(self.ids(Search(slurm_job_id=4202)), [])
        self.assertEqual(self.ids(Search(query=parse_query("4202"))), [])
        # An earlier attempt of a listed run on another Platform is not searched.
        listed, _ = self.register()
        self.attempt(listed.execution_id, 4203, endpoint=self.B1)
        self.attempt(listed.execution_id, 4204, state="succeeded")
        self.assertEqual(self.ids(Search(slurm_job_id=4203)), [])
        [row] = self.rows(Search(slurm_job_id=4204))
        self.assertEqual(
            (row.execution.execution_id, row.matched_attempt), (listed.execution_id, 2)
        )
        # A run whose latest attempt is on another Platform is not listed here.
        moved, _ = self.register()
        self.attempt(moved.execution_id, 4205)
        self.attempt(moved.execution_id, 4206, endpoint=self.B1, state="succeeded")
        self.assertEqual(self.ids(Search(slurm_job_id=4205)), [])
        # Listed on beta, it reports the attempt there (its second), not the one on alpha.
        [row] = self.registry.list_latest(
            self.project, platform_id=self.beta.id, limit=LIMIT, search=Search(slurm_job_id=4206)
        )
        self.assertEqual(
            (row.execution.execution_id, row.attempt.attempt_number, row.matched_attempt),
            (moved.execution_id, 2, 2),
        )
        # The same job ID on both Platforms: the attempt reported is the one here.
        both, _ = self.register()
        self.attempt(both.execution_id, 4207)
        self.attempt(both.execution_id, 4207, endpoint=self.B1)
        self.attempt(both.execution_id, 4208, state="succeeded")
        [row] = self.rows(Search(slurm_job_id=4207))
        self.assertEqual(
            (row.execution.execution_id, row.attempt.attempt_number, row.matched_attempt),
            (both.execution_id, 3, 1),
        )

    def test_an_execution_id_is_found_by_its_prefix_or_in_full(self):
        wanted = self.make_run()
        self.make_run()
        for text in (wanted[:8], wanted[:8].upper(), wanted[:12], wanted):
            with self.subTest(text=text):
                [row] = self.rows(Search(query=parse_query(text, **ID_ONLY)))
                self.assertEqual((row.execution.execution_id, row.rank), (wanted, 0))
        [row] = self.rows(Search(query=parse_query(wanted)))
        self.assertEqual(row.execution.execution_id, wanted)

    def test_digits_that_could_also_start_an_id_match_as_either(self):
        by_job = self.make_run((12345678,))
        by_id = self.make_run((4106,))
        query = parse_query("12345678", **ID_ONLY)
        assert query is not None
        self.assertEqual((query.slurm_job_id, query.id_prefix), (12345678, "12345678"))
        self.assertEqual(self.ids(Search(query=query)), [by_job])
        self.assertEqual(self.found([self.project], Search(query=query)), [by_job])
        # The same digits as an Execution ID prefix alone, with no job of that number.
        prefix = self.registry.find_runs(
            [self.project],
            platform_id=self.alpha.id,
            search=Search(query=QueryTerms(999999999, by_id[:8], None)),
            limit=LIMIT,
        )
        self.assertEqual([row.execution.execution_id for row in prefix], [by_id])

    def test_a_name_matches_the_latest_attempts_function_or_job_name(self):
        by_function = self.make_run(function=("train_lib.models", "WideNet_1"))
        by_job = self.make_run(job_name="EVAL-run")
        self.assertEqual(self.ids(Search(name=like_pattern("widenet_1"))), [by_function])
        self.assertEqual(self.ids(Search(name=like_pattern("TRAIN_LIB"))), [by_function])
        self.assertEqual(self.ids(Search(name=like_pattern("eval-RUN"))), [by_job])
        # Names are read from the latest attempt only; a job ID from any attempt.
        execution, _ = self.register()
        self.attempt(execution.execution_id, 4301, call=CallIdentity("3.14", "old", "Keeper"))
        self.attempt(execution.execution_id, 4302, state="succeeded")
        self.assertEqual(self.ids(Search(name=like_pattern("keeper"))), [])
        self.assertEqual(self.ids(Search(query=parse_query("keeper"))), [])
        self.assertEqual(self.ids(Search(query=parse_query("4301"))), [execution.execution_id])

    def test_wildcards_and_a_backslash_in_a_name_are_literal(self):
        literal = self.make_run(function=("esc", "a_b1%2"))
        self.make_run(function=("esc", "aXb1Y2"))
        self.assertEqual(self.ids(Search(name=like_pattern("a_b1%2"))), [literal])
        self.assertEqual(self.ids(Search(name=like_pattern("b1%"))), [literal])
        self.assertEqual(self.ids(Search(query=parse_query("a_b1%2"))), [literal])
        slashed = self.make_run(function=("esc", "a\\b"))
        self.make_run(function=("esc", "ab"))
        self.assertEqual(self.ids(Search(name=like_pattern("a\\b"))), [slashed])
        self.assertEqual(self.ids(Search(query=parse_query("a\\b"))), [slashed])

    def test_a_partition_is_one_name_of_the_latest_attempts_list(self):
        single = self.make_run(partition="gpu")
        listed = self.make_run(partition="nvidia,gpu")
        cpu = self.make_run(partition="cpu")
        self.make_run(partition="gpux")
        self.make_run()
        self.assertEqual(self.ids(Search(partition="gpu")), [listed, single])
        self.assertEqual(self.ids(Search(partition="nvidia")), [listed])
        self.assertEqual(self.ids(Search(partition="pux")), [])
        self.assertEqual(self.ids(Search(partition="cpu")), [cpu])

    def test_a_submitter_narrows_the_listing(self):
        self.projects.add_member(self.project, self.other_user, "viewer")
        mine = self.make_run()
        theirs = self.make_run(user=self.other_user)
        more = self.make_run()
        self.assertEqual(self.ids(Search(owner_user_id=self.other_user)), [theirs])
        self.assertEqual(self.ids(Search(owner_user_id=self.owner)), [more, mine])
        # The caller's own restriction and the search are combined, never either alone.
        both = {"owner_user_id": self.owner, "search": Search(owner_user_id=self.other_user)}
        self.assertEqual(self.ids(**both), [])
        self.assertEqual(
            self.ids(owner_user_id=self.other_user, search=Search(owner_user_id=self.other_user)),
            [theirs],
        )

    def test_a_former_member_finds_no_run_as_a_submitter(self):
        self.projects.add_member(self.project, self.other_user, "viewer")
        theirs = self.make_run(user=self.other_user)
        self.projects.remove_member(self.project, self.other_user)
        self.assertIn(theirs, self.ids())
        self.assertEqual(self.ids(Search(owner_user_id=self.other_user)), [])
        self.assertEqual(self.ids(Search(owner_user_id=uuid.uuid4())), [])

    def test_a_search_is_combined_with_the_states_time_bounds_and_owner_by_and(self):
        at = CREATED + timedelta(minutes=30)

        def other(**difference):
            """A run differing from the one searched for in `difference` only."""
            return self.make_run(
                **{
                    "jobs": (8001,),
                    "function": ("m", "f_8001"),
                    "partition": "nvidia,long",
                    "created_at": at,
                    **difference,
                }
            )

        wanted = other()
        # Each differs from `wanted` in one condition of the request below only.
        others = {
            "job ID": other(jobs=(8002,)),
            "name": other(function=("m", "g_8001")),
            "partition": other(partition="nvidia"),
            "submitter": other(user=self.other_user),
            "state": other(state="failed"),
            "created after": other(created_at=CREATED + timedelta(minutes=10)),
            "created before": other(created_at=CREATED + timedelta(minutes=50)),
        }
        search = Search.build(
            slurm_job_id=8001, name="F_8001", partition="long", owner_user_id=self.owner
        )

        def minutes(n):
            return CREATED + timedelta(minutes=n)

        kept = {"created_after": minutes(29), "created_before": minutes(31)}
        request = {"search": search, "statuses": ["succeeded"], **kept}
        self.assertEqual(self.ids(**request), [wanted])
        # Dropping the one condition a run fails lets that run in, and no other.
        for failed, without in (
            (others["state"], {"search": search, **kept}),
            (
                others["created after"],
                {"search": search, "statuses": ["succeeded"], "created_before": minutes(31)},
            ),
            (
                others["created before"],
                {"search": search, "statuses": ["succeeded"], "created_after": minutes(29)},
            ),
        ):
            with self.subTest(without=sorted(without)):
                self.assertEqual(set(self.ids(**without)), {wanted, failed})
        # A filter of the search alone keeps its run out of a listing with no other
        # condition; all of them keep out every run but the one searched for.
        for what in ("job ID", "name", "partition", "submitter"):
            with self.subTest(what=what):
                self.assertIn(others[what], self.ids(**kept))
                self.assertNotIn(others[what], self.ids(search))
        self.assertEqual(self.ids(search, statuses=["succeeded"], **kept), [wanted])

    def test_time_bounds_keep_their_offsets_across_a_daylight_saving_change(self):
        paris = ZoneInfo("Europe/Paris")
        # In 2026 Paris moves to +02:00 at 01:00 UTC on 29 March, and back to
        # +01:00 at 01:00 UTC on 25 October.
        spring = [
            self.make_run((8301,), created_at=datetime(2026, 3, 29, 0, 30, tzinfo=UTC)),
            self.make_run((8302,), created_at=datetime(2026, 3, 29, 1, 30, tzinfo=UTC)),
        ]
        bounds = {
            "created_after": datetime(2026, 3, 29, 0, 0, tzinfo=paris),
            "created_before": datetime(2026, 3, 29, 3, 0, tzinfo=paris),
        }
        self.assertEqual(self.ids(**bounds), spring[:1])
        self.assertEqual(self.ids(Search(slurm_job_id=8302), **bounds), [])
        self.assertEqual(
            self.ids(
                created_after=datetime(2026, 3, 29, 2, 0, tzinfo=paris),
                created_before=datetime(2026, 3, 29, 4, 0, tzinfo=paris),
            ),
            spring[1:],
        )
        autumn = [
            self.make_run(created_at=datetime(2026, 10, 25, 0, 30, tzinfo=UTC)),
            self.make_run(created_at=datetime(2026, 10, 25, 1, 30, tzinfo=UTC)),
            self.make_run(created_at=datetime(2026, 10, 25, 2, 30, tzinfo=UTC)),
        ]
        # 02:00 and 03:00 in Paris on the day of the change: +02:00 before it,
        # +01:00 after, so 00:00 and 02:00 UTC.
        bounds = {
            "created_after": datetime(2026, 10, 25, 2, 0, tzinfo=paris, fold=0),
            "created_before": datetime(2026, 10, 25, 3, 0, tzinfo=paris),
        }
        self.assertEqual(self.ids(**bounds), autumn[1::-1])
        self.assertEqual(
            self.ids(
                created_after=datetime(2026, 10, 25, 3, 0, tzinfo=paris),
                created_before=datetime(2026, 10, 25, 4, 0, tzinfo=paris),
            ),
            autumn[2:],
        )

    # Recorded GPU type and environment digest (#609) ----------------------------

    def record_run(
        self,
        *,
        gpu_type=None,
        requested_gpu_type=None,
        environment_digest=DIGEST_A,
        partition=None,
        job=None,
        state="succeeded",
        function=None,
        requested_extra=None,
        project=None,
        user=None,
        created_at=None,
    ) -> str:
        """A run with one attempt recording `gpu_type` (as a resolved option),
        `environment_digest`, and the other requested/displayed values given."""
        self.made += 1
        job = job or 5000 + self.made
        requested = {"gpu": 1, **(requested_extra or {})}
        if requested_gpu_type is not None:
            requested["gpu_type"] = requested_gpu_type
        execution, _ = self.registry.register(
            project or self.project, user or self.owner, "execution", requested
        )
        options = {"gpu": ResolvedOption.requested(1)}
        if gpu_type is not None:
            options["gpu_type"] = ResolvedOption.defaulted(gpu_type, "inventory")
        if partition is not None:
            options["partition"] = ResolvedOption.defaulted(partition, "platform")
        named = {"options": options, "environment_digest": environment_digest}
        if function is not None:
            named["call"] = CallIdentity("3.14", *function)
        self.attempt(execution.execution_id, job, state=state, user=user, **named)
        self.set_created(
            execution.execution_id, created_at or CREATED + timedelta(minutes=self.made)
        )
        return execution.execution_id

    def test_a_gpu_type_matches_the_latest_attempts_recorded_resolved_type(self):
        h200 = self.record_run(gpu_type="h200")
        a100 = self.record_run(gpu_type="a100")
        missing = self.record_run()
        self.assertEqual(self.ids(Search(gpu_type="h200")), [h200])
        self.assertEqual(self.ids(Search(gpu_type="a100")), [a100])
        self.assertEqual(self.ids(Search(gpu_type="H200")), [])
        self.assertEqual(self.ids(Search(gpu_type="l40")), [])
        # Every run is still listed without the filter; a missing type matches
        # no supplied value.
        self.assertEqual(len(self.ids()), 3)
        self.assertIn(missing, self.ids())
        # A partition name is not a GPU type, nor is measured accounting hardware.
        by_partition = self.record_run(partition="h200")
        self.assertNotIn(by_partition, self.ids(Search(gpu_type="h200")))
        attempt_id, slurm_job_id = self.conn.execute(
            "SELECT a.id, a.slurm_job_id FROM execution_attempts a "
            "JOIN executions e ON e.execution_id = a.execution_id "
            "WHERE e.execution_id = %s",
            (missing,),
        ).fetchone()
        with self.conn.transaction():
            self.conn.execute(
                "INSERT INTO execution_attempt_accounting ("
                "attempt_id, platform_id, slurm_job_id, status, settled_at, slurm_state, "
                "gpu_type, observed_gpu_type, observed_inventory_version"
                ") VALUES (%s, %s, %s, 'recorded', now(), 'COMPLETED', 'h200', 'h200', 1)",
                (attempt_id, self.alpha.id, slurm_job_id),
            )
        self.assertEqual(self.ids(Search(gpu_type="h200")), [h200])

    def test_a_run_from_before_types_were_resolved_falls_back_to_its_requested_type(self):
        requested_only = self.record_run(requested_gpu_type="h100")
        resolved_wins = self.record_run(gpu_type="a100", requested_gpu_type="h100")
        self.assertEqual(self.ids(Search(gpu_type="h100")), [requested_only])
        self.assertEqual(self.ids(Search(gpu_type="a100")), [resolved_wins])
        self.assertEqual(
            self.ids(Search.build(gpu_type="h100", environment_digest=DIGEST_A)),
            [requested_only],
        )

    def test_only_the_latest_attempts_recorded_gpu_type_and_digest_are_searched(self):
        both, _ = self.registry.register(self.project, self.owner, "execution", {"gpu": 1})
        self.attempt(
            both.execution_id,
            5101,
            state="failed",
            options={
                "gpu": ResolvedOption.requested(1),
                "gpu_type": ResolvedOption.requested("h100"),
            },
            environment_digest=DIGEST_A,
        )
        self.attempt(
            both.execution_id,
            5102,
            state="succeeded",
            options={
                "gpu": ResolvedOption.requested(1),
                "gpu_type": ResolvedOption.requested("h200"),
            },
            environment_digest=DIGEST_B,
        )
        self.assertEqual(self.ids(Search(gpu_type="h100")), [])
        self.assertEqual(self.ids(Search(gpu_type="h200")), [both.execution_id])
        self.assertEqual(self.ids(Search(environment_digest=DIGEST_A)), [])
        self.assertEqual(self.ids(Search(environment_digest=DIGEST_B)), [both.execution_id])

    def test_an_environment_digest_matches_exactly_and_a_missing_one_matches_nothing(self):
        first = self.record_run(environment_digest=DIGEST_A)
        second = self.record_run(environment_digest=DIGEST_B)
        missing = self.record_run(environment_digest=None)
        self.assertEqual(self.ids(Search(environment_digest=DIGEST_A)), [first])
        self.assertEqual(self.ids(Search(environment_digest=DIGEST_B)), [second])
        self.assertEqual(self.ids(Search(environment_digest="sha256:" + "AB" * 32)), [])
        self.assertEqual(self.ids(Search(environment_digest="sha256:" + "ab" * 31)), [])
        self.assertEqual(len(self.ids()), 3)
        self.assertIn(missing, self.ids())
        # The exact recorded value is what the registry returns for the attempt.
        [recorded] = self.conn.execute(
            "SELECT environment_digest FROM execution_attempts a "
            "JOIN executions e ON e.execution_id = a.execution_id WHERE e.execution_id = %s",
            (second,),
        ).fetchone()
        self.assertEqual(recorded, DIGEST_B)

    def test_recorded_filters_combine_with_every_other_filter_by_and(self):
        at = CREATED + timedelta(minutes=30)

        def other(**difference):
            fields = {
                "gpu_type": "h200",
                "environment_digest": DIGEST_A,
                "partition": "gpu",
                "function": ("m", "train_4401"),
                "job": 4401,
                "state": "succeeded",
                "created_at": at,
                "user": self.owner,
                **difference,
            }
            return self.record_run(**fields)

        wanted = other()
        others = {
            "gpu type": other(gpu_type="a100"),
            "environment digest": other(environment_digest=DIGEST_B),
            "partition": other(partition="cpu"),
            "name": other(function=("m", "eval_4401")),
            "job ID": other(job=4402),
            "submitter": other(user=self.other_user),
            "state": other(state="failed"),
            "created after": other(created_at=CREATED + timedelta(minutes=10)),
            "created before": other(created_at=CREATED + timedelta(minutes=50)),
        }
        search = Search.build(
            gpu_type="h200",
            environment_digest=DIGEST_A,
            partition="gpu",
            name="TRAIN_4401",
            slurm_job_id=4401,
            owner_user_id=self.owner,
        )
        minutes = lambda n: CREATED + timedelta(minutes=n)
        kept = {"created_after": minutes(29), "created_before": minutes(31)}
        request = {"search": search, "statuses": ["succeeded"], **kept}
        self.assertEqual(self.ids(**request), [wanted])
        for what in ("gpu type", "environment digest", "partition", "name", "job ID", "submitter"):
            with self.subTest(what=what):
                # Without the search filter entirely, the differing run appears.
                self.assertIn(others[what], self.ids(**kept))
                # With the combined search, it does not.
                self.assertNotIn(others[what], self.ids(search))
        for failed, without in (
            (others["state"], {"search": search, **kept}),
            (
                others["created after"],
                {"search": search, "statuses": ["succeeded"], "created_before": minutes(31)},
            ),
            (
                others["created before"],
                {"search": search, "statuses": ["succeeded"], "created_after": minutes(29)},
            ),
        ):
            with self.subTest(without=sorted(without)):
                self.assertEqual(set(self.ids(**without)), {wanted, failed})

    def test_recorded_filters_apply_before_the_limit_and_across_pages(self):
        wanted_old = self.record_run(gpu_type="h200", environment_digest=DIGEST_A)
        wanted_new = self.record_run(gpu_type="h200", environment_digest=DIGEST_A)
        # Newer runs that fail either recorded filter come first in an unfiltered
        # listing, but must neither fill nor hide a page of matches.
        self.record_run(gpu_type="a100", environment_digest=DIGEST_A)
        self.record_run(gpu_type="h200", environment_digest=DIGEST_B)
        self.record_run(gpu_type=None, environment_digest=None)
        search = Search.build(gpu_type="h200", environment_digest=DIGEST_A)
        first = self.rows(search, limit=1)
        self.assertEqual([r.execution.execution_id for r in first], [wanted_new])
        older_than = (first[0].execution.created_at, first[0].execution.execution_id)
        second = self.rows(search, limit=1, older_than=older_than)
        self.assertEqual([r.execution.execution_id for r in second], [wanted_old])
        self.assertEqual(len(self.ids(search)), 2)
        self.assertEqual(len(self.ids(search, limit=1)), 1)

    def test_recorded_filters_stay_inside_the_project_and_parameterize_values(self):
        mine = self.record_run(gpu_type="h200", environment_digest=DIGEST_A)
        theirs = self.record_run(
            gpu_type="h200", environment_digest=DIGEST_A, project=self.other_project
        )
        search = Search.build(gpu_type="h200", environment_digest=DIGEST_A)
        self.assertEqual(self.ids(search), [mine])
        self.assertNotIn(theirs, self.ids(search))
        # Values built directly (bypassing validation) are bound parameters: a
        # quote, wildcard or statement never widens the listing.
        for bad in (
            Search(gpu_type="h200' OR '1'='1"),
            Search(gpu_type="%"),
            Search(gpu_type="h200'; DROP TABLE executions; --"),
            Search(environment_digest="' OR '1'='1"),
            Search(environment_digest="%"),
            Search(environment_digest=DIGEST_A + "' OR '1'='1"),
        ):
            with self.subTest(search=bad):
                self.assertEqual(self.ids(bad), [])
        self.assertEqual(self.ids(search), [mine])

    # Rank and order ------------------------------------------------------------

    def test_a_ranked_query_lists_exact_matches_before_name_matches(self):
        by_job = self.make_run((7001,), function=("lab", "first"))
        both = self.make_run((7001,), function=("lab", "number_7001"))
        by_name = self.make_run(function=("lab", "step_7001"))
        newer_name = self.make_run(function=("lab", "again_7001_x"))
        self.make_run((7002,))
        # A run that matches in both ways is listed once, among the exact matches;
        # each group is newest first.
        ranked = self.rows(Search(query=parse_query("7001")))
        self.assertEqual(
            [(row.execution.execution_id, row.rank, row.matched_attempt) for row in ranked],
            [(both, 0, 1), (by_job, 0, 1), (newer_name, 1, 0), (by_name, 1, 0)],
        )
        # A query that cannot match a name lists exact matches only, unranked.
        exact = self.rows(Search(query=parse_query("7001", **ID_ONLY)))
        self.assertEqual(
            [(row.execution.execution_id, row.rank) for row in exact], [(both, 0), (by_job, 0)]
        )
        # One that cannot match an ID lists names, unranked.
        self.assertEqual(self.ids(Search(query=parse_query("again"))), [newer_name])
        self.assertEqual(self.ids(Search(query=parse_query("deadbeef"))), [])

    def test_pages_of_a_ranked_listing_neither_skip_nor_repeat_a_run(self):
        same = CREATED + timedelta(hours=1)
        later = same + timedelta(hours=1)
        latest = same + timedelta(hours=2)
        made = [
            (self.make_run((7101,), created_at=CREATED), 0, CREATED),
            # Two name matches created at one instant, with an exact match among them.
            (self.make_run(function=("m", "a_7101"), created_at=same), 1, same),
            (self.make_run(function=("m", "b_7101"), created_at=same), 1, same),
            (self.make_run((7101,), created_at=same), 0, same),
            (self.make_run(function=("m", "c_7101"), created_at=later), 1, later),
            (self.make_run((7101,), created_at=latest), 0, latest),
        ]
        self.make_run((7199,))
        # Rank, then newest first, then Execution ID last: ties by ID are ordered
        # independently of the registry.
        by_id = sorted(made, key=lambda made: made[0], reverse=True)
        expected = [
            execution_id
            for execution_id, _, _ in sorted(
                by_id, key=lambda made: (made[1], -made[2].timestamp())
            )
        ]
        search = Search(query=parse_query("7101"))
        self.assertEqual(self.ids(search), expected)
        for limit in (1, 2, 3, 7):
            with self.subTest(limit=limit):
                paged, older_than, older_rank = [], None, 0
                while True:
                    rows = self.registry.list_latest(
                        self.project,
                        platform_id=self.alpha.id,
                        limit=limit,
                        search=search,
                        older_than=older_than,
                        older_rank=older_rank,
                    )
                    paged += [row.execution.execution_id for row in rows]
                    if len(rows) < limit:
                        break
                    older_than = (rows[-1].execution.created_at, rows[-1].execution.execution_id)
                    older_rank = rows[-1].rank
                self.assertEqual(paged, expected)
                self.assertEqual(len(set(paged)), len(made))

    # Isolation ------------------------------------------------------------------

    def test_a_run_of_another_project_is_as_absent_as_one_that_does_not_exist(self):
        mine = self.make_run((9001,), function=("ours", "Shared_step"), job_name="common-name")
        theirs = self.make_run(
            (9002,),
            function=("theirs", "Shared_step"),
            job_name="common-name",
            project=self.other_project,
        )
        absent = {
            "job ID": (Search(slurm_job_id=9002), Search(slurm_job_id=999999)),
            "full ID": (
                Search(query=parse_query(theirs, **ID_ONLY)),
                Search(query=parse_query("0" * 32, **ID_ONLY)),
            ),
            "ID prefix": (
                Search(query=parse_query(theirs[:8], **ID_ONLY)),
                Search(query=parse_query("ffffffff", **ID_ONLY)),
            ),
            "name": (Search(name=like_pattern("theirs")), Search(name=like_pattern("nowhere"))),
        }
        for what, (present, missing) in absent.items():
            with self.subTest(what=what):
                self.assertEqual(self.ids(present), self.ids(missing))
                self.assertEqual(self.ids(present), [])
        # A name or job name shared with another Project's run still finds only this Project's.
        self.assertEqual(self.ids(Search(name=like_pattern("shared_step"))), [mine])
        self.assertEqual(self.ids(Search(name=like_pattern("common-name"))), [mine])
        # No filter is satisfied by another Project's run.
        self.assertEqual(self.ids(Search(name=like_pattern("theirs"), slurm_job_id=9001)), [])
        self.assertEqual(self.ids(Search(name=like_pattern("ours"), slurm_job_id=9002)), [])
        self.assertEqual(
            self.ids(owner_user_id=self.other_user, search=Search(slurm_job_id=9001)), []
        )

    def test_a_query_of_several_readings_stays_inside_the_project(self):
        theirs = self.make_run((5201,), project=self.other_project, function=("lab", "eval_777777"))
        mine = self.make_run((5202,), function=("lab", "eval_777777"))
        ranked = Search(query=parse_query("777777"))
        self.assertTrue(ranked.ranked)
        self.assertEqual(self.ids(ranked), [mine])
        # A job ID or an Execution ID prefix, with no name: the palette's query.
        either = Search(query=QueryTerms(999999999, theirs[:8], None))
        self.assertEqual(self.ids(either), [])
        self.assertEqual(self.found([self.project], either), [])
        self.assertEqual(self.found([self.other_project], either), [theirs])

    def test_a_service_principal_is_listed_only_its_own_runs(self):
        principals = ServicePrincipalStore(self.db)
        ci = principals.create_principal("nest-ci", **OPS)
        principals.grant(ci.id, self.project, ["run.submit"], platform_id=self.alpha.id, **OPS)
        own, _ = self.registry.register(
            self.project, None, "execution", {"gpu": 1}, owner_service_principal_id=ci.id
        )
        # As the Controller records a service principal's attempt, with its execution
        # following it: controller_owned, no binding. The registry then moves the
        # attempt on as Slurm answers.
        with self.conn.transaction():
            self.conn.execute(
                "INSERT INTO execution_attempts (execution_id, attempt_number, platform_id, "
                "login_node_id, login_node_host, transport_mode, unix_user, "
                "slurm_account_id, slurm_account, slurm_account_origin, execution_authority, "
                "platform_authority_policy_version, project_authority_policy_version, "
                "python_version, function_module, function_name) "
                "VALUES (%s, 1, %s, %s, 'login1.alpha.example', 'A', 'nest', %s, 'proj', "
                "'explicit', 'controller_owned', 1, 1, '3.14', 'ci', 'work')",
                (
                    own.execution_id,
                    self.alpha.id,
                    self.A1.node_id,
                    self.account_ids[self.alpha.id, "proj"],
                ),
            )
            self.conn.execute(
                "UPDATE executions SET status = 'active' WHERE execution_id = %s",
                (own.execution_id,),
            )
        attempt_id = self.conn.execute(
            "SELECT id FROM execution_attempts WHERE execution_id = %s", (own.execution_id,)
        ).fetchone()[0]
        self.registry.record_submission(attempt_id, 9202)
        self.registry.finish_attempt(attempt_id, "succeeded", slurm_state="COMPLETED")
        member = self.make_run((9201,), function=("m", "f_9201"))
        principal_only = {"owner_service_principal_id": ci.id}
        # A search that finds a member's run finds none of the principal's.
        for what, search in {
            "job ID": Search(slurm_job_id=9201),
            "query": Search(query=parse_query("9201")),
            "name": Search(name=like_pattern("f_9201")),
            "submitter": Search(owner_user_id=self.owner),
        }.items():
            with self.subTest(what=what):
                self.assertEqual(self.ids(search), [member])
                self.assertEqual(self.ids(search, owner_user_id=self.owner), [member])
                self.assertEqual(self.ids(search, **principal_only), [])
        # One that finds the principal's run lists it for the principal alone.
        for what, search in {
            "job ID": Search(slurm_job_id=9202),
            "query": Search(query=parse_query("9202")),
            "name": Search(name=like_pattern("ci.work")),
        }.items():
            with self.subTest(what=what):
                self.assertEqual(
                    [
                        (row.execution.execution_id, row.matched_attempt)
                        for row in self.rows(search)
                    ],
                    [(own.execution_id, 1 if search.slurm_job_id or search.query else 0)],
                )
                self.assertEqual(self.ids(search, owner_user_id=self.owner), [])
                self.assertEqual(self.ids(search, owner_service_principal_id=uuid.uuid4()), [])
                [row] = self.rows(search, **principal_only)
                self.assertEqual(
                    (row.execution.execution_id, row.matched_attempt),
                    (own.execution_id, 1 if search.slurm_job_id or search.query else 0),
                )
        self.assertEqual(self.ids(**principal_only), [own.execution_id])
        for job, expected in ((9202, [own.execution_id]), (9201, [])):
            with self.subTest(find_runs=job):
                rows = self.registry.find_runs(
                    [self.project],
                    platform_id=self.alpha.id,
                    search=Search(query=parse_query(str(job), **ID_ONLY)),
                    limit=LIMIT,
                    **principal_only,
                )
                self.assertEqual([row.execution.execution_id for row in rows], expected)

    # find_runs ------------------------------------------------------------------

    def test_find_runs_lists_the_runs_of_the_given_projects_only(self):
        mine = self.make_run((9101,))
        theirs = self.make_run((9102,), project=self.other_project)
        stranger = self.projects.create_project("r", created_by_user_id=self.owner).id
        self.open_project(stranger)
        unlisted = self.make_run((9103,), project=stranger)
        self.make_run((9104,), endpoint=self.B1)
        projects = [self.project, self.other_project, stranger]

        def by_id(text):
            return Search(query=parse_query(text, **ID_ONLY))

        for given, text, expected in (
            (projects, "9103", [unlisted]),
            (projects, "9102", [theirs]),
            (projects, "9101", [mine]),
            (projects, "9104", []),
            ([self.project, self.other_project], "9103", []),
            ([self.other_project], "9101", []),
            ([self.other_project], "9102", [theirs]),
            ([stranger], "9103", [unlisted]),
            ([str(self.project)], "9101", [mine]),
            ((), "9101", []),
        ):
            with self.subTest(projects=given, text=text):
                self.assertEqual(self.found(given, by_id(text)), expected)
        # By Execution ID: its full 32 characters or a prefix of 8.
        self.assertEqual(self.found([self.other_project], by_id(theirs)), [theirs])
        self.assertEqual(self.found([self.other_project], by_id(theirs[:8].upper())), [theirs])
        self.assertEqual(self.found([self.project], by_id(theirs)), [])
        # A job ID reused by two Projects' runs, newest first; and at most `limit`.
        again = self.make_run((9102,), project=self.other_project)
        self.assertEqual(self.found(projects, by_id("9102")), [again, theirs])
        rows = self.registry.find_runs(
            projects, platform_id=self.alpha.id, search=by_id("9102"), limit=1
        )
        self.assertEqual(
            [(row.execution.execution_id, row.matched_attempt) for row in rows], [(again, 1)]
        )

    def test_find_runs_refuses_anything_but_an_id_query(self):
        exact = parse_query("12", **ID_ONLY)
        refused = {
            "no query": Search(),
            "job ID filter alone": Search(slurm_job_id=12),
            "name query": Search(query=parse_query("keeper")),
            "job ID query that also searches names": Search(query=parse_query("12")),
            "job ID filter": Search(query=exact, slurm_job_id=12),
            "name filter": Search(query=exact, name=like_pattern("x")),
            "partition filter": Search(query=exact, partition="gpu"),
            "submitter filter": Search(query=exact, owner_user_id=self.owner),
            "gpu_type filter": Search(query=exact, gpu_type="h200"),
            "environment_digest filter": Search(query=exact, environment_digest=DIGEST_A),
        }
        for what, search in refused.items():
            with self.subTest(what=what), self.assertRaises(ValueError):
                self.registry.find_runs(
                    [self.project], platform_id=self.alpha.id, search=search, limit=LIMIT
                )
        self.assertEqual(self.found([self.project], Search(query=exact)), [])
        self.assertEqual(self.found([], Search(query=exact)), [])
