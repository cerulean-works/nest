"""The auth listener's own pages share the Console's design tokens (issue #240).

`web._frame()` pages (CLI sign-in approval and code entry, sign-in results and errors,
invitations) are styled by `console_assets/pages/pages.css`, which `pnpm build` makes
from `console/src/lib/tokens.css`, the Console's own token file. CI rebuilds both
outputs and fails on a stale copy; these tests fail if either committed stylesheet stops
carrying every Console token at its value, light and dark. `test_cli_login_browser`
checks the rendered pages in Chromium.
"""

import re
import unittest
from importlib.resources import files

from page_look import TOKENS, console_tokens

from nest.auth import web
from nest.auth.console import CONSOLE_ASSETS, PAGE_CSP

ASSETS = files("nest.auth").joinpath("console_assets")
PAGES = ASSETS.joinpath("pages")


def _normalize(value: str) -> str:
    """A token value as a minifier may write it: `#ffffff` as `#fff`, `0.5rem` as `.5rem`."""
    value = value.strip().lower()
    short = re.fullmatch(r"#([0-9a-f])([0-9a-f])([0-9a-f])", value)
    if short:
        value = "#" + "".join(c * 2 for c in short.groups())
    return re.sub(r"(?<![\d.])0\.", ".", value)


def _declarations(block: str) -> dict[str, str]:
    return {name: _normalize(value) for name, value in re.findall(r"(--[\w-]+):([^;]*)", block)}


def _built_tokens(css: str, light: str, dark: str) -> dict[str, dict[str, str]]:
    found = {
        "light": [_declarations(m) for m in re.findall(light, css)],
        "dark": [_declarations(m) for m in re.findall(dark, css)],
    }
    return {
        scheme: {k: v for blocks in found[scheme] for k, v in blocks.items()}
        for scheme in ("light", "dark")
    }


# The Controller container's smoke run has the tests but not the Console's source tree; the
# test shards and the Console job, which have both, check the tokens.
@unittest.skipUnless(TOKENS.is_file(), "requires the Console source (console/src/lib/tokens.css)")
class SharedTokenTests(unittest.TestCase):
    def assert_carries_tokens(self, built: dict[str, dict[str, str]], what: str) -> None:
        for scheme, tokens in console_tokens().items():
            self.assertTrue(tokens, scheme)
            for name, value in tokens.items():
                self.assertEqual(
                    built[scheme].get(name),
                    _normalize(value),
                    f"{what} ({scheme}) {name}: rebuild with 'pnpm run build' in console/",
                )

    def test_pages_stylesheet_carries_every_console_token(self):
        css = PAGES.joinpath("pages.css").read_text(encoding="utf-8")
        built = _built_tokens(
            css,
            # Light: a top-level `:root` block; dark: the same, under the system appearance.
            r"(?<![{\w]):root\{([^{}]*color-scheme:light[^{}]*)\}",
            r"@media \(prefers-color-scheme:dark\)\{:root\{([^{}]*)\}\}",
        )
        self.assert_carries_tokens(built, "pages/pages.css")
        # No class-based dark block left: these pages can't set a class.
        self.assertNotIn(".dark{", css)

    def test_console_bundle_carries_the_same_tokens(self):
        built = ASSETS.joinpath("app", "_app", "immutable", "assets")
        bundles = [f for f in built.iterdir() if f.name.endswith(".css")]
        self.assertEqual(len(bundles), 1, [f.name for f in bundles])
        css = bundles[0].read_text(encoding="utf-8")
        self.assert_carries_tokens(
            _built_tokens(
                css,
                r"(?<![{\w]):root\{([^{}]*color-scheme:light[^{}]*)\}",
                r"\.dark\{([^{}]*)\}",
            ),
            "the Console bundle",
        )


class PagesStylesheetTests(unittest.TestCase):
    def test_the_stylesheet_loads_only_its_own_fonts(self):
        css = PAGES.joinpath("pages.css").read_text(encoding="utf-8")
        urls = re.findall(r"url\(([^)]*)\)", css)
        self.assertTrue(urls)
        for url in urls:
            # Relative to /console/pages/, and served: no other origin, no data: URL.
            self.assertRegex(url, r"^\./[\w-]+\.woff2$")
            self.assertIn("pages/" + url[2:], CONSOLE_ASSETS)
        self.assertNotIn("@import", css)
        # Every file of pages/ is served, and nothing else is in it.
        on_disk = {"pages/" + f.name for f in PAGES.iterdir()}
        self.assertEqual(on_disk, {name for name in CONSOLE_ASSETS if name.startswith("pages/")})

    def test_pages_link_the_built_stylesheet_and_run_no_script(self):
        for template in (web._PAGE, web._APPROVE_PAGE, web._CODE_PAGE):
            self.assertIn('<link rel="stylesheet" href="/console/pages/pages.css">', template)
            self.assertNotIn("<script", template)
            self.assertNotIn("style=", template)
            self.assertIn("Nest never asks for your HPC password or one-time code.", template)
        self.assertIn("/console/pages/pages.css", web._INVITATION_PAGE)
        # The one CSP change: the stylesheet's same-origin font. Still no script and no
        # inline style.
        self.assertIn("font-src 'self'", PAGE_CSP)
        self.assertNotIn("script-src", PAGE_CSP)
        self.assertNotIn("unsafe-inline", PAGE_CSP)


if __name__ == "__main__":
    unittest.main()
