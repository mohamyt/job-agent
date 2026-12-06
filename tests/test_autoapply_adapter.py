import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from job_applier.autoapply_adapter import _NoPrompt, _profile, supports_url


class AutoApplyAdapterTests(unittest.TestCase):
    def test_only_routes_direct_supported_ats_urls(self):
        self.assertTrue(supports_url("https://boards.greenhouse.io/acme/jobs/123"))
        self.assertTrue(supports_url("https://jobs.lever.co/acme/abc"))
        self.assertFalse(supports_url("https://www.linkedin.com/jobs/view/123"))
        self.assertFalse(supports_url("https://notgreenhouse.io/jobs/123"))
        self.assertFalse(supports_url("https://careers.example.com/jobs/123"))

    def test_profile_uses_application_alias_and_leaves_us_authorization_unknown(self):
        config = SimpleNamespace(
            APPLICATION_EMAIL="candidate+jobs@example.com",
            DOCUMENTS_DIR=None,
        )
        profile = _profile(
            {
                "name": "Test Applicant",
                "phone": "",
                "education": [],
                "experience": [],
                "projects": [],
                "skills": {},
            },
            config,
        )
        self.assertEqual(profile.personal.email, "candidate+jobs@example.com")
        self.assertIsNone(profile.work_authorization.authorized_to_work_us)
        self.assertIsNone(profile.work_authorization.requires_sponsorship_now)

    def test_diligent_mode_waits_for_cli_or_discord_submit_reply(self):
        class ApplicationAborted(Exception):
            def __init__(self, status, message):
                self.status = status
                self.message = message

        api = SimpleNamespace(
            ApplicationAborted=ApplicationAborted,
            JobStatus=SimpleNamespace(PENDING_INPUT="pending_input"),
        )
        bot = SimpleNamespace(ask_user=AsyncMock(return_value="SUBMIT"))
        hitl = _NoPrompt(api, bot=bot, review=True)
        job = SimpleNamespace(role="Robotics Engineer", company="Example GmbH", url="https://example.com/job")

        decision = asyncio.run(hitl.confirm_submit(None, job, []))

        self.assertEqual(decision, "submit")
        bot.ask_user.assert_awaited_once()

    def test_diligent_mode_stops_without_explicit_submit_reply(self):
        class ApplicationAborted(Exception):
            def __init__(self, status, message):
                self.status = status
                self.message = message

        api = SimpleNamespace(
            ApplicationAborted=ApplicationAborted,
            JobStatus=SimpleNamespace(PENDING_INPUT="pending_input"),
        )
        bot = SimpleNamespace(ask_user=AsyncMock(return_value="skip"))
        hitl = _NoPrompt(api, bot=bot, review=True)
        job = SimpleNamespace(role="Robotics Engineer", company="Example GmbH", url="https://example.com/job")

        with self.assertRaises(ApplicationAborted):
            asyncio.run(hitl.confirm_submit(None, job, []))


if __name__ == "__main__":
    unittest.main()
