"""The Console's languages (#466): one setting, every language by default.

`NEST_CONSOLE_LANGUAGES` offers Traditional Chinese next to English unless it is set to
`en`, which renders every page in English whatever the browser asks for, with no
choice in the Console. When offered, the page's language is the one chosen before
(a cookie, also kept in the User's profile through `/api/account/locale`), else the
browser's `Accept-Language`, else English.
"""

import json
import unittest
from pathlib import Path
from typing import ClassVar

from fake_oidc import CLIENT_ID, CLIENT_SECRET
from test_console import _ConsoleBase

from nest import config, config_file
from nest.auth.console import LOCALE_COOKIE, console_locale, console_page
from nest.config import CONSOLE_LOCALES, ConfigError, load_controller_config

ROOT = Path(__file__).resolve().parents[1]
BOTH = ("en", "zh-TW")


class ConsoleLocaleTests(unittest.TestCase):
    def test_english_alone_ignores_the_cookie_and_the_browser(self):
        for cookie, accept in (("zh-TW", None), (None, "zh-TW"), ("zh-TW", "zh-TW,zh;q=0.9")):
            self.assertEqual(console_locale(("en",), cookie=cookie, accept_language=accept), "en")

    def test_a_chosen_language_comes_first(self):
        self.assertEqual(console_locale(BOTH, cookie="zh-TW", accept_language="en"), "zh-TW")
        self.assertEqual(console_locale(BOTH, cookie="en", accept_language="zh-TW"), "en")
        # A cookie naming a language not offered is ignored.
        self.assertEqual(console_locale(BOTH, cookie="fr", accept_language="zh-TW"), "zh-TW")

    def test_the_browsers_first_acceptable_language(self):
        cases = {
            "zh-TW,zh;q=0.9,en;q=0.8": "zh-TW",
            "zh-Hant-TW": "zh-TW",
            "zh-HK": "zh-TW",
            "en-GB,zh-TW;q=0.5": "en",
            "fr;q=1, zh-tw;q=0.4": "zh-TW",
            "en;q=0.2, zh-TW;q=0.9": "zh-TW",
            # Simplified Chinese is not offered: English, not Traditional characters.
            "zh-CN": "en",
            "zh-TW;q=0": "en",
            "*": "en",
            "": "en",
            "zh-TW;q=abc, ;;, \x00": "en",
        }
        for accept, expected in cases.items():
            self.assertEqual(
                console_locale(BOTH, cookie=None, accept_language=accept), expected, accept
            )
        self.assertEqual(console_locale(BOTH, cookie=None, accept_language=None), "en")

    def test_an_oversized_header_is_cut_not_parsed(self):
        accept = "fr," * 40 + "zh-TW"
        self.assertEqual(console_locale(BOTH, cookie=None, accept_language=accept), "en")

    def test_the_page_names_its_language_and_the_offered_ones(self):
        page = console_page(privileged_api=False)
        self.assertIn('<html lang="en"', page)
        self.assertIn('data-locales="en"', page)
        page = console_page(privileged_api=True, locale="zh-TW", locales=BOTH)
        self.assertIn('<html lang="zh-TW"', page)
        self.assertIn('data-locales="en zh-TW"', page)
        self.assertNotIn("{locales}", page)
        with self.assertRaises(ValueError):
            console_page(privileged_api=False, locale="zh-TW")
        with self.assertRaises(ValueError):
            console_page(privileged_api=False, locale="fr", locales=("en", "fr"))

    @unittest.skipUnless((ROOT / "console").is_dir(), "needs the Console's sources")
    def test_the_console_has_messages_for_exactly_these_languages(self):
        settings = json.loads((ROOT / "console/project.inlang/settings.json").read_text())
        self.assertEqual(settings["baseLocale"], "en")
        self.assertEqual(tuple(settings["locales"]), CONSOLE_LOCALES)
        for locale in CONSOLE_LOCALES:
            self.assertTrue((ROOT / f"console/messages/{locale}.json").is_file(), locale)


