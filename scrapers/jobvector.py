"""Jobvector scraper — tech/engineering focus, Germany."""
import asyncio
import logging
from typing import AsyncGenerator
from urllib.parse import quote_plus

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing

logger = logging.getLogger("scraper.jobvector")
_PLATFORM = "Jobvector"


class JobvectorScraper(LightBrowserScraper):
    profile_name = "jobvector_profile"
    BASE = "https://www.jobvector.de"

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        page = await self.new_page()
        seen: set[str] = set()

        try:
            for page_num in range(max_pages):
                kw_slug = keyword.lower().replace(" ", "+")
                loc_slug = (
                    "deutschland" if location.strip().casefold() in {"germany", "de"}
                    else location.lower()
                )
                url = (
                    f"{self.BASE}/jobs/{kw_slug}/{loc_slug}/"
                    + (f"?page={page_num + 1}" if page_num > 0 else "")
                )
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                    await asyncio.sleep(2)
                    await self.dismiss_cookie_banner(page)
                except Exception as exc:
                    logger.warning("Jobvector nav error p%d: %s", page_num, exc)
                    break

                cards = await page.query_selector_all(
                    ".jv-job-list-row, .job-item, article[itemtype*='JobPosting'], "
                    "[class*='job-result']"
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
                            "h2, h3, [itemprop='title'], [class*='title']"
                        )
                        title = (await title_el.inner_text()).strip() if title_el else ""

                        company_el = await card.query_selector(
                            "[itemprop='hiringOrganization'], [class*='company'], "
                            "[class*='employer']"
                        )
                        company = (await company_el.inner_text()).strip() if company_el else ""

                        loc_el = await card.query_selector(
                            "[itemprop='jobLocation'], [class*='location'], [class*='city']"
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
                "[itemprop='description'], .job-description, #job-description, "
                "[class*='JobDescription']"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("Jobvector detail error: %s", exc)
        return listing
