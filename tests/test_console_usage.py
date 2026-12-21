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
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta

from test_console_executions import _ConsoleExecutionsBase, _ExecutionsBrowserBase
from test_registry_admission import browser

from nest.authz import AdminService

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
                # The member's run whose accounting is still pending.
                ("member", "member@example.org", "", ""),
                ("member", "member@example.org", "a100", "6.0"),
                ("owner", "owner@example.org", "h100", "8.0"),
            ],
        )
        left_out = [r for r in rows if not r["gpu_type"]]
        self.assertEqual(
            [(r["uncounted_pending"], r["uncounted_running"]) for r in left_out], [("1", "0")]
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
            [("member", "", "", "1"), ("member", "a100", "6.0", ""), ("owner", "h100", "8.0", "")],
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
    def csv_rows(self, user, path):
        status, _, body = self.raw("GET", path, user)
        self.assertEqual(status, 200, body)
        return list(csv.DictReader(io.StringIO(body.decode())))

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
                self.assertEqual(
                    sorted((r["gpu_type"], r["gpu_hours"], r["attempts"]) for r in rows),
                    [("a100", "1.0", "1"), ("h100", "1.0", "1")],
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
