"""GPU-hour showback (#456): who sees which figures, through the real auth listener.

Executions are submitted through the real gRPC `SubmitExecution` to the `FakeHpc`
login node and their Slurm accounting is collected by the real collector, with
`sacct`'s `Start`, `End` and `AllocTRES` set per job, against a real PostgreSQL
(as `test_console_executions.py`). Each Project role, a platform administrator
with no role (#430), support access (#335) and the management API are asked for
the same figures; a Member's answer must never hold another member's figure.
The browser test checks the Console shows a Member no per-member breakdown.
"""

import csv
import io
import json
import os
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import ClassVar
from unittest import mock

from test_console import _evidence
from test_console_executions import _ConsoleExecutionsBase, _ExecutionsBrowserBase
from test_registry_admission import browser

from nest.auth import INSECURE_SESSION_COOKIE
from nest.authz import AdminService
from nest.authz.usage import parse_range

SLURM_TIME = "%Y-%m-%dT%H:%M:%S"


class _UsageBase(_ConsoleExecutionsBase):
    def setUp(self):
        super().setUp()
        for user, address in (
            (self.owner, "owner@example.org"),
            (self.member, "member@example.org"),
            (self.admin, "admin@example.org"),
        ):
            self.sql("UPDATE users SET email = %s WHERE id = %s", address, user)
        self.root = self.identities.create_user(display_name="root").id
        self.identities.grant_platform_role(self.root, "platform_admin")
        # Started five hours ago, so every figure is inside the default 30 days.
        self.start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=5)

    def ran(self, user, tres: str, hours: float, *, collect=True) -> str:
        """Runs a job as `user` that Slurm reports allocating `tres` for `hours`."""
        execution_id = self.submit_as(user)
        job = self.get(execution_id, token=self.token(user)).slurm_job_id
        end = self.start + timedelta(hours=hours)
        self.hpc.set_accounting(
            job, Start=self.start.strftime(SLURM_TIME), End=end.strftime(SLURM_TIME), AllocTRES=tres
        )
        if not collect:
            self.hpc.hide_accounting(job)
        return execution_id

    def scenario(self):
        """Member: 2 x a100 for 3 h; Owner: 8 x h100 on two nodes for 1 h; a CPU-only
        run; a run whose accounting is still pending."""
        self.ran(self.member, "billing=8,cpu=8,gres/gpu:a100=2,gres/gpu=2,mem=16G,node=1", 3)
        self.ran(self.owner, "cpu=32,gres/gpu:h100=8,mem=64G,node=2", 1)
        self.ran(self.member, "cpu=1,mem=1G,node=1", 2)
        self.ran(self.member, "cpu=1,gres/gpu=1,mem=1G,node=1", 1, collect=False)
        self.collect()

    def usage(self, user, path=None, **query) -> tuple[int, dict, bytes]:
        path = path or f"/api/projects/{self.project}/usage"
        if query:
            path += "?" + "&".join(f"{k}={v}" for k, v in query.items())
        status, headers, body = self.raw("GET", path, user)
        answer = json.loads(body) if headers.get_content_type() == "application/json" else {}
        return status, answer, body

    def ok_usage(self, user, path=None, **query) -> dict:
        status, answer, _ = self.usage(user, path, **query)
        self.assertEqual(status, 200, answer)
        return answer

    def admin_reads(self, event):
        return self.sql(
            "SELECT actor_user_id, project_id, outcome, reason, details FROM security_audit_events "
            "WHERE event = %s ORDER BY id",
            event,
        )

    def csv_rows(self, user, path):
        status, _, body = self.raw("GET", path, user)
        self.assertEqual(status, 200, body)
        return list(csv.DictReader(io.StringIO(body.decode())))


