"""The run page on a Platform whose compute nodes have no network (#435): how far the
download of its packages is, and the notice that its environment can't be built again.

In Chromium against the real auth listener. The runs, the shared download and who may see
the names are real; answers are edited only for what a server doesn't send today.
"""

import json
import re
from typing import ClassVar

from test_console_executions import _ExecutionsBrowserBase
from test_package_runs import WHEEL, _StoreBase
from test_rebuild_notice import NAMES, _NoticeBase

from nest.auth.console import LOCALE_COOKIE
from nest.proto import execution_pb2
from nest.wheel_selection import Refusal

LONG = "averylongpackagename" * 9  # Without a place to break it.
MANY = [LONG, *(f"package-{n:02}" for n in range(1, 35))]
START = "This environment works, but it can’t be rebuilt on this Platform: "
UNREAD = f"{START[:-2]}. The details couldn’t be read."
SHOW_ALL = "Show all names"
WHO = " Only the run’s submitter and the Project’s Owners and Admins can see their names."


class _PackagesBase(_ExecutionsBrowserBase):
    def in_language(self, user, language: str, theme: str = "light"):
        page = self.open_as(user)
        page.context.add_cookies(
            [
                {"name": LOCALE_COOKIE, "value": language, "url": self.base},
                {"name": "nest-theme", "value": theme, "url": self.base},
            ]
        )
        return page

    def run_page(self, execution_id, page=None, language: str = "en", project=None):
        title = {"en": "Execution", "zh-TW": "執行"}[language]
        return self.go(
            f"/projects/{project or self.project}/executions/{execution_id}",
            f"{title} {execution_id[:12]}",
            page,
        )

    def answered(self, page) -> list[dict]:
        """The run's answers that reach `page` from now on, as the server sends them."""
        answers: list[dict] = []
        run = re.compile(r"/api/projects/[^/]+/executions/[0-9a-f]{32}$")
        page.on(
            "requestfinished",
            lambda r: answers.append(r.response().json()) if run.search(r.url) else None,
        )
        return answers

    def edit(self, page, change) -> None:
        """The server's answers about one run reach `page` as `change` leaves them."""

        def answer(route):
            response = route.fetch()
            body = response.json()
            change(body)
            route.fulfill(response=response, json=body)

        page.route(re.compile(r"/api/projects/[^/]+/executions/[0-9a-f]{32}$"), answer)


