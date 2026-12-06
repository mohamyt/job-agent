"""Academic Positions scraper."""
import asyncio
import logging
from typing import AsyncGenerator

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing

logger = logging.getLogger("scraper.academic_positions")
_PLATFORM = "Academic Positions"


class AcademicPositionsScraper(LightBrowserScraper):
    profile_name = "academic_profile"
    BASE = "https://academicpositions.com"

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        page = await self.new_page()
        seen: set[str] = set()
        for page_num in range(max_pages):
            try:
                url = f"{self.BASE}/de/jobs/country/germany?page={page_num + 1}"
                await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                await asyncio.sleep(1.5)
                await self.dismiss_cookie_banner(page)
            except Exception as exc:
                logger.warning("AcademicPositions request error p%d: %s", page_num, exc)
                break
            links = await page.query_selector_all('a[href*="/de/ad/"]')
            if not links:
                break
            for link in links:
                href = await link.get_attribute("href") or ""
                title = (await link.inner_text()).strip()
                if not href or not title:
                    continue
                job_url = href if href.startswith("http") else self.BASE + href
                if job_url in seen:
                    continue
                seen.add(job_url)
                card = await link.evaluate_handle("e => e.closest('article, li, [class*=job], [class*=Job]') || e.parentElement")
                text = (await card.evaluate("e => e.innerText")).strip() if card else title
                heading = await link.query_selector("h4, h3, h2")
                if heading:
                    title = (await heading.inner_text()).strip()
                company_el = await card.query_selector(".employee-name, [class*=employer-name]") if card else None
                company = (await company_el.inner_text()).strip() if company_el else ""
                yield JobListing(title=title, company=company, location="Germany", url=job_url,
                                 description=text[:1800], platform=_PLATFORM)
            await self.human_delay()
        await page.close()

    async def get_job_details(self, page: Page, listing: JobListing) -> JobListing:
        if page is None:
            return listing
        try:
            await page.goto(listing.url, wait_until="domcontentloaded", timeout=30_000)
            await asyncio.sleep(2)
            desc_el = await page.query_selector(
                ".job-description, [class*='Description'], [class*='JobContent'], "
                ".content-body"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("AcademicPositions detail error: %s", exc)
        return listing
