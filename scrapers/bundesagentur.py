"""
Bundesagentur für Arbeit scraper — public REST API.
Endpoint: https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/jobs
Auth: client-credentials OAuth via https://rest.arbeitsagentur.de/oauth/token
Client ID / Secret are public (used by the BA's own job portal).
"""
import asyncio
import logging
import base64
from typing import AsyncGenerator
from urllib.parse import quote

import aiohttp

from .common import JobListing

logger = logging.getLogger("scraper.bundesagentur")

_API      = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs"
_DETAIL   = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/jobdetails/{refnr}"
_JOB_URL  = "https://www.arbeitsagentur.de/jobsuche/jobdetail/{refnr}"
_PLATFORM = "Bundesagentur für Arbeit"

_API_KEY = "jobboerse-jobsuche"


class BundesagenturScraper:
    def __init__(self, config):
        self.config = config

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def human_delay(self) -> None:
        await asyncio.sleep(1.0)

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        page_size = 25
        # BA search expects the German country spelling; "Germany" returns
        # an empty result set even though it is the same country.
        query_location = "Deutschland" if location.strip().casefold() == "germany" else location
        headers = {"X-API-Key": _API_KEY, "Accept": "application/json"}
        async with aiohttp.ClientSession(headers=headers) as session:
            for page in range(max_pages):
                params = {
                    "was": keyword,
                    "wo": query_location,
                    "page": page + 1,
                    "size": page_size,
                    "zeitarbeit": "false",
                }
                try:
                    async with session.get(
                        _API, params=params, headers=headers,
                        timeout=aiohttp.ClientTimeout(total=20),
                    ) as resp:
                        if resp.status != 200:
                            logger.warning(
                                "Bundesagentur API status %d for %r", resp.status, keyword
                            )
                            break
                        data = await resp.json(content_type=None)
                except Exception as exc:
                    logger.warning("Bundesagentur page %d error: %s", page, exc)
                    break

                listings = data.get("ergebnisliste") or []
                if not listings:
                    break

                for item in listings:
                    refnr   = item.get("referenznummer", "")
                    title   = item.get("stellenangebotsTitel", "")
                    company = item.get("firma", "")
                    locations = item.get("stellenlokationen") or []
                    address = (locations[0].get("adresse") or {}) if locations else {}
                    ort     = address.get("ort", "")
                    plz     = address.get("plz", "")
                    loc     = f"{ort} {plz}".strip()
                    url     = _JOB_URL.format(refnr=quote(refnr, safe=""))
                    posted  = item.get("datumErsteVeroeffentlichung", "")

                    yield JobListing(
                        title=title,
                        company=company,
                        location=loc,
                        url=url,
                        platform=_PLATFORM,
                        posted=posted,
                    )

                if len(listings) < page_size:
                    break
                await self.human_delay()

    async def get_job_details(self, page, listing: JobListing) -> JobListing:
        refnr = listing.url.split("/")[-1]
        encoded_refnr = base64.b64encode(refnr.encode("utf-8")).decode("ascii")
        async with aiohttp.ClientSession() as session:
            try:
                async with session.get(
                    _DETAIL.format(refnr=quote(encoded_refnr, safe="")),
                    headers={"X-API-Key": _API_KEY, "Accept": "application/json"},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        listing.description = (
                            data.get("stellenangebotsBeschreibung")
                            or data.get("stellenbeschreibung") or ""
                        )
            except Exception as exc:
                logger.debug("Bundesagentur detail fetch failed: %s", exc)
        return listing