class NoticeTests(_PackagesBase, _NoticeBase):
    def unbuildable(self, names=NAMES) -> str:
        execution_id = self.submit_as(self.member)
        self.refuse(execution_id, tuple(Refusal(name, "1.0", "no_wheel") for name in names))
        self.store()
        return execution_id

    def test_who_may_read_the_output_sees_the_names_and_others_their_number(self):
        execution_id = self.unbuildable()
        # Every key, always: the page takes a notice without one for malformed.
        for user, names in ((self.member, list(NAMES)), (self.viewer, None)):
            sent = self.ok("GET", self.path(execution_id), user)["attempts"][-1]["rebuild_notice"]
            environment = sent["environment_id"]
            self.assertEqual(sent, {"environment_id": environment, "packages": 2, "names": names})
        for user in (self.member, self.owner, self.admin):
            with self.subTest(user=user):
                page = self.run_page(execution_id, self.open_as(user))
                notice = page.get_by_test_id("rebuild-notice")
                notice.wait_for()
                self.assertEqual(
                    notice.inner_text(), f"{START}{', '.join(NAMES)} have no usable wheel."
                )
                # A notice about a run that succeeded, not an error.
                self.assertIn("Succeeded", page.get_by_label("Execution summary").inner_text())
                self.assertEqual(page.locator("[role=alert]").count(), 0)
                self.assertEqual(
                    page.locator("#main").get_by_role("button", name=SHOW_ALL).count(), 0
                )
        answers = []
        page = self.open_as(self.viewer)
        page.on("response", lambda r: answers.append(r) if "/api/" in r.url else None)
        self.run_page(execution_id, page)
        notice = page.get_by_test_id("rebuild-notice")
        notice.wait_for()
        self.assertEqual(notice.inner_text(), f"{START}2 packages have no usable wheel.{WHO}")
        self.assertNotIn("canary", page.content())
        self.assertTrue(answers)
        for answer in answers:
            self.assertNotIn("canary", answer.text())
        page = self.in_language(self.viewer, "zh-TW")
        self.run_page(execution_id, page, "zh-TW")
        self.assertEqual(
            page.get_by_test_id("rebuild-notice").inner_text(),
            "這個環境可以正常使用，但無法在這個平台上重新建置：有 2 個套件沒有可用的 wheel。"
            "只有這次執行的提交者，以及專案的擁有者和管理員看得到套件名稱。",
        )
        self.assertNotIn("canary", page.content())
        self.assertEqual(self.problems, [])

    def test_a_long_list_opens_and_closes_from_the_keyboard(self):
        execution_id = self.unbuildable(MANY)
        page = self.run_page(execution_id)
        page.set_viewport_size({"width": 390, "height": 900})
        notice = page.get_by_test_id("rebuild-notice")
        notice.wait_for()
        shown = sorted(MANY)
        self.assertEqual(
            notice.inner_text(),
            f"{START}{', '.join(shown[:5])} and 30 more have no usable wheel.",
        )
        self.assertNotIn(shown[5], page.content())
        # The long name wraps: nothing of it is cut off.
        fits = "(e) => e.scrollWidth <= e.clientWidth"
        self.assertTrue(notice.evaluate(fits))
        button = page.get_by_role("button", name=SHOW_ALL, expanded=False)
        self.assertEqual(button.get_attribute("aria-controls"), notice.get_attribute("id"))
        button.focus()
        page.keyboard.press("Enter")
        fewer = page.get_by_role("button", name="Show fewer", expanded=True)
        fewer.wait_for()
        self.assertEqual(notice.inner_text(), f"{START}{', '.join(shown)} have no usable wheel.")
        # A refresh, as every 10 seconds for a live run, leaves the list and the focus alone.
        with page.expect_response(re.compile(rf"/executions/{execution_id}$")):
            page.evaluate(
                "[...document.querySelectorAll('button')]"
                ".find((b) => b.textContent.trim() === 'Refresh').click()"
            )
        page.wait_for_timeout(200)
        self.assertTrue(fewer.evaluate("(b) => b === document.activeElement"))
        self.shoot("packages-notice-all", page)  # Fails if anything scrolls sideways.
        page.keyboard.press("Space")
        page.get_by_role("button", name=SHOW_ALL, expanded=False).wait_for()
        self.assertNotIn(shown[5], notice.inner_text())
        # The same button, which keeps the focus.
        self.assertTrue(
            page.get_by_role("button", name=SHOW_ALL).evaluate(
                "(b) => b === document.activeElement"
            )
        )
        self.assertEqual(self.problems, [])

    def test_a_name_is_text_whatever_the_server_says(self):
        execution_id = self.unbuildable()
        xss = "<img src=x onerror=alert(1)><b>bold</b>"

        def change(body):
            body["attempts"][-1]["rebuild_notice"]["names"] = [xss, "demo"]

        self.edit(self.page, change)
        self.run_page(execution_id)
        notice = self.page.get_by_test_id("rebuild-notice")
        notice.wait_for()
        self.assertIn(f"{xss}, demo have", notice.inner_text())
        self.assertEqual(notice.locator("img, b").count(), 0)
        self.assertEqual(self.problems, [])

    def test_names_the_server_left_out_stay_a_number(self):
        names = [f"package-{n}" for n in range(6)]
        execution_id = self.unbuildable(names)

        def change(body):
            body["attempts"][-1]["rebuild_notice"]["packages"] = 8

        self.edit(self.page, change)
        self.run_page(execution_id)
        notice = self.page.get_by_test_id("rebuild-notice")
        notice.wait_for()
        self.assertEqual(
            notice.inner_text(), f"{START}{', '.join(names[:5])} and 3 more have no usable wheel."
        )
        self.page.get_by_role("button", name=SHOW_ALL, expanded=False).click()
        self.page.get_by_role("button", name="Show fewer", expanded=True).wait_for()
        self.assertEqual(
            notice.inner_text(), f"{START}{', '.join(names)} and 2 more have no usable wheel."
        )
        self.assertEqual(self.problems, [])

    def test_a_notice_of_another_shape_leaves_the_page_working(self):
        execution_id = self.unbuildable()
        kept = {"environment_id": "e" * 64, "packages": 2, "names": list(NAMES)}
        for value in ({**kept, "names": "demo-package"}, {**kept, "packages": "2"}, "demo"):
            with self.subTest(value=value):
                page = self.open_as(self.member)

                def change(body, value=value):
                    body["attempts"][-1]["rebuild_notice"] = value

                self.edit(page, change)
                self.run_page(execution_id, page)
                notice = page.get_by_test_id("rebuild-notice")
                notice.wait_for()
                self.assertEqual(notice.inner_text(), UNREAD)
                more = page.locator("#main").get_by_role("button", name=SHOW_ALL)
                self.assertEqual(more.count(), 0)
                self.assertIn("Succeeded", page.get_by_label("Execution summary").inner_text())
                # A refresh reads the run and its log again, through the same check.
                with page.expect_response(re.compile(rf"/executions/{execution_id}/logs")) as log:
                    page.get_by_role("button", name="Refresh", exact=True).first.click()
                self.assertEqual(log.value.status, 200)
                self.assertEqual(notice.inner_text(), UNREAD)
                page.unroute_all(behavior="wait")
                page.context.close()
        self.assertEqual(self.problems, [])

    def test_five_names_need_no_button(self):
        execution_id = self.unbuildable(MANY[:5])
        self.run_page(execution_id)
        notice = self.page.get_by_test_id("rebuild-notice")
        notice.wait_for()
        self.assertIn(f"{', '.join(sorted(MANY[:5]))} have", notice.inner_text())
        self.assertEqual(self.page.locator("#main").get_by_role("button", name=SHOW_ALL).count(), 0)
        self.assertEqual(self.problems, [])

    def test_withheld_names_have_no_button(self):
        page = self.run_page(self.unbuildable(MANY), self.open_as(self.viewer))
        notice = page.get_by_test_id("rebuild-notice")
        notice.wait_for()
        self.assertEqual(notice.inner_text(), f"{START}35 packages have no usable wheel.{WHO}")
        self.assertEqual(page.get_by_role("button", name=SHOW_ALL).count(), 0)
        self.assertEqual(self.problems, [])

    def test_only_the_latest_attempt_counts_and_an_older_server_shows_nothing(self):
        execution_id = self.unbuildable()

        def another_attempt(body):
            [first] = body["attempts"]
            body["attempts"].append({**first, "attempt": 2, "rebuild_notice": None})

        def older_server(body):
            for row in (body["execution"], *body["attempts"]):
                row.pop("package_download")
                row.pop("rebuild_notice", None)

        for change in (another_attempt, older_server):
            with self.subTest(change.__name__):
                page = self.open_as(self.member)
                self.edit(page, change)
                self.run_page(execution_id, page)
                page.get_by_label("Execution summary").wait_for()
                self.assertEqual(page.get_by_test_id("rebuild-notice").count(), 0)
                # The log's own link, which comes with the log, and nothing about packages.
                page.get_by_role("link", name="Download output").wait_for()
                self.assertEqual(page.get_by_text("ownload").count(), 1)
                self.assertNotIn("rebuilt", page.locator("#main").inner_text())
        self.assertEqual(self.problems, [])

    def photograph(self, name: str, user, execution_id: str) -> None:
        for language in ("en", "zh-TW"):
            for theme in ("light", "dark"):
                with self.subTest(language=language, theme=theme):
                    page = self.in_language(user, language, theme)
                    self.run_page(execution_id, page, language)
                    page.get_by_test_id("rebuild-notice").wait_for()
                    self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), theme)
                    self.shoot(f"packages-{name}-{language}-{theme}", page)
        self.assertEqual(self.problems, [])

    def test_a_short_notice_is_photographed_in_each_language_and_theme(self):
        execution_id = self.unbuildable()
        self.photograph("names", self.member, execution_id)
        self.photograph("withheld", self.viewer, execution_id)

    def test_a_long_notice_is_photographed_in_each_language_and_theme(self):
        self.photograph("many", self.member, self.unbuildable(MANY))


