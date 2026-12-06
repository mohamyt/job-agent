import unittest
import asyncio

from job_applier.ats_adapter import (
    is_greenhouse_url,
    lever_application_url,
    open_application_page,
)


class FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector
        self.first = self

    async def count(self):
        if self.selector == "iframe#grnhse_iframe":
            return int(self.page.has_greenhouse_iframe)
        return int(self.page.has_form(self.selector))

    async def get_attribute(self, name):
        return self.page.greenhouse_iframe_src if name == "src" else None

    async def wait_for(self, state, timeout):
        if not self.page.has_form(self.selector):
            raise TimeoutError("form not found")

    async def scroll_into_view_if_needed(self):
        return None


class FakePage:
    def __init__(self, url, *, has_greenhouse_iframe=False, greenhouse_iframe_src=""):
        self.url = url
        self.has_greenhouse_iframe = has_greenhouse_iframe
        self.greenhouse_iframe_src = greenhouse_iframe_src
        self.navigations = []

    async def goto(self, url, wait_until):
        self.url = url
        self.navigations.append(url)

    def locator(self, selector):
        return FakeLocator(self, selector)

    def has_form(self, selector):
        if "greenhouse.io" in self.url:
            return selector.startswith("#application-form")
        if "jobs.lever.co" in self.url and self.url.endswith("/apply"):
            return selector.startswith("form#application-form")
        return False


class ATSAdapterTests(unittest.TestCase):
    def test_lever_job_url_is_normalized_to_application_endpoint(self):
        self.assertEqual(
            lever_application_url("https://jobs.lever.co/acme/role-id"),
            "https://jobs.lever.co/acme/role-id/apply",
        )

    def test_lever_apply_url_is_not_duplicated(self):
        url = "https://jobs.lever.co/acme/role-id/apply"
        self.assertEqual(lever_application_url(url), url)

    def test_non_lever_url_is_preserved(self):
        url = "https://jobs.example.com/acme/role-id"
        self.assertEqual(lever_application_url(url), url)

    def test_greenhouse_subdomains_are_recognized(self):
        self.assertTrue(is_greenhouse_url("https://boards.greenhouse.io/acme/jobs/123"))
        self.assertTrue(is_greenhouse_url("https://job-boards.greenhouse.io/acme/123"))
        self.assertFalse(is_greenhouse_url("https://greenhouse.io.example.com/job"))

    def test_open_application_page_uses_lever_apply_endpoint(self):
        page = FakePage("about:blank")
        ready = asyncio.run(open_application_page(page, "https://jobs.lever.co/acme/role"))
        self.assertTrue(ready)
        self.assertEqual(page.url, "https://jobs.lever.co/acme/role/apply")

    def test_open_application_page_follows_greenhouse_iframe(self):
        iframe_url = "https://boards.greenhouse.io/acme/jobs/123"
        page = FakePage(
            "about:blank",
            has_greenhouse_iframe=True,
            greenhouse_iframe_src=iframe_url,
        )
        ready = asyncio.run(open_application_page(page, "https://company.example/jobs/123"))
        self.assertTrue(ready)
        self.assertEqual(page.url, iframe_url)

    def test_generic_job_page_keeps_existing_flow(self):
        page = FakePage("about:blank")
        ready = asyncio.run(open_application_page(page, "https://company.example/jobs/123"))
        self.assertFalse(ready)
        self.assertEqual(page.url, "https://company.example/jobs/123")


if __name__ == "__main__":
    unittest.main()
