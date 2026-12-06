"""StepStone Germany scraper."""
import asyncio
import logging
from typing import AsyncGenerator

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing, fetch_html

from bs4 import BeautifulSoup

logger = logging.getLogger("scraper.stepstone")
_PLATFORM = "StepStone"


class StepStoneScraper(LightBrowserScraper):
    profile_name = "stepstone_profile"
    BASE = "https://www.stepstone.de"
    search_only = True

    async def _login(self, page: Page) -> None:
        email = getattr(self.config, "APPLICATION_EMAIL", "")
        password = getattr(self.config, "DEFAULT_PASSWORD", "")
        if not email or not password:
            return
        try:
            await page.goto(
                f"{self.BASE}/candidate/login",
                wait_until="domcontentloaded",
                timeout=30_000,
            )
            await asyncio.sleep(2)
            await self.dismiss_cookie_banner(page)
            if await page.query_selector('[data-at="nav-profile"]'):
                return  # already logged in
            await self.safe_fill(page, 'input[type="email"], input[name="email"]', email)
            await self.safe_fill(page, 'input[type="password"], input[name="password"]', password)
            await self.safe_click(page, 'button[type="submit"]')
            await asyncio.sleep(3)
        except Exception as exc:
            logger.warning("StepStone login error: %s", exc)

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        seen: set[str] = set()
        for page_num in range(max_pages):
            kw_slug = keyword.lower().replace(" ", "-")
            loc_slug = location.lower().replace(" ", "-")
            url = f"{self.BASE}/jobs/{kw_slug}/in-{loc_slug}?radius=30&page={page_num + 1}"
            try:
                soup = BeautifulSoup(await fetch_html(url), "html.parser")
            except Exception as exc:
                logger.warning("StepStone search request failed p%d: %s", page_num, exc)
                return

            cards = soup.select('article[data-at="job-item"], [data-at="job-item"]')
            if not cards:
                break

            for card in cards:
                title_el = card.select_one('[data-at="job-item-title"], h2')
                title = title_el.get_text(" ", strip=True) if title_el else ""
                link_el = card.select_one('a[data-at="job-item-title"][href]')
                href = link_el.get("href", "") if link_el else ""
                if not title or not href:
                    continue
                job_url = href if href.startswith("http") else self.BASE + href
                if "/cmp/" in job_url or job_url in seen:
                    continue
                seen.add(job_url)
                company_el = card.select_one('[data-at="job-item-company-name"]')
                loc_el = card.select_one('[data-at="job-item-location"]')
                desc_el = card.select_one('[data-at="job-item-middle"]')
                yield JobListing(
                    title=title,
                    company=company_el.get_text(" ", strip=True) if company_el else "",
                    location=loc_el.get_text(" ", strip=True) if loc_el else "",
                    url=job_url,
                    description=desc_el.get_text(" ", strip=True)[:2000] if desc_el else "",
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
                '[data-at="job-description-text"], .at-section-text-description, '
                '[class*="JobDescription"], #job-description'
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("StepStone detail error: %s", exc)
        return listing
