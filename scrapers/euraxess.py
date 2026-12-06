"""Euraxess scraper — EU research/academic jobs portal."""
import asyncio
import logging
from typing import AsyncGenerator
from urllib.parse import quote_plus

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing, fetch_html

from bs4 import BeautifulSoup

logger = logging.getLogger("scraper.euraxess")
_PLATFORM = "Euraxess"


class EuraxessScraper(LightBrowserScraper):
    profile_name = "euraxess_profile"
    BASE = "https://euraxess.ec.europa.eu"
    search_only = True

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        seen: set[str] = set()

        for page_num in range(max_pages):
            url = (
                f"{self.BASE}/jobs/search?f%5B0%5D=job_country%3A794"
                f"&f%5B1%5D=offer_type%3Ajob_offer"
                f"&f%5B5%5D=keywords%3A{quote_plus(keyword)}"
                + (f"&page={page_num}" if page_num > 0 else "")
            )
            try:
                soup = BeautifulSoup(await fetch_html(url), "html.parser")
            except Exception as exc:
                logger.warning("Euraxess search request failed: %s", exc)
                return
            cards = soup.select("article.ecl-content-item")
            if not cards:
                break
            for card in cards:
                link = card.select_one('a[href^="/jobs/"]')
                title_el = card.select_one("h3.ecl-content-block__title, h2")
                title = title_el.get_text(" ", strip=True) if title_el else ""
                href = link.get("href", "") if link else ""
                if not title or not href:
                    continue
                job_url = href if href.startswith("http") else self.BASE + href
                if job_url in seen:
                    continue
                seen.add(job_url)
                labels = [
                    x.get_text(" ", strip=True)
                    for x in card.select(".ecl-content-block__primary-meta-item")
                ]
                company = labels[0] if labels else ""
                location = labels[1] if len(labels) > 1 else "Germany"
                yield JobListing(
                    title=title,
                    company=company,
                    location=location,
                    url=job_url,
                    description=card.get_text(" ", strip=True)[:1800],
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
                ".field--name-body, .job-description, [class*='Description'], "
                "[class*='JobContent'], .node__content"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("Euraxess detail error: %s", exc)
        return listing
