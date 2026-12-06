"""
Kununu job board scraper.
Part of the XING group — shares login with XING credentials.
"""
import asyncio
import logging
from typing import AsyncGenerator

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing

logger = logging.getLogger("scraper.kununu")
_PLATFORM = "Kununu"


class KununuScraper(LightBrowserScraper):
    profile_name = "kununu_profile"
    BASE = "https://www.kununu.com"

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        page = await self.new_page()
        seen: set[str] = set()

        try:
            for page_num in range(max_pages):
                # Kununu disallows query-string job-search URLs in robots.txt.
                # Use only the public, query-free jobs landing page.
                url = f"{self.BASE}/de/jobs"
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                    await asyncio.sleep(2)
                    await self.dismiss_cookie_banner(page)
                except Exception as exc:
                    logger.warning("Kununu nav error p%d: %s", page_num, exc)
                    break

                body_text = (await page.locator("body").inner_text()).casefold()
                if "confirm you are human" in body_text or "security check" in body_text:
                    logger.warning("Kununu requires a human security check; stopping this search")
                    break

                cards = await page.query_selector_all(
                    "[data-testid='job-card'], [class*='JobCard'], "
                    "article[class*='job'], [class*='job-listing']"
                )
                if not cards:
                    break

                for card in cards:
                    try:
                        link_el = await card.query_selector("a[href]")
                        if not link_el:
                            continue
                        href = await link_el.get_attribute("href") or ""
                        job_url = href if href.startswith("http") else self.BASE + href
                        if job_url in seen:
                            continue
                        seen.add(job_url)

                        title_el = await card.query_selector(
                            "h2, h3, [data-testid='job-title'], [class*='title']"
                        )
                        title = (await title_el.inner_text()).strip() if title_el else ""

                        company_el = await card.query_selector(
                            "[data-testid='company-name'], [class*='company']"
                        )
                        company = (await company_el.inner_text()).strip() if company_el else ""

                        loc_el = await card.query_selector(
                            "[data-testid='location'], [class*='location']"
                        )
                        loc = (await loc_el.inner_text()).strip() if loc_el else ""

                        if not title:
                            continue

                        yield JobListing(
                            title=title,
                            company=company,
                            location=loc,
                            url=job_url,
                            platform=_PLATFORM,
                        )
                    except Exception:
                        continue

                await self.human_delay()
        finally:
            await page.close()

    async def get_job_details(self, page: Page, listing: JobListing) -> JobListing:
        try:
            await page.goto(listing.url, wait_until="domcontentloaded", timeout=30_000)
            await asyncio.sleep(2)
            desc_el = await page.query_selector(
                "[class*='JobDescription'], [class*='job-description'], "
                "[data-testid='description'], .description"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("Kununu detail error: %s", exc)
        return listing
