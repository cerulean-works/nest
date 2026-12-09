"""The listener's own pages wear the Console's design, from the Console's own build.

The CLI approval and code pages, the sign-in result and error page and the invitation
page (`_frame()` in `nest.auth.web`) link the Console's built stylesheet, whose
`console/src/lib/listener.css` styles their classes from the Console's tokens. The
first tests catch drift without a browser: a class the templates use but the
stylesheet lacks, a page that links another stylesheet, or a built stylesheet whose
tokens differ from `console/src/routes/layout.css`.

The browser tests render each page in Chromium, under its real Content Security
Policy, at desktop and phone widths in light and dark: the Console's tokens and
fonts apply, nothing scrolls sideways, every text meets WCAG AA contrast and the
keyboard reaches every control with a visible focus ring. They need `playwright`
and a Chromium; they are skipped without them unless `NEST_TEST_BROWSER_REQUIRED=1`.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Literal, NoReturn

from nest.auth import console, web
from nest.auth.console import CONSOLE_STYLESHEET, PAGE_CSP, console_asset

try:
    from playwright.sync_api import ConsoleMessage, Request, sync_playwright
    from playwright.sync_api import Error as PlaywrightError
except ImportError:  # pragma: no cover - depends on the environment
    sync_playwright = None

REQUIRED = os.environ.get("NEST_TEST_BROWSER_REQUIRED", "").strip() == "1"

ROOT = Path(__file__).resolve().parents[1]
LAYOUT = ROOT / "console" / "src" / "routes" / "layout.css"
STYLESHEET = console_asset(CONSOLE_STYLESHEET.removeprefix("/console/"))
assert STYLESHEET is not None
CSS = STYLESHEET.content.decode()

# Sanitized sample content, built the way the handlers build theirs.
_CONSOLE_LINK = (
    '<p class="actions-row"><a class="btn secondary" href="/console">Open the Nest Console</a></p>'
)
_RETRY_LINK = (
    '<p class="actions-row"><a class="btn primary" href="/auth/google/login">Sign in again</a></p>'
)
_INVITATION_FORM = (
    '<p class="lead">Review the invitation before you decide.</p>'
    '<form class="stack" method="post" action="/invitations/accept">'
    '<div class="field"><label for="token">Invitation code</label>'
    '<input id="token" class="mono" name="token" autocomplete="off" maxlength="200" required>'
    '<span class="hint">Filled in from your invitation link.</span></div>'
    '<div class="actions-row"><button class="btn primary" type="submit">'
    "Review the invitation</button></div></form>"
)
_INVITATION_REVIEW = (
    '<p class="lead">You are invited to join <strong>Example Project</strong> as '
    "<strong>Member</strong>.</p>"
    '<dl class="facts"><dt>Project</dt><dd>Example Project</dd><dt>Role</dt><dd>Member</dd>'
    "<dt>Expires</dt><dd>2026-12-16T12:00:00+00:00</dd></dl>"
    '<div class="callout"><p>Joining gives you this Project role only.</p></div>'
    '<form class="actions-row" method="post" action="/invitations/accept">'
    '<button class="btn primary" type="submit" name="step" value="accept">Accept</button> '
    '<button class="btn secondary" type="submit" name="step" value="decline">Decline</button>'
    "</form>"
)

PAGES = {
    "approve": (
        web._APPROVE_PAGE.format(
            code="ABCD-EFGH",
            client="nest-cli on example-host",
            scopes="<li>Run your executions</li><li>Read your Projects</li>",
            action="/cli/approve",
            csrf="0" * 64,
        ),
        PAGE_CSP,
    ),
    "code": (
        web._CODE_PAGE.format(message="Enter the code shown by nest login.", action="/cli/approve"),
        PAGE_CSP,
    ),
    "signed-in": (
        web._PAGE.format(title="Signed in", message="You can close this page.", link=_CONSOLE_LINK),
        PAGE_CSP,
    ),
    "error": (
        web._PAGE.format(title="Sign-in failed", message="Try again.", link=_RETRY_LINK),
        PAGE_CSP,
    ),
    "invitation": (
        web._INVITATION_PAGE.format(title="Nest invitation", content=_INVITATION_FORM, done=""),
        web._INVITATION_CSP,
    ),
    "invitation-review": (
        web._INVITATION_PAGE.format(
            title="Join a Nest Project", content=_INVITATION_REVIEW, done=""
        ),
        web._INVITATION_CSP,
    ),
}


def _tokens(block: str) -> dict[str, str]:
    return dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{3,8})\b", block))


def _short(color: str) -> str:
    """`#aabbcc` as the minifier writes it, `#abc`."""
    color = color.lower()
    if len(color) == 7 and color[1::2] == color[2::2]:
        return "#" + color[1::2]
    return color


def layout_tokens() -> tuple[dict[str, str], dict[str, str]]:
    """The Console's light and dark color tokens, from its source stylesheet."""
    text = LAYOUT.read_text(encoding="utf-8")
    light = re.search(r"\n:root \{\n\tcolor-scheme: light;(.*?)\n\}", text, re.DOTALL)
    dark = re.search(r"@variant theme-dark \{(.*?)\n\t\}", text, re.DOTALL)
    assert light and dark
    return _tokens(light.group(1)), _tokens(dark.group(1))


