"""Jobware Germany scraper."""
import asyncio
import logging
from typing import AsyncGenerator
from urllib.parse import quote_plus

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing, fetch_html

from bs4 import BeautifulSoup

logger = logging.getLogger("scraper.jobware")
_PLATFORM = "Jobware"


class JobwareScraper(LightBrowserScraper):
    profile_name = "jobware_profile"
    BASE = "https://www.jobware.de"
    search_only = True

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        seen: set[str] = set()
        slug = quote_plus(keyword.lower()).replace("+", "-")
        for page_num in range(max_pages):
            url = f"{self.BASE}/jobs--fuer-{slug}" + (f"?page={page_num + 1}" if page_num else "")
            try:
                soup = BeautifulSoup(await fetch_html(url), "html.parser")
            except Exception as exc:
                logger.warning("Jobware search request failed: %s", exc)
                return

            cards = soup.select(".job-card.jobcardResultlist, .job-card")
            if not cards:
                break
            for card in cards:
                link = card.select_one('a[href^="/job/"]')
                title_el = card.select_one(".job-card__title-wrapper h2, h2.headline, h2")
                title = title_el.get_text(" ", strip=True) if title_el else ""
                href = link.get("href", "") if link else ""
                if not title or not href:
                    continue
                job_url = href if href.startswith("http") else self.BASE + href
                if job_url in seen:
                    continue
                seen.add(job_url)
                company_el = card.select_one(
                    ".job-card__advertiser-name, .job-card__company, "
                    "[class*='company'], [class*='employer']"
                )
                loc_el = card.select_one(".job-card__location, [class*='location']")
                yield JobListing(
                    title=title,
                    company=company_el.get_text(" ", strip=True) if company_el else "",
                    location=loc_el.get_text(" ", strip=True) if loc_el else "",
                    url=job_url,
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
                ".job-description, #job-description, [class*='Description'], "
                "[class*='JobDetail'], .vacancy-description"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("Jobware detail error: %s", exc)
        return listing
