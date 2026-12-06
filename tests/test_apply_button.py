import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from scrapers.linkedin import LinkedInScraper
from scrapers.base import BaseScraper


class FakeLocator:
    async def count(self):
        return 0


class FakeButton:
    def __init__(self):
        self.clicked = False

    def as_element(self):
        return self

    async def scroll_into_view_if_needed(self):
        return None

    async def click(self, **kwargs):
        self.clicked = True


class FakePage:
    def __init__(self, button):
        self.url = "about:blank"
        self.button = button
        self.context = SimpleNamespace(pages=[self])
        self._apply_button_lookup = 0

    async def goto(self, url, **kwargs):
        self.url = url

    def locator(self, selector):
        return FakeLocator()

    async def evaluate(self, script):
        if "some(el =>" in script and "easy apply" in script:
            return True
        return ["Easy apply"]

    async def evaluate_handle(self, script):
        self._apply_button_lookup += 1
        if self._apply_button_lookup == 1:
            return None  # no ordinary Apply link
        return self.button  # the page has an Easy Apply button


class ApplyButtonFallbackTests(unittest.TestCase):
    def test_non_linkedin_easy_apply_button_is_clicked(self):
        button = FakeButton()
        page = FakePage(button)
        scraper = object.__new__(LinkedInScraper)
        listing = SimpleNamespace(
            title="Software Engineer",
            company="Example GmbH",
            url="https://www.xing.com/jobs/view/example",
            platform="XING",
            is_easy_apply=False,
        )
        notify = AsyncMock()

        with patch(
            "integrations.accounts_log.get_account_for_hostname",
            side_effect=RuntimeError("test stopped after the apply click"),
        ):
            with self.assertRaisesRegex(RuntimeError, "stopped after the apply click"):
                asyncio.run(scraper.apply_external(
                    page,
                    listing,
                    {},
                    "resume.pdf",
                    notify,
                    AsyncMock(),
                    "test-key",
                    "test-model",
                ))

        self.assertTrue(button.clicked)
        notify.assert_not_awaited()

    def test_closed_listing_stops_before_apply_button_lookup(self):
        page = FakePage(FakeButton())
        scraper = object.__new__(LinkedInScraper)
        scraper.is_listing_active = AsyncMock(return_value=False)
        listing = SimpleNamespace(
            title="Robotics Engineer",
            company="Example GmbH",
            url="https://jobs.example.com/closed",
            platform="Indeed",
            is_easy_apply=False,
        )
        notify = AsyncMock()

        success = asyncio.run(scraper.apply_external(
            page,
            listing,
            {},
            "resume.pdf",
            notify,
            AsyncMock(),
            "test-key",
            "test-model",
        ))

        self.assertFalse(success)
        self.assertTrue(listing.is_closed)
        notify.assert_not_awaited()

    def test_german_reject_all_cookie_button_is_recognized(self):
        class CookieButton:
            clicked = False

            async def is_visible(self):
                return True

            async def click(self):
                self.clicked = True

        class CookiePage:
            def __init__(self):
                self.button = CookieButton()
                self.queried = []

            async def query_selector(self, selector):
                self.queried.append(selector)
                if selector == 'button:has-text("Alle Cookies ablehnen")':
                    return self.button
                return None

        page = CookiePage()
        scraper = object.__new__(BaseScraper)

        self.assertTrue(asyncio.run(scraper.dismiss_cookie_banner(page)))
        self.assertTrue(page.button.clicked)


if __name__ == "__main__":
    unittest.main()
