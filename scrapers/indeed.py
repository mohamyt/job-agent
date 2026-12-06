"""
Indeed Germany scraper (indeed.de).

Indeed hosts a mix of direct-apply and redirect-to-company-website jobs.
This scraper handles the search and description fetching; external-apply
jobs are logged as "Needs Manual Apply" so the user can follow up.
"""
import asyncio
from dataclasses import dataclass
from typing import AsyncGenerator

from playwright.async_api import Page

from .base import BaseScraper


@dataclass
class JobListing:
    title: str = ""
    company: str = ""
    location: str = ""
    url: str = ""
    description: str = ""
    apply_url: str = ""
    platform: str = "Indeed"
    detail_http_status: int | None = None


class IndeedScraper(BaseScraper):
    profile_name = "indeed_profile"
    BASE = "https://de.indeed.com"

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        page = await self.new_page()
        seen: set[str] = set()

        for page_num in range(max_pages):
            params = (
                f"/jobs?q={keyword.replace(' ', '+')}"
                f"&l={location.replace(' ', '+')}"
                f"&radius=50"
                f"&fromage=7"
                f"&start={page_num * 10}"
            )
            await page.goto(self.BASE + params, wait_until="domcontentloaded")
            await asyncio.sleep(2)

            cards = await page.query_selector_all('[data-jk]')
            if not cards:
                break

            for card in cards:
                try:
                    job_key = await card.get_attribute("data-jk") or ""
                    if not job_key or job_key in seen:
                        continue
                    seen.add(job_key)

                    title_el = await card.query_selector(
                        'h2.jobTitle a, [data-testid="job-title"], h2.jobTitle, h2, '
                        '.jcs-JobTitle span[title], [id^="jobTitle-"]'
                    )
                    title = (await title_el.inner_text()).strip() if title_el else ""
                    if not title and title_el:
                        title = (
                            await title_el.get_attribute("title")
                            or await title_el.get_attribute("aria-label")
                            or ""
                        ).strip()

                    details_card = await card.query_selector(
                        'xpath=ancestor::div[contains(@class,"job_seen_beacon")]'
                    ) or card
                    company_el = await details_card.query_selector(
                        '[data-testid="company-name"], .companyName, [class*="companyName"]'
                    )
                    company = (
                        (await company_el.inner_text()).strip() if company_el else ""
                    )

                    loc_el = await details_card.query_selector(
                        '[data-testid="text-location"], .companyLocation, [class*="companyLocation"]'
                    )
                    loc = (await loc_el.inner_text()).strip() if loc_el else ""

                    url = f"{self.BASE}/viewjob?jk={job_key}"

                    yield JobListing(
                        title=title,
                        company=company,
                        location=loc,
                        url=url,
                        platform="Indeed",
                    )
                except Exception:
                    continue

            await self.human_delay()

        await page.close()

    async def get_job_details(self, page: Page, listing: JobListing) -> JobListing:
        response = await page.goto(listing.url, wait_until="domcontentloaded")
        if response is not None and response.status >= 400:
            listing.detail_http_status = response.status
            # Keep the title and URL from the search card. The search card is
            # still evidence of a post, but the caller must avoid scoring or
            # adding it when the detail endpoint is blocked or unavailable.
            return listing
        await asyncio.sleep(2)

        try:
            desc_el = await page.query_selector("#jobDescriptionText")
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception:
            pass

        # Check for "Apply on company website"
        try:
            btn = await page.query_selector(
                'a[data-indeed-apply-url], button.indeed-apply-button, '
                'a[id*="applyButton"], a[class*="applyButton"]'
            )
            if btn:
                href = await btn.get_attribute("href") or ""
                listing.apply_url = href if href.startswith("http") else listing.url
        except Exception:
            pass

        return listing