class ListenerPagesShareTheConsoleStylesheet(unittest.TestCase):
    def test_every_page_links_the_console_stylesheet_and_runs_no_inline_style(self):
        self.assertIn(f'<link href="{CONSOLE_STYLESHEET}" rel="stylesheet">', console._INDEX)
        for name, (page, _) in PAGES.items():
            self.assertIn(f'<link rel="stylesheet" href="{CONSOLE_STYLESHEET}">', page, name)
            self.assertEqual(page.count('rel="stylesheet"'), 1, name)
            self.assertNotIn("style=", page, name)
            self.assertNotIn("<style", page, name)
            self.assertIn('class="scheme-auto"', page, name)
            self.assertIn("Nest never asks for your HPC password or one-time code.", page, name)
        # The listener's old stylesheet is gone, so nothing can link a copy that drifts.
        self.assertIsNone(console_asset("console.css"))

    def test_page_csps_change_only_by_the_font_source(self):
        # The policy before #240, plus `font-src 'self'` for the Console's self-hosted fonts:
        # still no script, no inline style and no other origin.
        self.assertEqual(
            PAGE_CSP,
            "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
        )
        script = hashlib.sha256(web._INVITATION_SCRIPT.encode()).digest()
        self.assertEqual(
            web._INVITATION_CSP,
            f"{PAGE_CSP}; script-src 'sha256-{base64.b64encode(script).decode()}'",
        )
        # The invitation script is the one it was, so its hash is too.
        self.assertEqual(
            base64.b64encode(script).decode(),
            "iHxTKV2bHVCpjnrL06qtGyQ/lHv0FaDMh2WcmhB8k+I=",
        )
        self.assertEqual(web._INVITATION_PAGE.count("<script>"), 1)
        self.assertEqual(console._stylesheet(console._INDEX), CONSOLE_STYLESHEET)
        for links in (0, 2):
            index = '<link href="/console/_app/immutable/assets/a.css" rel="stylesheet">' * links
            with self.assertRaises(RuntimeError):
                console._stylesheet(index)

    def test_every_class_the_templates_use_is_in_the_console_stylesheet(self):
        source = Path(web.__file__).read_text(encoding="utf-8")
        used = {
            name
            for value in re.findall(r'class=\\?"([^"\\{}]+)\\?"', source)
            for name in value.split()
        }
        # Every template's class, including the frame's and the handlers' own.
        self.assertTrue({"listener-page", "page-card", "btn", "callout", "facts"} <= used, used)
        missing = sorted(n for n in used if not re.search(rf"\.{re.escape(n)}(?![\w-])", CSS))
        self.assertEqual(missing, [], "classes with no rule in console/src/lib/listener.css")

    def test_built_stylesheet_carries_the_console_tokens(self):
        if not LAYOUT.is_file():  # pragma: no cover - an installed package has no console/
            self.skipTest("console/ sources are not present")
        light, dark = layout_tokens()
        self.assertEqual(light["--nest"], "#8db8e4")
        self.assertEqual(light["--primary"], "#145a9a")
        for tokens in (light, dark):
            self.assertGreater(len(tokens), 30)
            for name, value in tokens.items():
                declared = re.findall(rf"{name}:(#[0-9a-f]+)", CSS.lower())
                self.assertIn(_short(value), {_short(v) for v in declared}, name)
        # The pages follow the operating system's appearance with the same dark tokens.
        auto = re.search(
            r"@media \(prefers-color-scheme:\s*dark\)\s*\{:root\.scheme-auto\{(.*?)\}", CSS
        )
        manual = re.search(r":root\.dark\{(.*?)\}", CSS)
        assert auto and manual
        self.assertEqual(auto.group(1), manual.group(1))


