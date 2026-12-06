"""JobMESH Germany scraper."""
import asyncio
import logging
from typing import AsyncGenerator
from urllib.parse import urlencode

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing, fetch_html

from bs4 import BeautifulSoup

logger = logging.getLogger("scraper.jobmesh")
_PLATFORM = "JobMESH"


class JobMESHScraper(LightBrowserScraper):
    profile_name = "jobmesh_profile"
    BASE = "https://jobmesh.de"
    search_only = True

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        seen: set[str] = set()

        for page_num in range(max_pages):
            params = {"query": keyword, "page": page_num + 1}
            if location.strip().casefold() not in {"germany", "de", "deutschland"}:
                params["location"] = location
            url = f"{self.BASE}/jobs?{urlencode(params)}"
            try:
                soup = BeautifulSoup(await fetch_html(url), "html.parser")
            except Exception as exc:
                logger.warning("JobMESH search request failed: %s", exc)
                return

            cards = soup.select('a[href*="jmmst.com"]')
            if not cards:
                break
            for card in cards:
                href = card.get("href", "")
                title_el = card.select_one(".text-lg.font-semibold")
                title = title_el.get_text(" ", strip=True) if title_el else ""
                if not title or not href or href in seen:
                    continue
                seen.add(href)
                metadata = card.select(".text-base.text-gray-500")
                company = metadata[0].get_text(" ", strip=True) if metadata else ""
                loc = metadata[1].get_text(" ", strip=True) if len(metadata) > 1 else ""
                yield JobListing(
                    title=title,
                    company=company,
                    location=loc,
                    url=href,
                    description=card.get_text(" ", strip=True)[:1500],
                    platform=_PLATFORM,
                )
            await self.human_delay()

    async def get_job_details(self, page: Page, listing: JobListing) -> JobListing:
        if page is None:
            return listing
        try:
            await page.goto(listing.url, wait_until="domcontentloaded", timeout=30_000)
            await asyncio.sleep(2)
            desc_el = await page.query_selector(
                ".job-description, #description, [class*='Description'], "
                "[class*='JobDetail']"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("JobMESH detail error: %s", exc)
        return listing
