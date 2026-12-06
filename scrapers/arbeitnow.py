"""
Arbeitnow scraper — uses the free public JSON API.
https://www.arbeitnow.com/api/job-board-api
No browser required.
"""
import asyncio
import logging
from typing import AsyncGenerator

import aiohttp

from .common import JobListing

logger = logging.getLogger("scraper.arbeitnow")

_BASE = "https://www.arbeitnow.com/api/job-board-api"
_PLATFORM = "Arbeitnow"


class ArbeitnowScraper:
    def __init__(self, config):
        self.config = config

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def human_delay(self) -> None:
        await asyncio.sleep(1.5)

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        kw_terms = [term for term in keyword.lower().split() if term]
        loc_lower = location.lower()
        fallback: list[JobListing] = []

        async with aiohttp.ClientSession() as session:
            for page in range(1, max_pages + 1):
                try:
                    async with session.get(
                        _BASE,
                        params={"page": page},
                        timeout=aiohttp.ClientTimeout(total=20),
                        headers={"Accept": "application/json"},
                    ) as resp:
                        if resp.status != 200:
                            break
                        data = await resp.json()
                except Exception as exc:
                    logger.warning("Arbeitnow page %d error: %s", page, exc)
                    break

                jobs = data.get("data", [])
                if not jobs:
                    break

                matched_any = False
                for job in jobs:
                    title = job.get("title", "")
                    company = job.get("company_name", "")
                    loc = job.get("location", "")
                    slug = job.get("slug", "")
                    url = f"https://www.arbeitnow.com/jobs/{slug}" if slug else job.get("url", "")
                    description = job.get("description", "")
                    tags = [t.lower() for t in job.get("tags", [])]
                    remote = job.get("remote", False)
                    created = job.get("created_at", "")

                    # location filter (loose — many Arbeitnow jobs are remote/Germany-wide)
                    loc_ok = (
                        loc_lower in loc.lower()
                        or remote
                        or "germany" in loc.lower()
                        or "deutschland" in loc.lower()
                        or loc_lower in ("germany", "deutschland", "de")
                    )
                    if not loc_ok:
                        continue

                    listing = JobListing(
                        title=title,
                        company=company,
                        location=loc,
                        url=url,
                        description=description,
                        platform=_PLATFORM,
                        is_easy_apply=False,
                        posted=str(created),
                    )

                    searchable = (title + " " + " ".join(tags)).lower()
                    if all(term in searchable for term in kw_terms):
                        matched_any = True
                        yield listing
                    elif len(fallback) < 3:
                        fallback.append(listing)

                # The API only provides a general feed, not server-side keyword
                # search. If the current page has no keyword hit, return a few
                # region-compatible posts so the seeker can score them itself.
                if page == 1 and not matched_any and fallback:
                    for listing in fallback:
                        yield listing
                    return

                if len(jobs) < 10:
                    break
                await self.human_delay()

    async def get_job_details(self, page, listing: JobListing) -> JobListing:
        # Description is already in the API response
        return listing
