"""Berlin Startup Jobs scraper."""
import asyncio
import logging
from typing import AsyncGenerator
from urllib.parse import quote_plus
from urllib.parse import urlparse

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing, fetch_html

from bs4 import BeautifulSoup

logger = logging.getLogger("scraper.berlin_startup")
_PLATFORM = "Berlin Startup Jobs"


class BerlinStartupJobsScraper(LightBrowserScraper):
    profile_name = "berlinstartup_profile"
    BASE = "https://berlinstartupjobs.com"
    search_only = True

    async def search_jobs(
        self, keyword: str, _location: str = "", max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        seen: set[str] = set()
        for page_num in range(max_pages):
            url = f"{self.BASE}/engineering/" + (f"page/{page_num + 2}/" if page_num else "")
            try:
                soup = BeautifulSoup(await fetch_html(url), "html.parser")
            except Exception as exc:
                logger.warning("Berlin Startup Jobs request failed: %s", exc)
                return
            links = soup.select('a[href*="berlinstartupjobs.com/engineering/"]')
            emitted = 0
            for link in links:
                href = link.get("href", "")
                path = urlparse(href).path.strip("/").split("/")
                title = link.get_text(" ", strip=True)
                if len(path) < 2 or not title or href in seen:
                    continue
                seen.add(href)
                card = link.find_parent(class_="jobs-list-item") or link.parent
                yield JobListing(
                    title=title,
                    company="",
                    location="Berlin, Germany",
                    url=href,
                    description=card.get_text(" ", strip=True)[:1500],
                    platform=_PLATFORM,
                )
                emitted += 1
            if not emitted:
                break
            await self.human_delay()

    async def get_job_details(self, page: Page, listing: JobListing) -> JobListing:
        if page is None:
            return listing
        try:
            await page.goto(listing.url, wait_until="domcontentloaded", timeout=30_000)
            await asyncio.sleep(2)
            desc_el = await page.query_selector(
                ".job-description, .entry-content, #job-description, "
                "[class*='Description']"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()

            company_el = await page.query_selector(".company-name, [class*='company-title']")
            if company_el and not listing.company:
                listing.company = (await company_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("BSJ detail error: %s", exc)
        return listing