# Runs in the page through the DevTools protocol, which the page's CSP does not govern.
_INSPECT = """
() => {
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 1;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const rgba = (color) => {
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = '#000';
    ctx.fillStyle = color;
    ctx.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
    return [r, g, b, a / 255];
  };
  const over = (top, under) => {
    const a = top[3];
    return [0, 1, 2].map((i) => top[i] * a + under[i] * (1 - a)).concat(1);
  };
  const background = (element) => {
    const chain = [];
    for (let node = element; node; node = node.parentElement) chain.unshift(node);
    let color = [255, 255, 255, 1];
    for (const node of chain) color = over(rgba(getComputedStyle(node).backgroundColor), color);
    return color;
  };
  const luminance = (c) => {
    const [r, g, b] = c.slice(0, 3).map((v) => {
      v /= 255;
      return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const contrast = (a, b) => {
    const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
    return (hi + 0.05) / (lo + 0.05);
  };
  const texts = [];
  for (const el of document.querySelectorAll('h1, p, li, dt, dd, label, span, strong, code, a, button')) {
    if (!el.textContent.trim() || el.closest('[hidden]')) continue;
    const bg = background(el);
    texts.push({
      text: el.textContent.trim().slice(0, 40),
      ratio: contrast(over(rgba(getComputedStyle(el).color), bg), bg),
    });
  }
  const root = getComputedStyle(document.documentElement);
  const card = document.querySelector('.page-card');
  return {
    texts,
    sidebar: rgba(root.getPropertyValue('--sidebar')),
    background: rgba(root.getPropertyValue('--background')),
    body: rgba(getComputedStyle(document.body).backgroundColor),
    card: rgba(getComputedStyle(card).backgroundColor),
    primary: rgba(root.getPropertyValue('--primary')),
    button: (() => {
      const b = document.querySelector('.btn.primary');
      return b ? rgba(getComputedStyle(b).backgroundColor) : null;
    })(),
    font: getComputedStyle(document.querySelector('h1')).fontFamily,
    fontLoaded: document.fonts.check('16px "Host Grotesk Variable"'),
    overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    cardWidth: card.getBoundingClientRect().width,
  };
}
"""

_FOCUSED = """
() => {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const style = getComputedStyle(el);
  return {
    tag: el.tagName.toLowerCase(),
    label: (el.getAttribute('aria-label') || el.textContent || el.name || '').trim(),
    ring: style.boxShadow,
    outline: style.outlineStyle,
  };
}
"""


def _hex(rgb: list[float]) -> str:
    return "#" + "".join(f"{round(v):02x}" for v in rgb[:3])


class _Pages(ThreadingHTTPServer):
    daemon_threads = True


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/console/"):
            asset = console_asset(path.removeprefix("/console/"))
            entry = None if asset is None else (asset.content, asset.content_type, {})
        else:
            page = PAGES.get(path.strip("/"))
            entry = (
                None
                if page is None
                else (
                    page[0].encode(),
                    "text/html; charset=utf-8",
                    {"Content-Security-Policy": page[1]},
                )
            )
        if entry is None:
            self.send_error(404)
            return
        body, kind, headers = entry
        self.send_response(200)
        self.send_header("Content-Type", kind)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


