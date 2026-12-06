import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from job_seeker.searcher import _CycleCtx, _run_platform, SearcherState
from scrapers.indeed import JobListing


class _UnavailableDetailScraper:
    search_only = True

    def __init__(self, status):
        self.status = status
        self.detail_calls = 0

    async def search_jobs(self, keyword, location):
        for job_key in ("0123456789abcdef", "fedcba9876543210"):
            yield JobListing(
                title="Robotics Engineer",
                company="Example GmbH",
                url=f"https://de.indeed.com/viewjob?jk={job_key}",
            )

    async def get_job_details(self, page, listing):
        self.detail_calls += 1
        listing.detail_http_status = self.status
        return listing


class _TrackingVariantScraper(_UnavailableDetailScraper):
    async def search_jobs(self, keyword, location):
        for url in (
            "https://www.example.com/jobs/123?utm_source=feed",
            "https://example.com/jobs/123?ref=board",
        ):
            yield JobListing(title="Robotics Engineer", company="Example GmbH", url=url)


class _SameTitleDifferentUrlsScraper:
    search_only = True

    def __init__(self):
        self.detail_calls = 0

    async def search_jobs(self, keyword, location):
        for job_key in ("opening-1", "opening-2"):
            yield JobListing(
                title="Robotics Engineer",
                company="Example GmbH",
                url=f"https://example.com/jobs/{job_key}",
            )

    async def get_job_details(self, page, listing):
        self.detail_calls += 1
        listing.description = "Robotics engineering role."
        listing.detail_http_status = None
        return listing

    async def human_delay(self):
        return None


class ScraperCoverageTests(unittest.TestCase):
    def _run(self, status):
        config = SimpleNamespace(
            SCRAPER_TIME_LIMIT_SECONDS=30,
            SEARCH_KEYWORDS=["robotics"],
            SEARCH_LOCATION="Germany",
        )
        state = SearcherState()
        context = _CycleCtx(
            config=config,
            state=state,
            profile={},
            bot=SimpleNamespace(),
            already_seen=set(),
            dedup_lock=asyncio.Lock(),
            notify_lock=asyncio.Lock(),
        )
        scraper = _UnavailableDetailScraper(status)
        return asyncio.run(_run_platform(scraper, "Indeed", context)), state, scraper

    def test_blocked_detail_does_not_add_or_score_job_but_counts_search_card(self):
        result, state, scraper = self._run(403)
        self.assertEqual(result, (0, 1, 0, 1))
        self.assertEqual(state.jobs_skipped_today, 1)
        self.assertEqual(scraper.detail_calls, 1)

    def test_missing_job_detail_does_not_satisfy_coverage(self):
        result, state, scraper = self._run(404)
        self.assertEqual(result, (0, 2, 0, 0))
        self.assertEqual(state.jobs_skipped_today, 2)
        self.assertEqual(scraper.detail_calls, 2)

    def test_tracking_parameter_variants_are_deduplicated_before_detail_fetch(self):
        config = SimpleNamespace(
            SCRAPER_TIME_LIMIT_SECONDS=30,
            SEARCH_KEYWORDS=["robotics"],
            SEARCH_LOCATION="Germany",
        )
        state = SearcherState()
        context = _CycleCtx(
            config=config,
            state=state,
            profile={},
            bot=SimpleNamespace(),
            already_seen=set(),
            dedup_lock=asyncio.Lock(),
            notify_lock=asyncio.Lock(),
        )
        scraper = _TrackingVariantScraper(403)
        result = asyncio.run(_run_platform(scraper, "Example", context))
        self.assertEqual(result, (0, 1, 0, 1))
        self.assertEqual(scraper.detail_calls, 1)

    def test_same_company_and_title_with_distinct_urls_are_kept(self):
        config = SimpleNamespace(
            SCRAPER_TIME_LIMIT_SECONDS=30,
            SEARCH_KEYWORDS=["robotics"],
            SEARCH_LOCATION="Germany",
            MIN_MATCH_SCORE=0.65,
            DEEPSEEK_API_KEY="",
            AI_MODEL="test",
        )
        state = SearcherState()
        context = _CycleCtx(
            config=config,
            state=state,
            profile={},
            bot=SimpleNamespace(notify=lambda *_args, **_kwargs: asyncio.sleep(0)),
            already_seen=set(),
            dedup_lock=asyncio.Lock(),
            notify_lock=asyncio.Lock(),
        )
        scraper = _SameTitleDifferentUrlsScraper()
        with patch("job_seeker.searcher.score_job", return_value=(0.75, "good match", True)), \
             patch("job_seeker.searcher.log_match"):
            result = asyncio.run(_run_platform(scraper, "Example", context))
        self.assertEqual(result, (2, 0, 0, 2))
        self.assertEqual(scraper.detail_calls, 2)


if __name__ == "__main__":
    unittest.main()