class LanguagesSettingTests(unittest.TestCase):
    def languages(self, environ: dict[str, str]) -> tuple[str, ...]:
        google = load_controller_config(
            {
                "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
                "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                "NEST_GOOGLE_REDIRECT_URL": "https://nest.example.com/auth/google/callback",
                **environ,
            }
        ).google
        assert google is not None
        return google.console.languages

    def test_every_language_by_default_and_english_alone_on_request(self):
        self.assertEqual(self.languages({}), BOTH)
        self.assertEqual(self.languages({"NEST_CONSOLE_LANGUAGES": ""}), BOTH)
        self.assertEqual(self.languages({"NEST_CONSOLE_LANGUAGES": "en"}), ("en",))
        self.assertEqual(self.languages({"NEST_CONSOLE_LANGUAGES": " EN "}), ("en",))

    def test_chinese_is_offered_with_english_first(self):
        for value in ("en,zh-TW", "zh-TW", " zh-tw , EN ", "zh-TW,en,zh-TW"):
            self.assertEqual(self.languages({"NEST_CONSOLE_LANGUAGES": value}), BOTH, value)

    def test_an_unknown_language_is_refused(self):
        for value in ("en,fr", "zh", "zh-CN", "en;zh-TW"):
            with self.assertRaises(ConfigError) as caught:
                self.languages({"NEST_CONSOLE_LANGUAGES": value})
            self.assertIn("NEST_CONSOLE_LANGUAGES", str(caught.exception), value)

    def test_the_config_file_sets_it_and_the_environment_wins(self):
        def resolved(environ: dict[str, str]) -> tuple[str, ...]:
            text = "[console]\nlanguages = ['en', 'zh-TW']\n"
            resolution = config_file.resolve({config_file.CONFIG_TOML_ENV: text, **environ})
            return self.languages(resolution.environ)

        self.assertEqual(resolved({}), BOTH)
        self.assertEqual(resolved({"NEST_CONSOLE_LANGUAGES": "en"}), ("en",))

    def test_the_summary_reports_it(self):
        google = load_controller_config(
            {
                "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
                "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                "NEST_GOOGLE_REDIRECT_URL": "https://nest.example.com/auth/google/callback",
                "NEST_CONSOLE_LANGUAGES": "en,zh-TW",
            }
        ).google
        assert google is not None
        self.assertIn("zh-TW", json.dumps(google.summary()["console"]))
        self.assertIn("NEST_CONSOLE_LANGUAGES", config.CONSOLE_SETTINGS)


class _LanguagesBase(_ConsoleBase):
    def page_lang(self, *, cookie: str | None = None, accept: str | None = None) -> str:
        headers = {}
        if cookie:
            headers["Cookie"] = f"{LOCALE_COOKIE}={cookie}"
        if accept:
            headers["Accept-Language"] = accept
        status, sent, page = self.request("GET", "/console", headers=headers)
        self.assertEqual(status, 200, page)
        self.assertIn("Accept-Language", sent["Vary"])
        self.assertIn("Cookie", sent["Vary"])
        start = page.index("<html")
        return page[start : page.index(">", start) + 1]


class EnglishOnlyListenerTests(_LanguagesBase):
    console_env: ClassVar[dict[str, str]] = {"NEST_CONSOLE_LANGUAGES": "en"}

    def test_every_page_is_english_whatever_the_browser_says(self):
        for cookie, accept in ((None, None), ("zh-TW", None), (None, "zh-TW,zh;q=0.9")):
            html = self.page_lang(cookie=cookie, accept=accept)
            self.assertIn('lang="en"', html)
            self.assertIn('data-locales="en"', html)

    def test_a_language_not_offered_cannot_be_saved(self):
        cookie = self.token(self.user("someone"))
        self.assertEqual(
            self.call("POST", "/api/account/locale", cookie, {"locale": "zh-TW"}),
            (400, {"error": "invalid_request"}),
        )
        self.assertEqual(
            self.call("POST", "/api/account/locale", cookie, {"locale": "en"}),
            (200, {"locale": "en"}),
        )


