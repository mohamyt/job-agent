"""Shared JobListing dataclass used by all non-LinkedIn scrapers."""
from dataclasses import dataclass

import aiohttp
from bs4 import BeautifulSoup


_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
}


async def fetch_html(url: str, *, timeout: int = 20) -> str:
    """Fetch a public search page using a normal browser user agent."""
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(headers=_HTTP_HEADERS, timeout=client_timeout) as session:
        async with session.get(url) as response:
            response.raise_for_status()
            return await response.text(errors="replace")


@dataclass
class JobListing:
    title: str = ""
    company: str = ""
    location: str = ""
    url: str = ""
    description: str = ""
    platform: str = ""
    is_easy_apply: bool = False
    posted: str = ""
    apply_url: str = ""