class VisibilityTests(_UsageBase):
    def setUp(self):
        super().setUp()
        self.scenario()

    def test_every_member_sees_the_total_and_their_own_only(self):
        for user, own in ((self.member, 6.0), (self.viewer, 0.0)):
            with self.subTest(user=user):
                status, answer, body = self.usage(user)
                self.assertEqual(status, 200, answer)
                self.assertEqual(answer["total"]["gpu_hours"], 14.0)
                self.assertEqual(answer["total"]["attempts"], 2)
                self.assertEqual(answer["own"]["gpu_hours"], own)
                # No other member's figure, name or address: the key is absent, not zero.
                self.assertNotIn("members", answer)
                for other in (self.owner, self.admin):
                    self.assertNotIn(str(other).encode(), body)
                self.assertNotIn(b"@example.org", body)
                self.assertNotIn(b"owner", body)
                self.assertFalse(answer["support"])

    def test_the_total_is_grouped_by_platform_and_gpu_type(self):
        total = self.ok_usage(self.member)["total"]
        self.assertEqual(
            [(b["platform"]["slug"], b["gpu_type"], b["gpu_hours"]) for b in total["breakdown"]],
            [("nano", "h100", 8.0), ("nano", "a100", 6.0)],
        )
        # The pending run is counted apart, never silently left out; the CPU-only run
        # is no GPU usage.
        self.assertEqual(
            total["uncounted"],
            {"running": 0, "pending": 1, "unavailable": 0, "incomplete": 0, "total": 1},
        )

    def test_owners_and_admins_see_each_member_with_names_and_addresses(self):
        for user in (self.owner, self.admin):
            with self.subTest(user=user):
                answer = self.ok_usage(user)
                members = {
                    m["display_name"]: (
                        m["kind"],
                        m["email"],
                        m["gpu_hours"],
                        m["uncounted"]["total"],
                    )
                    for m in answer["members"]
                }
                self.assertEqual(
                    members,
                    {
                        "owner": ("user", "owner@example.org", 8.0, 0),
                        "member": ("user", "member@example.org", 6.0, 1),
                    },
                )
                self.assertEqual(
                    [m["display_name"] for m in answer["members"]], ["owner", "member"]
                )

    def test_a_role_less_platform_admin_is_answered_not_found(self):
        status, answer, _ = self.usage(self.root)
        self.assertEqual((status, answer), (404, {"error": "not_found"}))
        status, answer, _ = self.usage(self.root, format="csv")
        self.assertEqual(status, 404)
        refused = self.admin_reads("project.usage.read")
        self.assertEqual(
            [(r["actor_user_id"], r["outcome"], r["reason"]) for r in refused],
            [(self.root, "denied", "not_a_member")] * 2,
        )

    def test_a_non_member_and_another_projects_member_are_answered_not_found(self):
        status, answer, _ = self.usage(self.outsider)
        self.assertEqual((status, answer), (404, {"error": "not_found"}))
        status, answer, _ = self.usage(self.member, f"/api/projects/{self.other}/usage")
        self.assertEqual(status, 404)

    def test_support_access_sees_members_and_is_audited(self):
        AdminService(self.db).join_as_support(
            browser(self.root), self.project, reason="Investigate usage"
        )
        answer = self.ok_usage(self.root)
        self.assertTrue(answer["support"])
        self.assertEqual(answer["role"], "viewer")
        self.assertEqual(
            {m["email"] for m in answer["members"]}, {"owner@example.org", "member@example.org"}
        )
        [read] = [r for r in self.admin_reads("project.usage.read") if r["outcome"] == "succeeded"]
        self.assertEqual(read["actor_user_id"], self.root)
        self.assertEqual(read["project_id"], self.project)
        self.assertEqual((read["details"]["support"], read["details"]["format"]), (True, "json"))
        # Nothing personal: only the range and the format.
        self.assertNotIn("@", json.dumps(read["details"]))
        # The ordinary members' reads are not admin reads.
        self.ok_usage(self.owner)
        self.assertEqual(
            len([r for r in self.admin_reads("project.usage.read") if r["outcome"] == "succeeded"]),
            1,
        )

    def test_support_shows_in_own_usage_only_through_the_project_page(self):
        AdminService(self.db).join_as_support(
            browser(self.root), self.project, reason="Investigate usage"
        )
        # The unaudited own view lists no Project held only as support access.
        self.assertEqual(self.ok_usage(self.root, "/api/usage")["projects"], [])

    def test_an_expired_support_grant_is_answered_not_found(self):
        AdminService(self.db).join_as_support(
            browser(self.root), self.project, reason="Investigate usage"
        )
        self.sql(
            "ALTER TABLE project_memberships DISABLE TRIGGER project_memberships_support_rules"
        )
        try:
            self.sql(
                "UPDATE project_memberships SET support_expires_at = now() - interval '1 second' "
                "WHERE project_id = %s AND user_id = %s",
                self.project,
                self.root,
            )
        finally:
            self.sql(
                "ALTER TABLE project_memberships ENABLE TRIGGER project_memberships_support_rules"
            )
        status, answer, body = self.usage(self.root)
        self.assertEqual((status, answer), (404, {"error": "not_found"}))
        self.assertNotIn(b"members", body)

    def test_an_owners_cli_session_gets_no_members_and_no_csv(self):
        token = self.token(self.owner, "projects:read")

        def get(path):
            request = urllib.request.Request(
                self.base + path, headers={"Authorization": f"Bearer {token}"}
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as exc:
                with exc:
                    return exc.code, json.loads(exc.read())

        status, answer = get(f"/api/projects/{self.project}/usage")
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["total"]["gpu_hours"], 14.0)
        self.assertNotIn("members", answer)
        status, answer = get(f"/api/projects/{self.project}/usage?format=csv")
        self.assertEqual((status, answer), (403, {"error": "forbidden", "reason": "browser_only"}))
        status, answer = get("/api/usage")
        self.assertEqual((status, answer["own"]["gpu_hours"]), (200, 8.0))
        status, answer = get("/api/admin/usage")
        self.assertEqual(status, 403)

    def test_the_csv_is_for_owners_admins_and_support_only(self):
        for user in (self.member, self.viewer):
            with self.subTest(user=user):
                status, answer, _ = self.usage(user, format="csv")
                self.assertEqual((status, answer), (403, {"error": "forbidden", "reason": "role"}))
        status, headers, body = self.raw(
            "GET", f"/api/projects/{self.project}/usage?format=csv", self.owner
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(headers.get_content_type(), "text/csv")
        self.assertIn("attachment;", headers["Content-Disposition"])
        rows = list(csv.DictReader(io.StringIO(body.decode())))
        self.assertEqual(
            sorted((r["name"], r["email"], r["gpu_type"], r["gpu_hours"]) for r in rows),
            [
                # The member's run whose accounting is still pending, on the row
                # without a GPU type that also holds the CPU-hours.
                ("member", "member@example.org", "", ""),
                ("member", "member@example.org", "a100", "6.0"),
                ("owner", "owner@example.org", "", ""),
                ("owner", "owner@example.org", "h100", "8.0"),
            ],
        )
        left_out = [r for r in rows if not r["gpu_type"]]
        self.assertEqual(
            [(r["uncounted_pending"], r["uncounted_running"]) for r in left_out],
            [("0", "0"), ("1", "0")],
        )
        status, answer, _ = self.usage(self.owner, format="xml")
        self.assertEqual((status, answer), (400, {"error": "invalid_request"}))

    def test_own_usage_lists_each_project_with_its_total(self):
        answer = self.ok_usage(self.member, "/api/usage")
        self.assertEqual(answer["own"]["gpu_hours"], 6.0)
        self.assertEqual(answer["own"]["uncounted"]["pending"], 1)
        [project] = answer["projects"]
        self.assertEqual(
            (project["id"], project["role"], project["own"]["gpu_hours"]),
            (str(self.project), "member", 6.0),
        )
        self.assertEqual(project["total"]["gpu_hours"], 14.0)
        self.assertNotIn("members", project)
        self.assertEqual(answer["elsewhere"]["gpu_hours"], 0.0)
        # A User with no Project and no usage reads zeros, not an error.
        empty = self.ok_usage(self.root, "/api/usage")
        self.assertEqual((empty["own"]["gpu_seconds"], empty["projects"]), (0, []))

    def test_the_management_api_shows_everything_and_is_audited(self):
        answer = self.ok_usage(self.root, "/api/admin/usage")
        self.assertEqual(answer["total"]["gpu_hours"], 14.0)
        [project] = answer["projects"]
        self.assertEqual((project["id"], project["gpu_hours"]), (str(self.project), 14.0))
        users = {u["display_name"]: (u["email"], u["gpu_hours"]) for u in answer["users"]}
        self.assertEqual(
            users, {"owner": ("owner@example.org", 8.0), "member": ("member@example.org", 6.0)}
        )
        self.assertEqual(
            [(p["user_id"], p["project_id"], p["gpu_hours"]) for p in answer["pairs"]],
            [(str(self.owner), str(self.project), 8.0), (str(self.member), str(self.project), 6.0)],
        )
        status, headers, body = self.raw("GET", "/api/admin/usage?format=csv", self.root)
        self.assertEqual((status, headers.get_content_type()), (200, "text/csv"))
        rows = list(csv.DictReader(io.StringIO(body.decode())))
        self.assertEqual(
            sorted(
                (r["name"], r["gpu_type"], r["gpu_hours"], r["uncounted_pending"]) for r in rows
            ),
            [
                ("member", "", "", "1"),
                ("member", "a100", "6.0", ""),
                ("owner", "", "", "0"),
                ("owner", "h100", "8.0", ""),
            ],
        )
        reads = [r for r in self.admin_reads("admin.usage.read") if r["outcome"] == "succeeded"]
        self.assertEqual([r["details"]["format"] for r in reads], ["json", "csv"])
        self.assertEqual({r["actor_user_id"] for r in reads}, {self.root})

    def test_the_management_api_refuses_everyone_else(self):
        for user in (self.owner, self.member):
            with self.subTest(user=user):
                status, answer, _ = self.usage(user, "/api/admin/usage")
                self.assertEqual(
                    (status, answer),
                    (403, {"error": "forbidden", "reason": "platform_admin_required"}),
                )
        refused = [r for r in self.admin_reads("admin.usage.read") if r["outcome"] == "denied"]
        self.assertEqual(len(refused), 2)

    def test_a_bad_range_is_refused(self):
        for query in (
            {"from": "2026-13-01"},
            {"from": "2026-01-02", "to": "2026-01-01"},
            {"from": "2020-01-01", "to": "2026-01-01"},
            {"to": "2026-01-01T00:00:00"},
        ):
            with self.subTest(query=query):
                status, answer, _ = self.usage(self.owner, **query)
                self.assertEqual((status, answer), (400, {"error": "invalid_request"}))


class LeftOutTests(_UsageBase):
    def test_a_range_with_only_pending_work_shows_it_everywhere(self):
        self.ran(self.member, "cpu=1,gres/gpu=1,mem=1G,node=1", 1, collect=False)
        self.collect()
        pending = {"running": 0, "pending": 1, "unavailable": 0, "incomplete": 0, "total": 1}
        own = self.ok_usage(self.member, "/api/usage")
        [project] = own["projects"]
        member_view = self.ok_usage(self.member)
        owner_view = self.ok_usage(self.owner)
        [member_row] = [m for m in owner_view["members"] if m["user_id"] == str(self.member)]
        admin = self.ok_usage(self.root, "/api/admin/usage")
        [pair] = admin["pairs"]
        for name, figures in (
            ("own", own["own"]),
            ("own, the Project's total", project["total"]),
            ("member's view", member_view["total"]),
            ("member's view, own", member_view["own"]),
            ("owner's view", owner_view["total"]),
            ("owner's view, the member", member_row),
            ("management", admin["total"]),
            ("management, the pair", pair),
        ):
            with self.subTest(view=name):
                self.assertEqual((figures["gpu_seconds"], figures["uncounted"]), (0, pending))
        for user, path in (
            (self.owner, f"/api/projects/{self.project}/usage?format=csv"),
            (self.root, "/api/admin/usage?format=csv"),
        ):
            with self.subTest(path=path):
                [row] = self.csv_rows(user, path)
                self.assertEqual(
                    (row["user_id"], row["gpu_hours"], row["uncounted_pending"]),
                    (str(self.member), "", "1"),
                )

    def test_a_mixed_type_job_counts_once_in_total_and_once_in_each_type(self):
        self.ran(self.owner, "cpu=2,gres/gpu:a100=1,gres/gpu:h100=1,mem=1G,node=1", 1)
        self.collect()
        total = self.ok_usage(self.owner)["total"]
        self.assertEqual((total["gpu_hours"], total["attempts"]), (2.0, 1))
        self.assertEqual(
            sorted((r["gpu_type"], r["gpu_hours"], r["attempts"]) for r in total["breakdown"]),
            [("a100", 1.0, 1), ("h100", 1.0, 1)],
        )
        [pair] = self.ok_usage(self.root, "/api/admin/usage")["pairs"]
        self.assertEqual((pair["gpu_hours"], pair["attempts"]), (2.0, 1))
        for user, path in (
            (self.owner, f"/api/projects/{self.project}/usage?format=csv"),
            (self.root, "/api/admin/usage?format=csv"),
        ):
            with self.subTest(path=path):
                rows = self.csv_rows(user, path)
                # The row without a GPU type holds the owner's CPU-hours: 2 CPUs, 1 h.
                self.assertEqual(
                    sorted(
                        (r["gpu_type"], r["gpu_hours"], r["attempts"], r["cpu_hours"]) for r in rows
                    ),
                    [("", "", "", "2.0"), ("a100", "1.0", "1", ""), ("h100", "1.0", "1", "")],
                )

    def test_names_never_reach_a_spreadsheet_as_formulas(self):
        names = {
            self.member: '\u3000\uff1dHYPERLINK("http://attacker.example")',
            self.owner: "\t@SUM(1)\r\n=2",
        }
        for user, name in names.items():
            self.sql("UPDATE users SET display_name = %s WHERE id = %s", name, user)
        self.sql("UPDATE users SET email = %s WHERE id = %s", "+1@example.org", self.member)
        self.sql("UPDATE projects SET name = %s WHERE id = %s", "-2+3", self.project)
        self.ran(self.member, "cpu=1,gres/gpu:a100=1,mem=1G,node=1", 1)
        self.ran(self.owner, "cpu=1,gres/gpu:a100=1,mem=1G,node=1", 1)
        self.collect()
        for user, path in (
            (self.owner, f"/api/projects/{self.project}/usage?format=csv"),
            (self.root, "/api/admin/usage?format=csv"),
        ):
            with self.subTest(path=path):
                rows = {r["user_id"]: r for r in self.csv_rows(user, path)}
                self.assertEqual(
                    rows[str(self.member)]["name"],
                    '\'\u3000\uff1dHYPERLINK("http://attacker.example")',
                )
                self.assertEqual(rows[str(self.member)]["email"], "'+1@example.org")
                self.assertEqual(rows[str(self.owner)]["name"], "'@SUM(1)=2")
                self.assertEqual({r["project"] for r in rows.values()}, {"'-2+3"})


class CpuHoursTests(_UsageBase):
    """CPU-hours (#460) beside the GPU-hours on every page and export of #456."""

    LEFT_OUT: ClassVar[dict[str, int]] = {
        "running": 0,
        "pending": 1,
        "unavailable": 0,
        "incomplete": 0,
        "total": 1,
    }

    def test_every_page_and_export_carries_the_cpu_hours_beside_the_gpu_hours(self):
        self.scenario()
        # CPUs allocated x time: the member 8 x 3 h and 1 x 2 h, the owner 32 x 1 h.
        answer = self.ok_usage(self.member)
        total = answer["total"]
        self.assertEqual(
            (total["cpu_hours"], total["cpu_seconds"], total["cpu_attempts"]), (58.0, 208800, 3)
        )
        self.assertEqual((total["gpu_hours"], total["attempts"]), (14.0, 2))
        self.assertEqual((answer["own"]["cpu_hours"], answer["own"]["gpu_hours"]), (26.0, 6.0))
        self.assertEqual(
            [
                (b["platform"]["slug"], b["cpu_hours"], b["attempts"])
                for b in total["cpu_breakdown"]
            ],
            [("nano", 58.0, 3)],
        )
        # The same run is pending for both figures; nothing is left out of only one.
        self.assertEqual(
            (total["cpu_uncounted"], total["uncounted"]), (self.LEFT_OUT, self.LEFT_OUT)
        )
        members = {
            m["display_name"]: (m["cpu_hours"], m["cpu_attempts"], m["gpu_hours"])
            for m in self.ok_usage(self.owner)["members"]
        }
        self.assertEqual(members, {"owner": (32.0, 1, 8.0), "member": (26.0, 2, 6.0)})

        own = self.ok_usage(self.member, "/api/usage")
        self.assertEqual((own["own"]["cpu_hours"], own["own"]["gpu_hours"]), (26.0, 6.0))
        [project] = own["projects"]
        self.assertEqual((project["own"]["cpu_hours"], project["total"]["cpu_hours"]), (26.0, 58.0))
        self.assertEqual((own["elsewhere"]["cpu_hours"], own["elsewhere"]["gpu_hours"]), (0.0, 0.0))

        admin = self.ok_usage(self.root, "/api/admin/usage")
        self.assertEqual((admin["total"]["cpu_hours"], admin["total"]["gpu_hours"]), (58.0, 14.0))
        self.assertEqual(
            [(p["cpu_hours"], p["gpu_hours"]) for p in admin["projects"]], [(58.0, 14.0)]
        )
        self.assertEqual(
            {u["display_name"]: (u["cpu_hours"], u["gpu_hours"]) for u in admin["users"]},
            {"owner": (32.0, 8.0), "member": (26.0, 6.0)},
        )
        self.assertEqual(
            [(p["user_id"], p["cpu_hours"], p["gpu_hours"]) for p in admin["pairs"]],
            [
                (str(self.owner), 32.0, 8.0),
                (str(self.member), 26.0, 6.0),
            ],
        )

        for user, path in (
            (self.owner, f"/api/projects/{self.project}/usage?format=csv"),
            (self.root, "/api/admin/usage?format=csv"),
        ):
            with self.subTest(path=path):
                rows = self.csv_rows(user, path)
                # Each owner's CPU-hours are on its row without a GPU type.
                self.assertEqual(
                    sorted(
                        (r["name"], r["gpu_type"], r["cpu_hours"], r["cpu_attempts"]) for r in rows
                    ),
                    [
                        ("member", "", "26.0", "2"),
                        ("member", "a100", "", ""),
                        ("owner", "", "32.0", "1"),
                        ("owner", "h100", "", ""),
                    ],
                )
                [member] = [r for r in rows if r["cpu_hours"] == "26.0"]
                self.assertEqual(
                    (member["cpu_uncounted_pending"], member["cpu_uncounted_incomplete"]),
                    ("1", "0"),
                )

    def test_a_requeued_job_adds_the_hours_of_its_final_run_only(self):
        execution_id = self.submit_as(self.owner)
        job = self.get(execution_id).slurm_job_id
        # The run is recorded once it ends, so the record is asked for again.
        self.sql(
            "DELETE FROM execution_attempt_accounting q USING execution_attempts a "
            "WHERE a.id = q.attempt_id AND a.execution_id = %s",
            execution_id,
        )
        self.sql(
            "INSERT INTO execution_attempt_accounting (attempt_id, platform_id, slurm_job_id) "
            "SELECT id, platform_id, slurm_job_id FROM execution_attempts "
            "WHERE execution_id = %s",
            execution_id,
        )
        # Slurm requeued the job: the first run lasted 5 s, the final run 1 s. The
        # fake login node dates both from the submission, moments ago, so the range
        # is asked for until an hour from now.
        self.hpc.requeue(job, after_seconds=10)
        self.hpc.set_accounting(job, AllocTRES="cpu=100,gres/gpu=2,mem=1G,node=1")
        self.collect()
        until = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        total = self.ok_usage(self.owner, to=until)["total"]
        # The final run only: 100 CPUs and 2 GPUs for a second, not for the 6 s of both.
        self.assertEqual(
            (total["cpu_seconds"], total["gpu_seconds"], total["cpu_attempts"]), (100, 2, 1)
        )
        self.assertEqual(total["cpu_uncounted"]["total"], 0)
        # It is the final run that was attached: the requeued run ran on fake-node2.
        [accounting] = [
            a["accounting"] for a in self.ok("GET", self.path(execution_id), self.owner)["attempts"]
        ]
        self.assertEqual(accounting["node_list"], "fake-node1")

    def test_a_cpu_run_without_gpus_is_cpu_hours_only(self):
        self.ran(self.member, "cpu=16,mem=1G,node=1", 2)
        self.collect()
        total = self.ok_usage(self.member)["total"]
        self.assertEqual((total["cpu_hours"], total["cpu_attempts"]), (32.0, 1))
        self.assertEqual((total["gpu_hours"], total["attempts"]), (0.0, 0))
        self.assertEqual(total["breakdown"], [])
        self.assertEqual(
            [(b["platform"]["slug"], b["cpu_hours"]) for b in total["cpu_breakdown"]],
            [("nano", 32.0)],
        )

    def test_a_cpu_run_alone_is_a_pair_of_the_admin_json_and_csv(self):
        # This owner has no GPU row at all, so the pair must come from the CPU rows.
        self.ran(self.member, "cpu=16,mem=1G,node=1", 2)
        self.collect()
        admin = self.ok_usage(self.root, "/api/admin/usage")
        [pair] = admin["pairs"]
        self.assertEqual(
            (pair["user_id"], pair["gpu_hours"], pair["cpu_hours"], pair["cpu_attempts"]),
            (str(self.member), 0.0, 32.0, 1),
        )
        [row] = self.csv_rows(self.root, "/api/admin/usage?format=csv")
        self.assertEqual(
            (row["name"], row["gpu_hours"], row["cpu_hours"], row["cpu_attempts"]),
            ("member", "", "32.0", "1"),
        )

    def test_an_owner_with_only_cpu_work_or_only_work_left_out_is_in_every_list(self):
        # The member has one CPU-only run and nothing else. The owner has one run
        # that Slurm reported no `cpu=` for, so only attempts left out of the
        # CPU-hours. Neither has GPU-hours, so each list of owners has to take
        # its owners from the CPU figures as well.
        self.ran(self.member, "cpu=16,mem=1G,node=1", 2)
        self.ran(self.owner, "mem=1G,node=1", 1)
        self.collect()
        hours, left = (32.0, 1, 0), (0.0, 0, 1)
        expected = {"member": hours, "owner": left}

        def kept(figure: dict) -> tuple:
            return (
                figure["cpu_hours"],
                figure["cpu_attempts"],
                figure["cpu_uncounted"]["incomplete"],
            )

        admin = self.ok_usage(self.root, "/api/admin/usage")
        self.assertEqual(
            {p["user_id"]: kept(p) for p in admin["pairs"]},
            {str(self.member): hours, str(self.owner): left},
        )
        self.assertEqual({u["display_name"]: kept(u) for u in admin["users"]}, expected)
        [project] = admin["projects"]
        # The Project has both: the CPU-hours of one owner and the left-out work of
        # the other.
        self.assertEqual((kept(project), project["gpu_hours"]), ((32.0, 1, 1), 0.0))
        members = {m["display_name"]: kept(m) for m in self.ok_usage(self.owner)["members"]}
        self.assertEqual(members, expected)
        for user, path in (
            (self.owner, f"/api/projects/{self.project}/usage?format=csv"),
            (self.root, "/api/admin/usage?format=csv"),
        ):
            with self.subTest(path=path):
                rows = {
                    r["name"]: (
                        r["cpu_hours"],
                        r["cpu_attempts"],
                        r["cpu_uncounted_incomplete"],
                    )
                    for r in self.csv_rows(user, path)
                    if r["gpu_type"] == ""
                }
                self.assertEqual(rows, {"member": ("32.0", "1", "0"), "owner": ("0.0", "0", "1")})


class RangeTests(_UsageBase):
    def test_a_range_clips_each_allocation(self):
        self.ran(self.member, "cpu=4,gres/gpu=4,mem=8G,node=1", 2)
        self.collect()
        middle = self.start + timedelta(hours=1)
        before = self.ok_usage(
            self.member,
            **{
                "from": (self.start - timedelta(days=1)).date().isoformat(),
                "to": middle.isoformat().replace("+00:00", "Z"),
            },
        )
        self.assertEqual(before["total"]["gpu_hours"], 4.0)
        after = self.ok_usage(self.member, **{"from": middle.isoformat().replace("+00:00", "Z")})
        self.assertEqual(after["total"]["gpu_hours"], 4.0)
        self.assertEqual(self.ok_usage(self.member)["total"]["gpu_hours"], 8.0)


class UsageBrowserTests(_ExecutionsBrowserBase, _UsageBase):
    def test_the_pages_show_the_cpu_hours_beside_the_gpu_hours(self):
        self.scenario()
        page = self.go("/usage", "GPU usage")
        # The tiles' names are their accessible names; the member's 26 CPU-hours
        # stand beside their 6 GPU-hours.
        tile = page.get_by_label("Your CPU-hours", exact=True)
        tile.wait_for()
        self.assertIn("26", tile.inner_text())
        self.assertEqual(
            page.get_by_label("Your GPU-hours", exact=True).inner_text(), "6\nGPU-hours"
        )
        page.get_by_text("The CPU-hours are CPUs allocated", exact=False).wait_for()
        # One Platform: no table that would repeat the total.
        self.assertEqual(page.get_by_role("table", name="CPU-hours by Platform").count(), 0)
        self.assertEqual(page.get_by_text("For the CPU-hours:", exact=False).count(), 0)
        owner = self.open_as(self.owner)
        page = self.go(f"/projects/{self.project}/usage", "GPU usage", owner)
        table = page.get_by_role("table", name="GPU-hours by member")
        table.wait_for()
        self.assertIn("CPU-hours", table.inner_text())
        self.assertIn("58", page.get_by_label("Project CPU-hours", exact=True).inner_text())
        root = self.open_as(self.root)
        page = self.go("/admin/usage", "Usage", root)
        page.get_by_role("table", name="GPU-hours by user and Project").wait_for()
        self.assertIn(
            "CPU-hours",
            page.get_by_role("table", name="GPU-hours by user", exact=True).inner_text(),
        )
        self.shoot("usage-cpu-hours", root)
        self.assertEqual(self.problems, [])

    def test_a_run_without_a_cpu_count_is_named_as_left_out_of_the_cpu_hours_only(self):
        # Slurm reported GPUs but no `cpu=` for this run: it has GPU-hours, and is
        # left out of the CPU-hours as incomplete, never counted as zero.
        self.ran(self.member, "gres/gpu=1,mem=1G,node=1", 1)
        self.collect()
        page = self.go("/usage", "GPU usage")
        page.get_by_text(
            "For the CPU-hours: 1 attempt isn’t counted: 1 without a complete Slurm record.",
            exact=True,
        ).wait_for()
        # Nothing is left out of the GPU-hours: no notice for them, with the prefix or without.
        self.assertEqual(page.get_by_text("For the GPU-hours:", exact=False).count(), 0)
        self.assertEqual(
            page.get_by_text(
                "1 attempt isn’t counted: 1 without a complete Slurm record.", exact=True
            ).count(),
            0,
        )
        self.assertEqual(self.problems, [])

    def test_at_360_px_the_cpu_hours_are_shown_where_the_gpu_hours_are(self):
        # On a phone 360 px wide, each table shows its CPU-hours column beside the
        # GPU-hours one, as at any other width: neither column has a breakpoint of
        # its own. The page does not scroll sideways (#285); a table that is too
        # wide scrolls inside its own box.
        self.scenario()
        gpu, cpu = ["GPU-hours"], ["CPU-hours"]
        for user, route, heading, tables in (
            (
                self.member,
                "/usage",
                "GPU usage",
                [
                    (
                        "GPU-hours by Project",
                        ["Yours", "Project total"],
                        ["Yours, CPU-hours", "Project total, CPU-hours"],
                    )
                ],
            ),
            (
                self.owner,
                f"/projects/{self.project}/usage",
                "GPU usage",
                [("GPU-hours by member", gpu, cpu)],
            ),
            (
                self.root,
                "/admin/usage",
                "Usage",
                [
                    ("GPU-hours by Project", gpu, cpu),
                    ("GPU-hours by user", gpu, cpu),
                    ("GPU-hours by user and Project", gpu, cpu),
                ],
            ),
        ):
            page = self.open_as(user)
            self.go(route, heading, page)
            page.set_viewport_size({"width": 360, "height": 800})
            for name, gpu_columns, cpu_columns in tables:
                with self.subTest(route=route, table=name):
                    table = page.get_by_role("table", name=name)
                    headers = [
                        t.strip() for t in table.get_by_role("columnheader").all_text_contents()
                    ]
                    for label in (*gpu_columns, *cpu_columns):
                        self.assertIn(label, headers)
            # Each table scrolls in its own box: it ends inside the viewport.
            widest = page.evaluate(
                "Math.max(...[...document.querySelectorAll('table')]"
                ".map((t) => t.getBoundingClientRect().right))"
            )
            self.assertLessEqual(widest, 360, route)
            # Nothing else reaches past the viewport: neither the page's content
            # nor a table's box. Only what a table scrolls to inside its own box
            # may lie beyond it.
            outside = page.evaluate(
                """(() => { const scrolls = (e) => {
                for (let a = e.parentElement; a && a !== document.body; a = a.parentElement)
                if (/(auto|scroll)/.test(getComputedStyle(a).overflowX)) return true;
                return false; }
                return [...document.querySelectorAll('body *')].filter((e) => {
                const r = e.getBoundingClientRect();
                return r.width > 0 && r.right > 360.5 && !scrolls(e); }).length; })()"""
            )
            self.assertEqual(outside, 0, route)
            overflow = page.evaluate(
                "Math.max(...[document.documentElement, document.getElementById('main')]"
                ".map((e) => e.scrollWidth - e.clientWidth))"
            )
            # So does no page: since the header's actions wrap below its title
            # on a phone when they do not fit beside it, no page here scrolls
            # sideways.
            self.assertLessEqual(overflow, 0, route)
        self.assertEqual(self.problems, [])

    def test_the_header_actions_wrap_below_the_title_when_they_do_not_fit_on_a_phone(self):
        # #460, after the Commander's ruling on #536. The shared header keeps its
        # actions on the row of the title, so on a phone 360 px wide either the
        # title was cut short, down to nothing, or the actions ran past the
        # edge of the screen. Now, below 1024 px, the row of a header wraps
        # only when its actions do not fit beside the title: then the actions
        # take a row of their own under the title, right-aligned, and wrap
        # there too when they are wider than the screen. The Usage page has the
        # range picker; a Project's usage page has it beside the Export CSV
        # link. A header with nothing to wrap is as at any other width: one
        # row of 44 px, where a badge stays beside its title. The actions stay
        # on the row of the title when they fit beside it, at 560 and 768 px
        # here on the Usage page. From 1024 px up the header is the library's, with
        # the actions at the right end of its one row, except the range picker
        # where it does not fit beside the title (#538).
        self.scenario()
        measure = """(() => {
            const header = document.querySelector('[data-slot=page-header]');
            const row = header.firstElementChild;
            const rect = (e) => e.getBoundingClientRect();
            const box = row.querySelector('[data-nest-actions]');
            const title = header.querySelector('h1');
            const badge = row.children[1] ?? null;
            const actions = box ? [...box.querySelectorAll('button, a')] : [];
            const hit = (e) => { const r = rect(e); const inside = (x, y) => e.contains(document.elementFromPoint(x, y));
                return r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight
                    && (inside(r.left + 1, r.top + r.height / 2) || inside(r.right - 1, r.top + r.height / 2)); };
            const wide = (e) => e.scrollWidth - e.clientWidth;
            return { title: rect(title), cut: title.scrollWidth - title.clientWidth,
                actions: box ? rect(box) : null, found: actions.filter(hit).length, count: actions.length,
                row: rect(row), header: rect(header), badge: badge ? rect(badge) : null,
                overflow: Math.max(...[document.documentElement, document.getElementById('main')].map(wide)) }; })()"""
        centre = lambda m, box: (box["top"] + box["bottom"]) / 2 - (m["header"]["top"] + 22)

        def on_the_row_of_the_title(m, box):
            # One row of 44 px: the actions and the title are on its middle
            # line, 21.5 px down the 43 px content box above the border (the
            # library's own centring). The actions end at the header's right
            # padding of 20 px.
            self.assertEqual(m["header"]["height"], 44)
            line = lambda r: (r["top"] + r["bottom"]) / 2
            self.assertAlmostEqual(line(m["title"]), m["header"]["top"] + 21.5, delta=0.25)
            self.assertAlmostEqual(centre(m, box), 0, delta=1)
            self.assertAlmostEqual(centre(m, m["title"]), 0, delta=1)
            self.assertAlmostEqual(box["right"], m["header"]["right"] - 20, delta=1)

        for user, route, heading, name in (
            (self.member, "/usage", "GPU usage", "usage"),
            (self.owner, f"/projects/{self.project}/usage", "GPU usage", "project-usage"),
        ):
            page = self.open_as(user)
            self.go(route, heading, page)
            for width in (360, 560, 768, 1280):
                with self.subTest(route=route, width=width):
                    page.set_viewport_size({"width": width, "height": 800})
                    page.wait_for_timeout(100)
                    m = page.evaluate(measure)
                    # Nothing is wider than the screen: not the page, not the
                    # header's row, not the actions. Each action can be reached.
                    self.assertLessEqual(m["overflow"], 0)
                    self.assertLessEqual(m["row"]["right"], width)
                    box = m["actions"]
                    self.assertLessEqual(box["right"], width)
                    self.assertEqual(m["found"], m["count"])
                    if width in (360, 768, 1280):
                        page.screenshot(
                            path=os.path.join(_evidence(), f"header-actions-{name}-{width}.png"),
                            clip={"x": 0, "y": 0, "width": width, "height": 240},
                        )
                    if width == 360:
                        # The actions do not fit beside the title on the phone:
                        # they are on a row of their own below it, the title is
                        # whole (at 1280 px it is cut short, where the actions
                        # stay beside it), and the row is at least 44 px high.
                        self.assertGreaterEqual(box["top"], m["title"]["bottom"] - 1)
                        self.assertLessEqual(m["cut"], 1)
                        self.assertGreaterEqual(m["row"]["height"], 44)
                    elif width == 768 and name == "project-usage":
                        # The actions of a Project's usage page do not fit beside
                        # its crumbs at 768 px: they are below the title, which
                        # is whole.
                        self.assertGreaterEqual(box["top"], m["title"]["bottom"] - 1)
                        self.assertLessEqual(m["cut"], 1)
                    else:
                        on_the_row_of_the_title(m, box)

        # A header with nothing to wrap keeps its row of 44 px on a phone.
        page = self.open_as(self.root)
        self.go("/admin/settings", "Runtime settings", page)
        page.set_viewport_size({"width": 360, "height": 800})
        page.wait_for_timeout(100)
        m = page.evaluate(measure)
        self.assertIsNone(m["actions"])
        self.assertEqual(m["header"]["height"], 44)
        self.assertAlmostEqual(centre(m, m["title"]), 0, delta=1)
        self.assertLessEqual(m["cut"], 1)
        page.screenshot(
            path=os.path.join(_evidence(), "header-actions-admin-settings-360.png"),
            clip={"x": 0, "y": 0, "width": 360, "height": 240},
        )

        # The Members page shows its number of members as a badge beside the
        # title; on a phone it stays on the row of the title.
        page = self.open_as(self.owner)
        self.go(f"/projects/{self.project}", "Members", page)
        page.set_viewport_size({"width": 360, "height": 800})
        page.wait_for_timeout(100)
        m = page.evaluate(measure)
        self.assertIsNone(m["actions"])
        self.assertEqual(m["header"]["height"], 44)
        self.assertGreaterEqual(m["badge"]["left"], m["title"]["right"])
        self.assertAlmostEqual(centre(m, m["badge"]), 0, delta=1)
        self.assertAlmostEqual(centre(m, m["title"]), 0, delta=1)
        self.assertLessEqual(m["badge"]["right"], 360)
        page.screenshot(
            path=os.path.join(_evidence(), "header-actions-members-360.png"),
            clip={"x": 0, "y": 0, "width": 360, "height": 240},
        )

        # The rule holds for every page with actions, not only for the usage pages.
        # On the execution page at 768 px the Refresh button fits beside the crumbs
        # and their state mark only for an execution whose ID is drawn with narrow
        # figures: the title is 134 to 157 px wide over random IDs, and it fits up to
        # about 150 px. Where it does not fit, the actions take a second row and the
        # crumbs are whole; before, the actions stayed on the row of the title and the
        # crumbs were cut short.
        execution = self.submit_as(self.member)
        page = self.open_as(self.owner)
        page.set_viewport_size({"width": 768, "height": 800})
        self.detail(execution, page)
        # A fixed wide title, not the random ID, so this check always needs the wrap
        # rule below 1024 px: without it the title is cut (or the actions leave the row).
        page.evaluate("""() => {
            document.querySelector('[data-slot=page-header] h1').textContent =
                'Execution WWWWWWWWWWWW';
        }""")
        page.wait_for_timeout(100)
        m = page.evaluate(measure)
        self.assertLessEqual(m["overflow"], 0)
        self.assertEqual(m["found"], m["count"])
        self.assertLessEqual(m["actions"]["right"], 768)
        # The state mark stays beside the title.
        self.assertGreaterEqual(m["badge"]["left"], m["title"]["right"])
        self.assertAlmostEqual(centre(m, m["badge"]), centre(m, m["title"]), delta=1)
        if m["actions"]["top"] >= m["title"]["bottom"] - 1:
            # The actions do not fit: they are on the line below the title, which is
            # whole.
            self.assertGreater(m["header"]["height"], 44)
            self.assertLessEqual(m["cut"], 1)
            self.assertAlmostEqual(m["actions"]["right"], m["header"]["right"] - 20, delta=1)
        else:
            # The actions fit: the header is as on any page whose actions fit,
            # with the crumbs whole too (this branch failed on dev when they were cut).
            self.assertLessEqual(m["cut"], 1)
            on_the_row_of_the_title(m, m["actions"])
        page.screenshot(
            path=os.path.join(_evidence(), "header-actions-execution-768.png"),
            clip={"x": 0, "y": 0, "width": 768, "height": 240},
        )

        # On a Platform's page the Refresh button fits beside the title at 768
        # px: the header keeps its one row of 44 px, as before.
        page = self.open_as(self.root)
        page.set_viewport_size({"width": 768, "height": 800})
        self.go("/admin/platforms/nano", "nano", page)
        page.evaluate("document.fonts.ready.then(() => undefined)")
        page.wait_for_timeout(100)
        m = page.evaluate(measure)
        self.assertLessEqual(m["overflow"], 0)
        self.assertEqual(m["found"], m["count"])
        self.assertLessEqual(m["cut"], 1)
        on_the_row_of_the_title(m, m["actions"])
        page.screenshot(
            path=os.path.join(_evidence(), "header-actions-platform-768.png"),
            clip={"x": 0, "y": 0, "width": 768, "height": 240},
        )
        self.assertEqual(self.problems, [])

    def test_custom_dates_are_inside_the_screen_on_a_phone_and_no_usage_page_scrolls(self):
        # With `Custom` picked, the range picker holds two date fields beside its choice
        # of range, 561 px together. Before, on a phone 360 px wide the picker's row
        # was wider than the header's line and the From field started left of the
        # screen. Now the picker wraps: the two dates on one line, the choice below.
        # Below 1024 px the header wraps too when its actions do not fit beside the
        # title: at 768 px with `Custom` picked, the actions used to reach past the
        # edge of the screen and the title was cut to nothing. From 1024 px up the
        # header keeps the row of the title, and only the picker wraps where it does
        # not fit beside the title (#538): at 1024 px on the personal GPU usage page
        # and on a Project's usage page, which both have Export CSV too (#610), the
        # title used to be cut short.
        self.scenario()
        measure = """(() => {
            const header = document.querySelector('[data-slot=page-header]');
            const row = header.firstElementChild;
            const rect = (e) => e.getBoundingClientRect();
            const inside = (r) => r.left >= -0.5 && r.right <= innerWidth + 0.5;
            const picker = row.querySelector('[data-nest-range-picker]');
            const fields = picker ? [...picker.querySelectorAll('input[type=date]')] : [];
            const title = header.querySelector('h1');
            const wide = (e) => e.scrollWidth - e.clientWidth;
            const outside = [...row.querySelectorAll('*')].filter((e) => !inside(rect(e)) && rect(e).width > 0).length;
            return { title: rect(title), cut: title.scrollWidth - title.clientWidth, row: rect(row),
                fields: fields.map(rect), whole: fields.filter((e) => inside(rect(e)) && rect(e).width >= 100).length,
                choice: picker ? rect(picker.lastElementChild) : null,
                outside, overflow: Math.max(...[document.documentElement, document.getElementById('main')].map(wide)) }; })()"""
        for user, route, heading, name in (
            (self.member, "/usage", "GPU usage", "usage"),
            (self.owner, f"/projects/{self.project}/usage", "GPU usage", "project-usage"),
            (self.root, "/admin/usage", "Usage", "admin-usage"),
        ):
            page = self.open_as(user)
            self.go(route, heading, page)
            page.get_by_role("table").first.wait_for()
            for width in (360, 390, 768, 1024):
                page.set_viewport_size({"width": width, "height": 800})
                for choice in ("default", "custom"):
                    with self.subTest(route=route, width=width, choice=choice):
                        # Each width is looked at with the default choice and with
                        # `Custom`, in that order.
                        picked = "Custom" if choice == "custom" else "Last 30 days"
                        page.get_by_role("radio", name=picked, exact=True).click()
                        page.wait_for_timeout(150)
                        if choice == "custom":
                            page.get_by_label("From", exact=True).wait_for()
                        m = page.evaluate(measure)
                        page.screenshot(
                            path=os.path.join(_evidence(), f"range-{name}-{width}-{choice}.png"),
                            clip={"x": 0, "y": 0, "width": width, "height": 260},
                        )
                        # Nothing of the header reaches past the edge of the screen, and
                        # no page scrolls sideways.
                        self.assertEqual(m["outside"], 0)
                        self.assertLessEqual(m["overflow"], 0)
                        if choice == "custom":
                            self.assertEqual(len(m["fields"]), 2)
                            # The title stays whole on every page, at every width.
                            self.assertLessEqual(m["cut"], 1, (name, width))
                        if width == 360 and choice == "custom":
                            # Both date fields are whole and inside the screen, on one
                            # line; the choice of range is on the line below them.
                            self.assertEqual(m["whole"], 2)
                            self.assertAlmostEqual(
                                m["fields"][0]["top"], m["fields"][1]["top"], delta=1
                            )
                            self.assertGreaterEqual(m["fields"][0]["left"], 0)
                            self.assertAlmostEqual(m["fields"][1]["right"], 340, delta=1)
                            self.assertAlmostEqual(
                                m["choice"]["top"] - m["fields"][0]["bottom"], 4, delta=0.5
                            )
                        if width == 1024:
                            line = lambda r: (r["top"] + r["bottom"]) / 2
                            # From 1024 px up the title is centred in the same
                            # 43 px above the border as on the library's header.
                            self.assertAlmostEqual(
                                line(m["title"]), m["row"]["top"] + 21.5, delta=0.25
                            )
                            if choice == "default":
                                # From 1024 px up a header without custom dates is one
                                # row of 44 px; the picker is centred exactly like the
                                # title (not 0.5 px below the library's centring).
                                self.assertEqual(m["row"]["height"], 44)
                                self.assertAlmostEqual(
                                    line(m["choice"]), m["row"]["top"] + 21.5, delta=0.25
                                )
                                continue
                            # From 1024 px up the picker is on the row of the title
                            # where it fits: the header is one row of 44 px. Where it
                            # does not fit, only the picker wraps: the dates stay on
                            # the line of the title, the choice is below them, and the
                            # row is taller by the choice's line. On the personal GPU
                            # usage page the picker does not fit beside its Export CSV
                            # button at 1024 px (#610), and on a Project's usage page
                            # it does not fit beside the crumbs and its Export CSV link.
                            wrapped = m["choice"]["top"] >= m["fields"][0]["bottom"] - 1
                            self.assertEqual(wrapped, name in ("usage", "project-usage"), name)
                            self.assertAlmostEqual(
                                line(m["fields"][0]), m["row"]["top"] + 21.5, delta=0.25
                            )
                            if wrapped:
                                self.assertGreater(m["row"]["height"], 44)
                                self.assertAlmostEqual(
                                    line(m["fields"][0]), line(m["title"]), delta=2
                                )
                                self.assertAlmostEqual(
                                    m["choice"]["top"] - m["fields"][0]["bottom"], 4, delta=0.5
                                )
                            else:
                                self.assertEqual(m["row"]["height"], 44)
                                self.assertAlmostEqual(
                                    m["choice"]["top"], m["fields"][0]["top"], delta=1
                                )
        # The rule texts are exact range complements; the old `max-width: 1023px`
        # and `min-width: 1024px` left the fractional width 1023.33 px between them.
        # Playwright's `set_viewport_size` takes integers, but Chromium launched
        # with a 1.5 device scale factor and a 1023 px window has a CSS viewport
        # 1023.33 px wide (`visualViewport.width`; `innerWidth` rounds it to 1023),
        # where the below-1024 px rule must apply.
        media = page.evaluate("""() => {
            const found = [];
            const visit = (rules) => {
                for (const rule of rules) {
                    if (rule instanceof CSSMediaRule) {
                        found.push(rule.conditionText);
                        visit(rule.cssRules);
                    } else if (rule.cssRules) visit(rule.cssRules);
                }
            };
            for (const sheet of document.styleSheets) {
                try { visit(sheet.cssRules); } catch (error) {}
            }
            return found;
        }""")
        self.assertTrue(any("width < 1024px" in text for text in media), media)
        self.assertTrue(any("width >= 1024px" in text for text in media), media)
        self.assertFalse(
            any("max-width: 1023px" in text or "min-width: 1024px" in text for text in media),
            media,
        )
        browser = self.chromium.browser_type.launch(
            executable_path=os.environ.get("NEST_TEST_CHROMIUM") or None,
            args=["--force-device-scale-factor=1.5", "--window-size=1023,900"],
        )
        self.addCleanup(browser.close)
        context = browser.new_context(no_viewport=True)
        self.addCleanup(context.close)
        context.add_cookies(
            [{"name": INSECURE_SESSION_COOKIE, "value": self.cookie(self.owner), "url": self.base}]
        )
        fractional = context.new_page()
        fractional.set_default_timeout(10_000)
        self.go(f"/projects/{self.project}/usage", "GPU usage", fractional)
        fractional.get_by_role("table").first.wait_for()
        fractional.get_by_role("radio", name="Custom", exact=True).click()
        fractional.get_by_label("From", exact=True).wait_for()
        fractional.wait_for_timeout(150)
        m = fractional.evaluate("""() => {
            const header = document.querySelector('[data-slot=page-header]');
            const row = header.firstElementChild;
            const rect = (e) => e.getBoundingClientRect();
            const box = row.querySelector('[data-nest-actions]');
            const title = header.querySelector('h1');
            const wide = (e) => e.scrollWidth - e.clientWidth;
            return { width: visualViewport.width, innerWidth, row: rect(row),
                title: rect(title), cut: title.scrollWidth - title.clientWidth,
                actions: box ? rect(box) : null,
                overflow: Math.max(...[document.documentElement, document.getElementById('main')].map(wide)) };
        }""")
        self.assertGreater(m["width"], 1023)
        self.assertLess(m["width"], 1024)
        self.assertEqual(m["innerWidth"], 1023)
        # With custom dates the actions do not fit beside the title at 1023.33 px:
        # the below-1024 px rule wraps them below it and leaves the title whole.
        # With either old rule neither matches, so the library keeps one row and
        # cuts the title or puts the actions outside the header.
        self.assertGreaterEqual(m["actions"]["top"], m["title"]["bottom"] - 1)
        self.assertLessEqual(m["cut"], 1)
        self.assertLessEqual(m["row"]["right"], m["width"] + 0.5)
        self.assertGreater(m["row"]["height"], 44)
        self.assertEqual(m["overflow"], 0)
        self.assertEqual(self.problems, [])

    def test_a_member_sees_no_per_member_breakdown(self):
        self.scenario()
        page = self.go(f"/projects/{self.project}/usage", "GPU usage")
        page.get_by_text("Nest-submitted jobs only", exact=False).first.wait_for()
        self.assertTrue(page.get_by_text("14", exact=False).first.is_visible())
        self.assertEqual(page.get_by_role("table", name="GPU-hours by member").count(), 0)
        self.assertEqual(page.get_by_role("link", name="Export CSV").count(), 0)
        self.assertNotIn("owner@example.org", page.content())
        owner = self.open_as(self.owner)
        self.go(f"/projects/{self.project}/usage", "GPU usage", owner)
        table = owner.get_by_role("table", name="GPU-hours by member")
        table.wait_for()
        self.assertIn("owner@example.org", table.inner_text())
        self.shoot("usage-project", owner)
        self.assertEqual(self.problems, [])

    def test_unsettled_work_shows_beside_totals_that_leave_it_out(self):
        # Only the owner's job, its accounting still pending: the member sees the
        # Project's total flagged, with no name; the platform pair shows it too.
        self.ran(self.owner, "cpu=1,gres/gpu=1,mem=1G,node=1", 1, collect=False)
        self.collect()
        page = self.go("/usage", "GPU usage")
        note = page.get_by_text("In these Projects’ totals: 1 attempt isn’t counted", exact=False)
        note.wait_for()
        table = page.get_by_role("table", name="GPU-hours by Project")
        self.assertIn("Not counted", table.inner_text())
        self.assertNotIn("owner@example.org", page.content())
        root = self.open_as(self.root)
        self.go("/admin/usage", "Usage", root)
        pairs = root.get_by_role("table", name="GPU-hours by user and Project")
        pairs.wait_for()
        self.assertIn("Not counted", pairs.inner_text())
        self.assertEqual(self.problems, [])


class UsageAnswerBrowserTests(_ExecutionsBrowserBase, _UsageBase):
    """#460, after the review of #529: the Usage page on a phone 360 px wide when Nest's answer
    can't be read. Each answer Nest does not give is a stand-in in the browser: one that answers
    with the wrong shape, and one that is never answered. The page's own limit of 30 seconds is
    not waited for: the browser's clock is moved forward by it, so the page's own timer ends
    the read as it would after half a minute."""

    MALFORMED = "Nest sent a usage answer this Console can’t read."
    TIMEOUT = "Nest didn’t answer the usage read in time."
    OLD = "These figures are for the range shown before."
    TABLE = "GPU-hours by Project"

    def setUp(self):
        super().setUp()
        # The runs are from the days before this month: `Last 30 days` holds them, `This
        # month` holds nothing, so the figures of the two ranges differ. Both clocks are on
        # a fixed day after them, so the test does not depend on the day it runs; Nest is
        # never asked for a range that lies in the future.
        self.clock_time = datetime(2026, 12, 28, 5, tzinfo=UTC)
        patcher = mock.patch(
            "nest.auth.usage_api.parse_range",
            lambda start, end: parse_range(start, end, now=self.clock_time),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ran_late()
        self.scenario()

    def ran_late(self):
        self.start = datetime(2026, 11, 29, 12, tzinfo=UTC)

    def snapshot(self, name: str, page) -> None:
        page.screenshot(path=os.path.join(_evidence(), f"usage-answer-{name}-360.png"))

    def holds(self, page, asked: list, with_query: bool = False):
        """Stands between the page and Nest for `/api/usage`: notes each read and never answers it.
        With `with_query`, only the reads that ask for a range (a query) go to it. Returns
        what `release` needs to let Nest answer again."""

        def answers_late(route, request):
            asked.append(request.url.removeprefix(self.base))

        match = "**/api/usage"
        if with_query:
            match = lambda url: url.startswith(f"{self.base}/api/usage?")
        page.route(match, answers_late)
        return match

    def release(self, page, match) -> None:
        page.unroute(match)

    def wait_for_reads(self, page, asked: list, count: int) -> None:
        """Waits until the stand-in has been asked `count` times. The browser answers its
        stand-ins only while the test waits on the browser, hence the short waits here."""
        for _ in range(100):
            if len(asked) >= count:
                return
            page.wait_for_timeout(100)
        self.assertEqual(len(asked), count)

    def reads(self) -> int:
        """How many reads of the last 30 days the page made, with or without a stand-in."""
        return len([r for r in self.requests if r.split("?")[0] == "/api/usage"])

    def gpu_hours(self, page) -> str:
        return page.get_by_label("Your GPU-hours", exact=True).inner_text()

    def test_a_malformed_answer_shows_the_error_and_a_retry_reads_the_figures(self):
        page = self.open_as(self.member)
        page.clock.install(time=self.clock_time)
        page.set_viewport_size({"width": 360, "height": 800})
        asked: list[str] = []

        def wrong_shape(route, request):
            asked.append(request.url.removeprefix(self.base))
            # A 200 answer that is JSON but not a usage answer: no figure may be drawn from it.
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"own": {"gpu_hours": "six"}, "projects": "none"}),
            )

        page.route("**/api/usage", wrong_shape)
        self.go("/usage", "GPU usage", page)
        error = page.get_by_role("alert")
        error.wait_for()
        self.assertIn(self.MALFORMED, error.inner_text())
        again = page.get_by_role("button", name="Try again", exact=True)
        self.assertEqual(again.count(), 1)
        self.assertEqual(self.reads(), 1)
        self.assertEqual(page.get_by_role("table").count(), 0)
        self.assertEqual(page.get_by_label("Your GPU-hours", exact=True).count(), 0)
        self.assertEqual(asked, ["/api/usage"])
        self.snapshot("malformed", page)
        # Nest answers rightly from now on: Try again reads the figures and draws the page.
        page.unroute("**/api/usage", wrong_shape)
        again.click()
        page.get_by_role("table", name=self.TABLE).wait_for()
        self.assertEqual(page.get_by_role("alert").count(), 0)
        self.assertEqual(self.gpu_hours(page), "6\nGPU-hours")
        self.assertEqual(page.get_by_role("button", name="Try again", exact=True).count(), 0)
        self.assertEqual(self.reads(), 2)
        self.assertEqual(self.problems, [])

    def test_a_read_that_never_ends_shows_the_error_and_a_retry_reads_the_figures(self):
        page = self.open_as(self.member)
        page.set_viewport_size({"width": 360, "height": 800})
        asked: list[str] = []
        held = self.holds(page, asked)
        page.clock.install(time=self.clock_time)
        # The page is not waited for: its first read is the one never answered.
        page.goto(f"{self.base}/console#/usage")
        self.wait_for_reads(page, asked, 1)
        self.assertEqual(asked, ["/api/usage"])
        self.assertEqual(page.get_by_role("heading", name="GPU usage", level=1).count(), 0)
        self.snapshot("never-ending-before", page)
        # Half a minute passes for the page; its own limit ends the read.
        page.clock.fast_forward(30_000)
        error = page.get_by_role("alert")
        error.wait_for()
        self.assertIn(self.TIMEOUT, error.inner_text())
        self.assertEqual(page.get_by_role("table").count(), 0)
        self.snapshot("never-ending", page)
        self.release(page, held)
        page.get_by_role("button", name="Try again", exact=True).click()
        page.get_by_role("table", name=self.TABLE).wait_for()
        self.assertEqual(page.get_by_role("alert").count(), 0)
        self.assertEqual(self.gpu_hours(page), "6\nGPU-hours")
        self.assertEqual(self.reads(), 2)
        self.assertEqual(self.problems, [])

    def test_the_figures_shown_are_marked_old_while_the_range_picked_is_not_read(self):
        # The page's figures of the last 30 days stay on screen while the range picked
        # is read, and say that they are from the range shown before. When its read
        # never ends, the same figures stay with the error and Try again; a retry
        # reads the range picked and the notices go.
        page = self.open_as(self.member)
        page.clock.install(time=self.clock_time)
        page.set_viewport_size({"width": 360, "height": 800})
        self.go("/usage", "GPU usage", page)
        page.get_by_role("table", name=self.TABLE).wait_for()
        self.assertEqual(self.gpu_hours(page), "6\nGPU-hours")
        self.assertEqual(page.get_by_role("alert").count(), 0)
        self.assertEqual(page.get_by_text(self.OLD, exact=False).count(), 0)
        asked: list[str] = []
        held = self.holds(page, asked, with_query=True)
        page.get_by_role("radio", name="This month").click()
        self.wait_for_reads(page, asked, 1)
        old = page.get_by_text(self.OLD, exact=False)
        old.wait_for()
        self.assertEqual(self.gpu_hours(page), "6\nGPU-hours")
        self.assertEqual(asked, ["/api/usage?from=2026-12-01"])
        self.assertEqual(page.get_by_role("alert").count(), 0)
        self.snapshot("old-pending", page)
        page.clock.fast_forward(30_000)
        error = page.get_by_role("alert")
        error.wait_for()
        self.assertIn("These figures couldn’t be read for that range.", error.inner_text())
        self.assertEqual(self.gpu_hours(page), "6\nGPU-hours")
        self.assertEqual(page.get_by_text(self.OLD, exact=False).count(), 1)
        self.snapshot("old-failed", page)
        self.release(page, held)
        page.get_by_role("button", name="Try again", exact=True).click()
        old.wait_for(state="hidden")
        self.assertEqual(page.get_by_role("alert").count(), 0)
        self.assertEqual(self.gpu_hours(page), "0\nGPU-hours")
        self.assertEqual(page.get_by_text(self.OLD, exact=False).count(), 0)
        # Both reads of that range were made: the one never answered and the retry.
        self.assertEqual(
            [r for r in self.requests if r.startswith("/api/usage?from=2026-12-01")],
            ["/api/usage?from=2026-12-01"] * 2,
        )
        self.assertEqual(self.problems, [])
