"""Every Console page in Traditional Chinese (#466), in a real browser against fake data.

Each page is opened in zh-TW as the Project's Owner or a platform administrator, checked
for English words outside code and fixture names, for sideways scrolling at desktop,
laptop and mobile widths, and photographed (`NEST_TEST_EVIDENCE_DIR`).
"""

import re

from test_console_executions import _ExecutionsBrowserBase
from test_console_usage import _UsageBase

from nest.auth.console import LOCALE_COOKIE

TOKENS = re.compile(r"[^\s\u3000-\u303f\uff00-\uffef（），。：；「」、…·]+")
"""A run of text between spaces and Chinese punctuation."""

WORD = re.compile(r"[A-Za-z][A-Za-z'’]*[A-Za-z]")
"""A Latin word in a token."""

CODE = re.compile(r"[_./:@#=$<>{}\[\]0-9]|^[0-9a-f-]+$|^[A-Z]{2,}$")
"""A token that is code, an address, a number, an ID or a constant (`COMPLETED`)."""


def english(text: str) -> list[str]:
    """The Latin words in `text` that aren't code or kept as written."""
    found = set()
    for token in TOKENS.findall(text):
        token = token.strip("()（）\"'“”‘’!?,;")
        if not token or CODE.search(token):
            continue
        found.update(w for w in WORD.findall(token) if w not in KEPT)
    return sorted(found)


KEPT = {
    # Names and technical terms that stay as written (console/messages/i18n-files.json).
    *[
        "Nest",
        "Slurm",
        "GPU",
        "GPUs",
        "CPU",
        "CPUs",
        "HPC",
        "SDK",
        "CLI",
        "CI",
        "ID",
        "IDs",
        "API",
        "Python",
        "Google",
        "GitHub",
    ],
    *["MiB", "KiB", "GiB", "TiB", "Provider", "Controller", "Worker", "worker", "English"],
    # Tools and formats named as they are: the uv tool, Slurm's QoS, OIDC, CSV, UTC.
    *[
        "uv",
        "QoS",
        "OIDC",
        "CSV",
        "UTC",
        "Actions",
        "pickle",
        "sbatch",
        "scancel",
        "stdout",
        "stderr",
    ],
    # Domain literals kept as written in hints: the Tailnet term and the main branch ref.
    *["Tailnet", "main"],
    # The fixture's own data: names, addresses, Platforms, GPU types.
    *[
        "alpha",
        "beta",
        "owner",
        "member",
        "admin",
        "viewer",
        "root",
        "nano",
        "Nano",
        "example",
        "org",
        "a100",
        "h100",
    ],
}
"""Words that may appear in a zh-TW page."""

DATA = (
    # The fixtures' names, reasons and accounts, and a docs section named as it is titled.
    "test Project",
    "test platform admin",
    "registry admission tests",
    "Email delivery",
    "ops-test",
    *["dev", "out", "proj", "spare", "ops"],
)
"""Fixture text taken out before the check."""

# Text that isn't the Console's own words: code, keys, the fake data, and the library's
# labels that stay English for now (see console.md, "Console languages").
TEXT = """
() => {
  const skip = 'code, pre, kbd, samp, script, style, [data-sonner-toaster], [aria-hidden="true"]';
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const out = [];
  while (walker.nextNode()) {
    const node = walker.currentNode;
    const el = node.parentElement;
    if (!el || el.closest(skip)) continue;
    const style = getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') continue;
    if (node.textContent.trim()) out.push(node.textContent);
  }
  return out.join('\\n');
}
"""


class ChinesePagesBrowserTests(_ExecutionsBrowserBase, _UsageBase):
    def open_chinese(self, user_id):
        page = self.open_as(user_id)
        page.context.add_cookies([{"name": LOCALE_COOKIE, "value": "zh-TW", "url": self.base}])
        return page

    def visit(self, page, route: str, name: str) -> str:
        page.goto(f"{self.base}/console#{route}")
        page.locator("main h1").first.wait_for()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self.assertEqual(page.evaluate("document.documentElement.lang"), "zh-TW", route)
        text = page.evaluate(TEXT)
        shown = text
        for phrase in DATA:
            shown = re.sub(rf"(?<![A-Za-z]){re.escape(phrase)}(?![A-Za-z])", " ", shown)
        left = english(shown)
        where = [text[max(0, text.find(w) - 30) : text.find(w) + 30] for w in left]
        self.assertEqual(left, [], f"{route} shows English: {where}")
        self.shoot(f"i18n-zh-TW-{name}", page)
        return text

    def test_every_page_reads_in_chinese(self):
        self.scenario()
        execution_id = self.submit_as(self.member)
        owner = self.open_chinese(self.owner)
        p = self.project
        for route, name in (
            ("/", "home"),
            ("/connect", "connect"),
            ("/invitations", "invitations"),
            ("/projects", "projects"),
            (f"/projects/{p}", "project"),
            (f"/projects/{p}/executions", "executions-list"),
            (f"/projects/{p}/executions/{execution_id}", "executions-detail"),
            (f"/projects/{p}/invitations", "project-invitations"),
            (f"/projects/{p}/usage", "project-usage"),
            (f"/projects/{p}/limits", "project-limits"),
            (f"/projects/{p}/activity", "project-activity"),
            (f"/projects/{p}/ci-access", "project-ci-access"),
            ("/usage", "usage"),
            ("/account/api-tokens", "api-tokens"),
        ):
            with self.subTest(route=route):
                self.visit(owner, route, name)
        root = self.open_chinese(self.root)
        for route, name in (
            ("/admin", "admin"),
            ("/projects/new", "admin-new-project"),
            (f"/admin/projects/{p}", "admin-project"),
            ("/admin/users", "admin-users"),
            (f"/admin/users/{self.owner}", "admin-user"),
            ("/admin/usage", "admin-usage"),
            ("/admin/limits", "admin-limits"),
            ("/admin/ci-access", "admin-ci-access"),
            ("/admin/api-tokens", "admin-api-tokens"),
            ("/admin/email", "admin-email"),
            ("/admin/settings", "admin-settings"),
        ):
            with self.subTest(route=route):
                self.visit(root, route, name)
        self.assertEqual(self.problems, [])
