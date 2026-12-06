import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from job_seeker.searcher import _run_linkedin


class LinkedInGuestSearchTests(unittest.TestCase):
    def test_guest_feed_runs_without_attempting_login(self):
        scraper = SimpleNamespace(login=AsyncMock())
        ctx = SimpleNamespace(config=object())

        with patch("job_seeker.searcher.LinkedInScraper", return_value=scraper), \
             patch("job_seeker.searcher._run_platform", new=AsyncMock(return_value=(1, 0, 0, 5))) as run:
            result = asyncio.run(_run_linkedin(ctx))

        self.assertEqual(result, (1, 0, 0, 5))
        run.assert_awaited_once_with(scraper, "LinkedIn", ctx)
        scraper.login.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
