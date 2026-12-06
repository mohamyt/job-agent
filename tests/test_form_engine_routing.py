import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from job_applier.applier import _run_form_engine


class FormEngineRoutingTests(unittest.TestCase):
    def test_email_applications_are_not_inspected_or_sent_by_default(self):
        expected = SimpleNamespace(status="failed", message="no web form")
        with (
            patch("job_applier.email_apply_adapter.apply_if_email_requested", new_callable=AsyncMock) as email_apply,
            patch("job_applier.autoapply_adapter.supports_url", return_value=True),
            patch("job_applier.autoapply_adapter.apply_job", new_callable=AsyncMock, return_value=expected),
        ):
            result = asyncio.run(_run_form_engine(
                "https://boards.greenhouse.io/acme/jobs/123",
                title="Engineer",
                config=SimpleNamespace(EMAIL_APPLICATIONS_ENABLED=False),
            ))

        self.assertIs(result, expected)
        email_apply.assert_not_awaited()

    def test_enabled_email_route_uses_email_adapter(self):
        expected = SimpleNamespace(status="applied")
        with (
            patch("job_applier.email_apply_adapter.apply_if_email_requested", new_callable=AsyncMock, return_value=expected) as email_apply,
            patch("job_applier.autoapply_adapter.supports_url") as supports_url,
        ):
            result = asyncio.run(_run_form_engine(
                "https://boards.greenhouse.io/acme/jobs/123",
                title="Engineer",
                config=SimpleNamespace(EMAIL_APPLICATIONS_ENABLED=True),
            ))

        self.assertIs(result, expected)
        email_apply.assert_awaited_once()
        supports_url.assert_not_called()

    def test_direct_greenhouse_page_uses_autoapply_adapter(self):
        expected = SimpleNamespace(status="applied")
        bot = object()
        with (
            patch("job_applier.autoapply_adapter.supports_url", return_value=True),
            patch("job_applier.autoapply_adapter.apply_job", new_callable=AsyncMock, return_value=expected) as apply,
        ):
            result = asyncio.run(_run_form_engine(
                "https://boards.greenhouse.io/acme/jobs/123", title="Engineer", bot=bot,
            ))

        self.assertIs(result, expected)
        apply.assert_awaited_once_with(
            url="https://boards.greenhouse.io/acme/jobs/123",
            title="Engineer",
        )

    def test_other_pages_use_applypilot_adapter_in_a_worker_thread(self):
        expected = SimpleNamespace(status="applied")
        bot = object()
        with (
            patch("job_applier.autoapply_adapter.supports_url", return_value=False),
            patch("job_applier.applypilot_adapter.apply_job", return_value=expected) as apply,
        ):
            result = asyncio.run(_run_form_engine(
                "https://jobs.example.com/role", title="Engineer", bot=bot,
            ))

        self.assertIs(result, expected)
        apply.assert_called_once_with(
            url="https://jobs.example.com/role",
            title="Engineer",
        )

    def test_jobmesh_tracker_is_resolved_before_form_engine_selection(self):
        expected = SimpleNamespace(status="pending_action", message="login required")
        resolved = "https://www.jobware.de/job/robotics-123"
        with (
            patch("job_applier.applier.resolve_tracking_job_url", return_value=resolved) as resolve,
            patch("job_applier.autoapply_adapter.supports_url", return_value=False),
            patch("job_applier.applypilot_adapter.apply_job", return_value=expected) as apply,
        ):
            result = asyncio.run(_run_form_engine(
                "https://jmmst.com/redirect/123", title="Robotics Engineer",
            ))

        self.assertIs(result, expected)
        resolve.assert_called_once_with("https://jmmst.com/redirect/123")
        apply.assert_called_once_with(url=resolved, title="Robotics Engineer")

    def test_xing_pages_use_agent_apply_and_drop_discord_callback(self):
        expected = SimpleNamespace(status="applied")
        bot = object()
        with patch("job_applier.agent_apply_adapter.apply_job", return_value=expected) as apply:
            result = asyncio.run(_run_form_engine(
                "https://www.xing.com/jobs/munich/robotics-engineer",
                title="Robotics Engineer",
                bot=bot,
            ))

        self.assertIs(result, expected)
        apply.assert_called_once_with(
            url="https://www.xing.com/jobs/munich/robotics-engineer",
            title="Robotics Engineer",
        )

    def test_xing_blank_form_uses_applypilot_fallback(self):
        first = SimpleNamespace(status="failed", message="no-application-form: no visible form fields found")
        fallback = SimpleNamespace(status="applied", message="confirmed")
        with (
            patch("job_applier.agent_apply_adapter.apply_job", return_value=first) as agent_apply,
            patch("job_applier.applypilot_adapter.apply_job", return_value=fallback) as applypilot,
        ):
            result = asyncio.run(_run_form_engine(
                "https://www.xing.com/jobs/munich/robotics-engineer",
                title="Robotics Engineer",
            ))

        self.assertIs(result, fallback)
        agent_apply.assert_called_once()
        applypilot.assert_called_once()


if __name__ == "__main__":
    unittest.main()