class ChineseListenerTests(_LanguagesBase):
    """Nothing set: Traditional Chinese is offered by default."""

    def test_the_page_follows_the_choice_then_the_browser(self):
        self.assertIn('lang="en"', self.page_lang())
        self.assertIn('lang="zh-TW"', self.page_lang(accept="zh-TW,zh;q=0.9,en;q=0.8"))
        self.assertIn('lang="en"', self.page_lang(cookie="en", accept="zh-TW"))
        self.assertIn('lang="zh-TW"', self.page_lang(cookie="zh-TW", accept="en"))
        self.assertIn('data-locales="en zh-TW"', self.page_lang())

    def test_the_profile_keeps_the_choice(self):
        user = self.user("someone")
        cookie = self.token(user)
        self.assertEqual(self.call("GET", "/api/account/locale", cookie), (200, {"locale": None}))
        self.assertEqual(
            self.call("POST", "/api/account/locale", cookie, {"locale": "zh-TW"}),
            (200, {"locale": "zh-TW"}),
        )
        self.assertEqual(self.identities.get_locale(user), "zh-TW")
        self.assertEqual(self.call("GET", "/auth/session", cookie)[1]["locale"], "zh-TW")
        # Another User's profile is untouched.
        other = self.user("other")
        self.assertIsNone(self.identities.get_locale(other))
        self.assertEqual(
            self.call("POST", "/api/account/locale", cookie, {"locale": None}),
            (200, {"locale": None}),
        )
        self.assertEqual(self.call("GET", "/auth/session", cookie)[1]["locale"], None)

    def test_only_an_offered_language_and_nothing_else(self):
        cookie = self.token(self.user("someone"))
        for body in (
            {"locale": "fr"},
            {"locale": "ZH-TW"},
            {"locale": 1},
            {"locale": ["zh-TW"]},
            {},
            {"locale": "zh-TW", "user_id": "00000000-0000-0000-0000-000000000000"},
        ):
            self.assertEqual(
                self.call("POST", "/api/account/locale", cookie, body),
                (400, {"error": "invalid_request"}),
                body,
            )

    def test_signed_out_and_cross_site_changes_are_refused(self):
        self.assertEqual(self.call("GET", "/api/account/locale", None)[0], 401)
        self.assertEqual(
            self.call("POST", "/api/account/locale", None, {"locale": "zh-TW"})[0], 401
        )
        user = self.user("someone")
        cookie = self.token(user)
        status, _ = self.call(
            "POST",
            "/api/account/locale",
            cookie,
            {"locale": "zh-TW"},
            origin="https://evil.example",
        )
        self.assertEqual(status, 403)
        self.assertIsNone(self.identities.get_locale(user))

    def test_only_the_consoles_own_sessions(self):
        user = self.user("someone")
        cli = self.token(user, kind="cli", scope="projects:read")
        status, _, text = self.request(
            "POST",
            "/api/account/locale",
            headers={"Authorization": f"Bearer {cli}"},
            body={"locale": "zh-TW"},
        )
        self.assertEqual(
            (status, json.loads(text)), (403, {"error": "forbidden", "reason": "browser_only"})
        )
        self.assertIsNone(self.identities.get_locale(user))

    def test_a_disabled_user_cannot_save(self):
        user = self.user("someone")
        cookie = self.token(user)
        self.conn.execute(
            "UPDATE users SET status = 'disabled', disabled_at = now() WHERE id = %s", (user,)
        )
        status, _ = self.call("POST", "/api/account/locale", cookie, {"locale": "zh-TW"})
        self.assertIn(status, (401, 403, 404))
        self.assertIsNone(self.identities.get_locale(user))

    def test_the_database_refuses_a_malformed_tag(self):
        user = self.user("someone")
        with self.assertRaises(Exception):  # noqa: B017 - psycopg's CheckViolation
            self.identities.set_locale(user, "zh_TW; DROP")


if __name__ == "__main__":
    unittest.main()
