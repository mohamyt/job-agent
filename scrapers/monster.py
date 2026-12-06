"""Monster Germany scraper."""
import asyncio
import logging
from typing import AsyncGenerator
from urllib.parse import quote_plus

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing

logger = logging.getLogger("scraper.monster")
_PLATFORM = "Monster"


class MonsterScraper(LightBrowserScraper):
    profile_name = "monster_profile"
    BASE = "https://www.monster.com"

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        page = await self.new_page()
        seen: set[str] = set()

        try:
            for page_num in range(max_pages):
                url = (
                    f"{self.BASE}/jobs/search"
                    f"?q={quote_plus(keyword)}"
                    f"&where={quote_plus(location)}"
                    f"&page={page_num + 1}"
                )
                try:
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                    await asyncio.sleep(2)
                    await self.dismiss_cookie_banner(page)
                except Exception as exc:
                    logger.warning("Monster nav error p%d: %s", page_num, exc)
                    break

                if response is not None and response.status in {403, 429}:
                    logger.warning("Monster search returned HTTP %s; stopping without counting coverage", response.status)
                    break

                body_text = (await page.locator("body").inner_text()).casefold()
                if "monster und meinperfekterlebenslauf" in body_text:
                    logger.warning("Monster Germany now redirects to its resume service; no German job cards are available")
                    break

                cards = await page.query_selector_all(
                    '[data-testid="jobCard"], .job-search-card, '
                    'section[data-js-jobsearch-result]'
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
                            "h2 a, h3 a, [data-testid='jobTitle'], .title"
                        )
                        title = (await title_el.inner_text()).strip() if title_el else ""

                        company_el = await card.query_selector(
                            "[data-testid='company'], .company, [class*='company-name']"
                        )
                        company = (await company_el.inner_text()).strip() if company_el else ""

                        loc_el = await card.query_selector(
                            "[data-testid='jobLocation'], .location, [class*='location']"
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
                "#jobDescription, [data-testid='jobDescription'], "
                ".job-description, [class*='JobDescription']"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("Monster detail error: %s", exc)
        return listing
