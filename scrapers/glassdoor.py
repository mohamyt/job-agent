"""
Glassdoor Germany scraper.
Glassdoor aggressively blocks automation — results may be limited.
Requires GLASSDOOR_EMAIL and GLASSDOOR_PASSWORD in .env for full access.
"""
import asyncio
import logging
from typing import AsyncGenerator
from urllib.parse import quote_plus

from playwright.async_api import Page

from .base import LightBrowserScraper
from .common import JobListing

logger = logging.getLogger("scraper.glassdoor")
_PLATFORM = "Glassdoor"


class GlassdoorScraper(LightBrowserScraper):
    profile_name = "glassdoor_profile"
    BASE = "https://www.glassdoor.de"

    async def login(self, page: Page) -> bool:
        email = getattr(self.config, "GLASSDOOR_EMAIL", "")
        password = getattr(self.config, "GLASSDOOR_PASSWORD", "")
        if not email or not password:
            return False
        try:
            await page.goto(
                f"{self.BASE}/profile/login_input.htm",
                wait_until="domcontentloaded",
                timeout=30_000,
            )
            await asyncio.sleep(2)
            await self.dismiss_cookie_banner(page)

            if await page.query_selector('[data-test="user-menu"]'):
                return True

            await self.safe_fill(page, '#userEmail, input[name="email"]', email)
            await self.safe_click(page, 'button[type="submit"], [data-test="email-form-btn"]')
            await asyncio.sleep(1)
            await self.safe_fill(page, '#userPassword, input[name="password"]', password)
            await self.safe_click(page, 'button[type="submit"], [data-test="password-form-btn"]')
            await asyncio.sleep(3)
            return True
        except Exception as exc:
            logger.warning("Glassdoor login error: %s", exc)
            return False

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 3
    ) -> AsyncGenerator[JobListing, None]:
        page = await self.new_page()
        seen: set[str] = set()

        await self.login(page)

        try:
            for page_num in range(max_pages):
                loc = "deutschland"
                kw_slug = keyword.lower().replace(" ", "-")
                kw_start = len(loc) + 1
                kw_end = kw_start + len(kw_slug)
                url = (
                    f"{self.BASE}/Job/{loc}-{kw_slug}-jobs"
                    f"-SRCH_IL.0,{len(loc)}_IN96_KO{kw_start},{kw_end}.htm"
                    f"?p={page_num + 1}"
                )
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                    await asyncio.sleep(3)
                    await self.dismiss_cookie_banner(page)
                    # Close sign-up modal if present
                    close_btn = await page.query_selector(
                        '[alt="Close"], .modal_closeIcon, [data-test="close-icon"]'
                    )
                    if close_btn:
                        await close_btn.click()
                        await asyncio.sleep(1)
                except Exception as exc:
                    logger.warning("Glassdoor nav error p%d: %s", page_num, exc)
                    break

                cards = await page.query_selector_all(
                    'li[data-test="jobListing"], [data-id^="job-listing-"], '
                    'article[class*="JobCard"], li[class*="react-job-listing"]'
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
                            '[data-test="job-title"], a[class*="jobTitle"], '
                            'h3, [class*="title"]'
                        )
                        title = (await title_el.inner_text()).strip() if title_el else ""

                        company_el = await card.query_selector(
                            '[data-test="employer-name"], [class*="employer"], '
                            '[class*="company"]'
                        )
                        company = (await company_el.inner_text()).strip() if company_el else ""

                        loc_el = await card.query_selector(
                            '[data-test="emp-location"], [class*="location"]'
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
            # Close modal
            close_btn = await page.query_selector('[alt="Close"], .modal_closeIcon')
            if close_btn:
                await close_btn.click()
                await asyncio.sleep(1)
            desc_el = await page.query_selector(
                '[class*="jobDescriptionContent"], [data-test="description"], '
                '[class*="JobDescription"]'
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception as exc:
            logger.debug("Glassdoor detail error: %s", exc)
        return listing