class ProgressTests(_PackagesBase, _StoreBase):
    __test__ = True

    WORDS: ClassVar[dict[str, tuple[str, str]]] = {
        "en": ("Downloading packages", "0 kB of {}"),
        "zh-TW": ("下載套件中", "已下載 0 kB，共 {}"),
    }

    def test_a_waiting_run_shows_its_progress_and_nothing_about_the_leader(self):
        self.hold_download()
        call = self.blocking()
        self.downloading()
        waits = self.detached(token=self.token_outsider, project=self.other)
        self.waiting(2)
        metadata = self.metadata(self.token_outsider, self.other)
        ref = execution_pb2.ExecutionRef(execution_id=waits)
        self.until(
            lambda: (
                self.stub.GetExecution(ref, metadata=metadata).package_download.phase
                == "downloading"
            )
        )
        [leader] = self.sql(
            "SELECT execution_id, project_id, owner_user_id FROM executions "
            "WHERE execution_id <> %s",
            waits,
        )
        assert WHEEL.size is not None
        size = f"{WHEEL.size // 1000} kB"
        pages = {}
        for language, (stage, progress) in self.WORDS.items():
            page = pages[language] = self.in_language(self.outsider, language)
            answers = self.answered(page)
            self.run_page(waits, page, language, self.other)
            shown = page.get_by_test_id("run-stage")
            shown.wait_for()
            self.assertEqual(shown.inner_text(), f"· {stage} · {progress.format(size)}")
            # Every key, always: the page takes a download without one for malformed.
            sent = {"phase": "downloading", "files": 1, "files_done": 0}
            sent |= {"bytes": WHEEL.size, "bytes_done": 0}
            for row in (answers[0]["execution"], *answers[0]["attempts"]):
                self.assertEqual(row["package_download"], sent)
            # In the state's row and in the timeline.
            self.assertEqual(page.locator("#main").inner_text().count(stage), 2)
            for secret in (*leader.values(), self.store_path):
                self.assertNotIn(str(secret), page.content())
        # Let go, the run ends, and the page that polls it says so by itself.
        self.curl_gate.touch()
        self.assertEqual(self.value(call), 42)
        page = pages["en"]
        page.get_by_test_id("run-stage").wait_for(state="detached", timeout=40_000)
        self.assertNotIn("Downloading packages", page.locator("#main").inner_text())
        self.assertEqual(self.problems, [])

    def test_a_run_whose_answer_has_another_shape_can_still_be_cancelled(self):
        self.hold_download()
        execution_id = self.detached()
        self.downloading()

        def change(body):
            body["execution"]["package_download"] = {"phase": "downloading", "files": "148"}
            for row in body["attempts"]:
                row["package_download"] = []
                row["rebuild_notice"] = {"packages": 2, "names": "demo"}

        self.edit(self.page, change)
        page = self.run_page(execution_id)
        shown = page.get_by_test_id("run-stage")
        shown.wait_for()
        self.assertEqual(shown.inner_text(), "· Preparing packages")
        self.assertIn("Preparing packages", page.get_by_label("Attempt 1 timeline").inner_text())
        self.assertEqual(page.get_by_test_id("rebuild-notice").inner_text(), UNREAD)
        page.get_by_role("button", name="Cancel run").click()
        dialog = page.get_by_role("dialog").or_(page.get_by_role("alertdialog"))
        dialog.get_by_role("button", name="Cancel run").click()
        self.ended(execution_id, "CANCELLED")
        self.curl_gate.touch()
        shown.wait_for(state="detached", timeout=40_000)
        self.assertIn("Cancelled", page.get_by_label("Execution summary").inner_text())
        self.assertEqual(self.problems, [])

    def test_each_phase_is_photographed(self):
        self.hold_download()
        execution_id = self.detached()
        self.downloading()
        self.until(lambda: self.get(execution_id).package_download.phase == "downloading")
        known = {
            "phase": "downloading",
            "files": 148,
            "files_done": 41,
            "bytes": 3_140_000_000,
            "bytes_done": 812_400_000,
        }
        phases = {
            "waiting": {**known, "phase": "waiting", "files": None, "bytes": None},
            "downloading": known,
            "files": {**known, "bytes": None},
            "checking": {**known, "phase": "checking"},
        }
        said = {
            "waiting": "Waiting to download packages",
            "downloading": "Downloading packages · 812 MB of 3.1 GB",
            "files": "Downloading packages · 41 of 148 files",
            "checking": "Checking the downloaded files",
        }
        for language in self.WORDS:
            for theme in ("light", "dark"):
                for phase, download in phases.items():
                    with self.subTest(language=language, theme=theme, phase=phase):
                        page = self.in_language(self.member, language, theme)
                        text = json.dumps(download)

                        def change(body, text=text):
                            for row in (body["execution"], *body["attempts"]):
                                row["package_download"] = json.loads(text)

                        self.edit(page, change)
                        self.run_page(execution_id, page, language)
                        shown = page.get_by_test_id("run-stage")
                        shown.wait_for()
                        if language == "en":
                            self.assertEqual(shown.inner_text(), f"· {said[phase]}")
                            timeline = page.get_by_label("Attempt 1 timeline").inner_text()
                            self.assertIn(said[phase].split(" · ")[0], timeline)
                        if phase == "downloading" or (language, theme) == ("en", "light"):
                            self.shoot(f"packages-{phase}-{language}-{theme}", page)
                        # The page polls: its last edited answer ends before it goes away.
                        page.unroute_all(behavior="wait")
                        page.context.close()
        self.curl_gate.touch()
        self.ended(execution_id)
        self.assertEqual(self.problems, [])
