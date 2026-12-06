"""
XING job board scraper.
Requires XING_EMAIL and XING_PASSWORD in .env.
"""
import asyncio
import logging
from typing import AsyncGenerator
from urllib.parse import quote_plus

from playwright.async_api import Page

from .base import BaseScraper
from .common import JobListing, fetch_html

from bs4 import BeautifulSoup

logger = logging.getLogger("scraper.xing")
_PLATFORM = "Xing"


class XingScraper(BaseScraper):
    profile_name = "xing_profile"
    BASE = "https://www.xing.com"
    search_only = True

    async def login(self, page: Page, notify_fn=None, ask_user_fn=None) -> bool:
        email = getattr(self.config, "XING_EMAIL", "")
        password = getattr(self.config, "XING_PASSWORD", "")
        if not email or not password:
            logger.info("XING credentials not configured — skipping Xing scraper")
            return False

        try:
            await page.goto(
                "https://login.xing.com/", wait_until="domcontentloaded", timeout=30_000
            )
            await asyncio.sleep(2)
            await self.dismiss_cookie_banner(page)

            # Check if already logged in
            if "xing.com/jobs" in page.url or await page.query_selector('[data-testid="nav-user-menu"]'):
                return True

            await self.safe_fill(page, 'input[name="username"], input[type="email"]', email)
            await self.safe_fill(page, 'input[name="password"], input[type="password"]', password)
            await self.safe_click(page, 'button[type="submit"]', timeout=5000)
            await asyncio.sleep(3)

            if "login" in page.url or "signin" in page.url:
                if notify_fn:
                    await notify_fn("⚠️ Xing login may have failed — check credentials.")
                return False
            return True
        except Exception as exc:
            logger.warning("Xing login error: %s", exc)
            return False

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        seen: set[str] = set()
        for page_num in range(max_pages):
            url = (
                f"{self.BASE}/jobs/search?keywords={quote_plus(keyword)}"
                f"&location={quote_plus(location)}&page={page_num + 1}"
            )
            try:
                soup = BeautifulSoup(await fetch_html(url), "html.parser")
            except Exception as exc:
                logger.warning("Xing search request failed p%d: %s", page_num, exc)
                return
            cards = soup.select('article[data-testid="job-search-result"]')
            if not cards:
                break
            for card in cards:
                link = card.select_one('a[href*="/jobs/"][href]')
                title_el = card.select_one('h2[data-testid="job-teaser-list-title"], h2')
                title = title_el.get_text(" ", strip=True) if title_el else ""
                href = link.get("href", "") if link else ""
                if not title or not href:
                    continue
                job_url = href if href.startswith("http") else self.BASE + href
                if job_url in seen:
                    continue
                seen.add(job_url)
                company_el = card.select_one('[class*="Company"]')
                loc_el = card.select_one('[class*="multi-location-display"]')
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
                "[data-testid='job-description'], [class*='Description'], "
                "[class*='JobContent']"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("Xing detail error: %s", exc)
        return listing
