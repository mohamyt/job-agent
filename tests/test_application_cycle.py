import asyncio
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from integrations.console_bot import ConsoleJobAgent
from job_applier.applier import run_application_cycle
from job_seeker.searcher import SearcherState


class ApplicationCycleStateTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://jobs.example.com/robotics-role"
        self.row = {
            # Mature past the 24-hour apply delay while remaining safely inside
            # the 144-hour stale cutoff (an exact 6-day fixture crosses the
            # strict stale boundary during the test run).
            "date_saved": (datetime.now() - timedelta(days=2)).isoformat(),
            "platform": "Example Board",
            "title": "Robotics Engineer",
            "company": "Example GmbH",
            "location": "Example City, Germany",
            "url": self.url,
            "score": "85%",
            "employment_type": "Full-time",
            "status": "Pending",
            "manual_apply": "FALSE",
            "automatic_apply": "FALSE",
            "reject_failure": "FALSE",
            "pending action": "FALSE",
            "description_snippet": "Robotics software role.",
        }
        self.config = SimpleNamespace(
            MIN_MATCH_SCORE=0.65,
            APPLY_DELAY_HOURS=24,
            ALTER_CV_BEFORE_APPLY=False,
            ALTER_COVER_LETTER_BEFORE_APPLY=False,
            APPLICATION_EMAIL="candidate+jobs@example.com",
            CV_PDF=Path("application_documents/CV.pdf"),
            CV_TEX=Path("application_documents/CV.tex"),
            DOCUMENTS_DIR=Path("application_documents"),
            COVER_LETTER_TEMPLATE=Path("application_documents/templates/cover_letter_template_revised.docx"),
            GENERATED_DOCUMENTS_DIR=Path("application_documents/generated/cover_letters"),
            DEEPSEEK_API_KEY="authorized-test-key",
            AI_MODEL="deepseek-chat",
        )
        self.state = SearcherState(mode="controller")
        self.bot = ConsoleJobAgent(self.config, self.state)

    def run_cycle(self, result):
        with (
            patch("job_applier.applier.get_all_rows", side_effect=[[self.row], [self.row]]),
            patch("job_applier.applier._write_sheet_snapshot", side_effect=["start-snapshot", "final-snapshot"]),
            patch("integrations.external_ai_authorization.application_forms_authorized", return_value=True),
            patch("job_applier.applypilot_adapter.apply_job", return_value=result),
            patch("job_applier.applier.update_status") as update_status,
            patch("job_applier.applier.update_application_flags") as update_flags,
        ):
            asyncio.run(run_application_cycle(self.config, self.state, {"name": "Test Candidate"}, self.bot))
        return update_status, update_flags

    def test_confirmed_submission_checks_only_automatic_apply(self):
        result = SimpleNamespace(
            status="applied", message="Confirmed", pending_action=False,
            registration_detected=False,
        )
        status, flags = self.run_cycle(result)
        flags.assert_called_once_with(self.url, automatic_apply=True)
        status.assert_any_call(self.url, "Applied")
        self.assertEqual(self.state.jobs_applied_total, 1)

    def test_user_action_sets_pending_without_marking_success_or_failure(self):
        result = SimpleNamespace(
            status="pending_action", message="Additional information is required.",
            pending_action=True, registration_detected=False,
        )
        status, flags = self.run_cycle(result)
        flags.assert_called_once_with(self.url, automatic_apply=False)
        status.assert_any_call(self.url, "Pending Action")
        self.assertEqual(self.state.jobs_applied_total, 0)

    def test_unconfirmed_failure_leaves_reject_failure_unchecked(self):
        result = SimpleNamespace(
            status="failed", message="No submission confirmation.",
            pending_action=False, registration_detected=False,
        )
        _status, flags = self.run_cycle(result)
        flags.assert_called_once_with(self.url, automatic_apply=False)
        self.assertEqual(self.state.jobs_applied_total, 0)

    def test_account_pending_row_keeps_status_without_writing_checkbox(self):
        result = SimpleNamespace(
            status="pending_action", message="Sign-in is required on the application site.",
            pending_action=True, registration_detected=False,
            account_domain="apply.example.com",
        )
        status, flags = self.run_cycle(result)
        status.assert_any_call(self.url, "Pending Action")
        flags.assert_called_once_with(self.url, automatic_apply=False)

    def test_generic_unsupported_result_is_terminal_and_not_an_application_failure(self):
        result = SimpleNamespace(
            status="unsupported", message="LinkedIn sign-in is unsupported.",
            pending_action=False, registration_detected=False,
        )
        status, flags = self.run_cycle(result)
        status.assert_any_call(self.url, "Unsupported")
        flags.assert_called_once_with(self.url, automatic_apply=False)

    def test_site_reported_prior_application_does_not_count_as_automatic(self):
        result = SimpleNamespace(
            status="already_applied",
            message="XING shows that an application already exists.",
            pending_action=False,
            registration_detected=False,
        )
        status, flags = self.run_cycle(result)
        status.assert_any_call(self.url, "Already Applied")
        flags.assert_called_once_with(self.url, automatic_apply=False)
        self.assertEqual(self.state.jobs_applied_total, 0)


if __name__ == "__main__":
    unittest.main()
