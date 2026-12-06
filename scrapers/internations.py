"""InterNations jobs scraper — expat job board for Germany."""
import asyncio
import logging
from typing import AsyncGenerator
from urllib.parse import quote_plus

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing, fetch_html

from bs4 import BeautifulSoup

logger = logging.getLogger("scraper.internations")
_PLATFORM = "InterNations"


class InterNationsScraper(LightBrowserScraper):
    profile_name = "internations_profile"
    BASE = "https://internations.jobs.personio.com"
    search_only = True

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        seen: set[str] = set()
        try:
            soup = BeautifulSoup(await fetch_html(self.BASE + "/"), "html.parser")
        except Exception as exc:
            logger.warning("InterNations careers request failed: %s", exc)
            return
        for card in soup.select('a[href^="/job/"]'):
            href = card.get("href", "")
            title_el = card.select_one("h3")
            title = title_el.get_text(" ", strip=True) if title_el else ""
            if not href or not title:
                continue
            job_url = self.BASE + href
            if job_url in seen:
                continue
            seen.add(job_url)
            meta = [x.get_text(" ", strip=True) for x in card.select(".jb-description .page_jobMetaItem__olmVi")]
            loc = meta[0] if meta else ""
            yield JobListing(
                title=title,
                company="InterNations",
                location=loc,
                url=job_url,
                description=card.get_text(" ", strip=True),
                platform=_PLATFORM,
            )

    async def get_job_details(self, page: Page, listing: JobListing) -> JobListing:
        if page is None:
            return listing
        try:
            await page.goto(listing.url, wait_until="domcontentloaded", timeout=30_000)
            await asyncio.sleep(2)
            desc_el = await page.query_selector(
                ".job-description, [class*='Description'], [class*='JobContent'], "
                ".content"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("InterNations detail error: %s", exc)
        return listing
