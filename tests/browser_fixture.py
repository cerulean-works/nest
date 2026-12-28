"""Chromium for the real-browser tests.

Starting Playwright's driver and closing Chromium takes most of a second, so the tests of a
class share one browser. Each test opens contexts of its own, which share no cookies,
storage or cache, and closes them.
"""

import os
import unittest
from typing import NoReturn

try:
    from playwright.sync_api import Browser, Playwright, sync_playwright
    from playwright.sync_api import Error as PlaywrightError
except ImportError:  # pragma: no cover - depends on the environment
    sync_playwright, PlaywrightError = None, Exception

REQUIRED = os.environ.get("NEST_TEST_BROWSER_REQUIRED", "").strip() == "1"


class BrowserTestCase(unittest.TestCase):
    """Tests that need Chromium: skipped without it, unless `NEST_TEST_BROWSER_REQUIRED=1`."""

    # The class's own, never a base class's.
    _playwright: Playwright | None = None
    _chromium: Browser | None = None

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        cls._playwright = cls._chromium = None

    def unavailable(self, message: str) -> NoReturn:
        if REQUIRED:
            self.fail(f"NEST_TEST_BROWSER_REQUIRED=1 but {message}")
        self.skipTest(message)

    def require_playwright(self) -> None:
        """For the start of `setUp`, before anything slow."""
        if sync_playwright is None:
            self.unavailable("playwright is not installed")

    def shared_chromium(self) -> Browser:
        """The class's Chromium, launched by its first test, or again if it crashed since."""
        cls = type(self)
        if cls._playwright is None:
            assert sync_playwright is not None
            cls._playwright = sync_playwright().start()
            cls.addClassCleanup(setattr, cls, "_playwright", None)
            cls.addClassCleanup(cls._playwright.stop)
        if cls._chromium is None or not cls._chromium.is_connected():
            try:
                cls._chromium = cls._playwright.chromium.launch(
                    executable_path=os.environ.get("NEST_TEST_CHROMIUM") or None
                )
            except PlaywrightError as exc:
                self.unavailable(f"Chromium cannot be launched: {exc}")
            cls.addClassCleanup(setattr, cls, "_chromium", None)
            cls.addClassCleanup(cls._chromium.close)
        return cls._chromium
