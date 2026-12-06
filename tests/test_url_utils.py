import unittest
from unittest.mock import patch

from integrations.matches_log import get_all_touched_urls
from integrations.url_utils import canonical_job_url, resolve_tracking_job_url


class CanonicalJobUrlTests(unittest.TestCase):
    def test_removes_tracking_and_normalizes_host_path_and_query(self):
        self.assertEqual(
            canonical_job_url("https://www.Example.com/jobs/123/?utm_source=x&language=en&ref=board#apply"),
            "https://example.com/jobs/123?language=en",
        )

    def test_rejects_invalid_and_non_http_urls(self):
        self.assertEqual(canonical_job_url("/jobs/123"), "")
        self.assertEqual(canonical_job_url("ftp://example.com/jobs/123"), "")

    def test_sheet_seen_urls_are_canonicalized(self):
        with patch(
            "integrations.gsheets.get_all_rows",
            return_value=[
                {"url": "https://www.example.com/jobs/123?utm_source=feed"},
                {"url": "https://example.com/jobs/456?source=employer"},
                {"url": "not-a-url"},
            ],
        ):
            self.assertEqual(
                get_all_touched_urls(),
                {
                    "https://example.com/jobs/123",
                    "https://example.com/jobs/456?source=employer",
                },
            )

    def test_resolves_known_job_tracker_through_normal_https_redirects(self):
        class Response:
            def __init__(self, status_code, location=None):
                self.status_code = status_code
                self.headers = {"location": location} if location else {}

        class Client:
            def __init__(self, **kwargs): self.responses = iter((
                Response(302, "https://www.jobware.de/job/robotics-123"),
                Response(200),
            ))
            def __enter__(self): return self
            def __exit__(self, *_args): pass
            def get(self, _url): return next(self.responses)

        with patch("httpx.Client", Client):
            resolved = resolve_tracking_job_url("https://jmmst.com/redirect/123")

        self.assertEqual(resolved, "https://www.jobware.de/job/robotics-123")

    def test_tracker_resolution_rejects_non_https_redirect_targets(self):
        class Response:
            status_code = 302
            headers = {"location": "http://127.0.0.1/admin"}

        class Client:
            def __init__(self, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *_args): pass
            def get(self, _url): return Response()

        original = "https://jmmst.com/redirect/123"
        with patch("httpx.Client", Client):
            self.assertEqual(resolve_tracking_job_url(original), original)

    def test_tracker_resolution_follows_script_redirect_page_without_rendering_it(self):
        class Response:
            def __init__(self, status_code, location=None, text=""):
                self.status_code = status_code
                self.headers = {"location": location} if location else {}
                self.text = text

        class Client:
            def __init__(self, **kwargs): self.responses = iter((
                Response(200, text=(
                    '<script>window.location.replace("https://de.talent.com/redirect?id=123")</script>'
                )),
                Response(302, "https://www.jobware.de/job/robotics-123"),
                Response(200),
            ))
            def __enter__(self): return self
            def __exit__(self, *_args): pass
            def get(self, _url): return next(self.responses)

        with patch("httpx.Client", Client):
            resolved = resolve_tracking_job_url("https://jmmst.com/redirect/123")

        self.assertEqual(resolved, "https://www.jobware.de/job/robotics-123")


if __name__ == "__main__":
    unittest.main()