class ListenerPagesInABrowser(unittest.TestCase):
    def unavailable(self, message: str) -> NoReturn:
        if REQUIRED:
            self.fail(f"NEST_TEST_BROWSER_REQUIRED=1 but {message}")
        self.skipTest(message)

    def setUp(self):
        if sync_playwright is None:
            self.unavailable("playwright is not installed")
        server = _Pages(("127.0.0.1", 0), _Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        manager = sync_playwright().start()
        self.addCleanup(manager.stop)
        try:
            self.chromium = manager.chromium.launch(
                executable_path=os.environ.get("NEST_TEST_CHROMIUM") or None
            )
        except PlaywrightError as exc:
            self.unavailable(f"Chromium cannot be launched: {exc}")
        self.addCleanup(self.chromium.close)

    def open(self, scheme: Literal["light", "dark"], width: int, height: int):
        context = self.chromium.new_context(
            viewport={"width": width, "height": height}, color_scheme=scheme
        )
        self.addCleanup(context.close)
        page = context.new_page()
        problems: list[str] = []

        def console_error(message: ConsoleMessage):
            if message.type == "error":
                problems.append(message.text)

        def failed(request: Request):
            # A favicon fetch the next navigation cancels is aborted, not refused.
            if request.failure != "net::ERR_ABORTED":
                problems.append(f"{request.url} {request.failure}")

        page.on("console", console_error)
        page.on("requestfailed", failed)
        return page, problems

    def test_pages_take_the_console_look_in_light_and_dark_at_both_widths(self):
        light, dark = layout_tokens()
        schemes: tuple[tuple[Literal["light", "dark"], dict[str, str]], ...] = (
            ("light", light),
            ("dark", dark),
        )
        for scheme, tokens in schemes:
            for width, height in ((1280, 860), (390, 844)):
                page, problems = self.open(scheme, width, height)
                for name in PAGES:
                    with self.subTest(page=name, scheme=scheme, width=width):
                        response = page.goto(f"{self.base}/{name}")
                        assert response is not None
                        page.evaluate("document.fonts.ready.then(() => true)")
                        seen = page.evaluate(_INSPECT)
                        # The Console's planes: the card on the base plane, as its sign-in card.
                        self.assertEqual(_hex(seen["sidebar"]), tokens["--sidebar"])
                        self.assertEqual(_hex(seen["body"]), tokens["--sidebar"])
                        self.assertEqual(_hex(seen["card"]), tokens["--background"])
                        if seen["button"] is not None:
                            self.assertEqual(_hex(seen["button"]), tokens["--primary"])
                        self.assertIn("Host Grotesk", seen["font"])
                        self.assertTrue(seen["fontLoaded"], "the Console's font did not load")
                        self.assertLessEqual(seen["overflow"], 0, "the page scrolls sideways")
                        self.assertLessEqual(seen["cardWidth"], min(400, width - 32) + 0.5)
                        low = [t for t in seen["texts"] if t["ratio"] < 4.5]
                        self.assertEqual(low, [], "text below WCAG AA contrast")
                        self.assertEqual(problems, [])

    def test_keyboard_reaches_every_control_with_a_visible_focus_ring(self):
        expected = {
            "approve": ["Nest Console", "Approve", "Deny"],
            "code": ["Nest Console", "code", "Continue"],
            "signed-in": ["Nest Console", "Open the Nest Console"],
            "error": ["Nest Console", "Sign in again"],
            "invitation": ["Nest Console", "token", "Review the invitation"],
            "invitation-review": ["Nest Console", "Accept", "Decline"],
        }
        for scheme in ("light", "dark"):
            page, problems = self.open(scheme, 390, 844)
            for name, labels in expected.items():
                with self.subTest(page=name, scheme=scheme):
                    page.goto(f"{self.base}/{name}")
                    reached = []
                    for _ in labels:
                        page.keyboard.press("Tab")
                        focused = page.evaluate(_FOCUSED)
                        assert focused is not None
                        self.assertNotEqual(focused["ring"], "none", focused)
                        reached.append(focused["label"])
                    self.assertEqual(reached, labels)
            self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
