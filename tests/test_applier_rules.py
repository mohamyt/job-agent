import asyncio
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from job_applier.applier import (
    _is_stale, _posted_at, _run_form_engine, application_goal_progress,
    eligible_application_rows,
)


class ApplierEligibilityTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 11, 12, 0)
        self.config = SimpleNamespace(APPLY_DELAY_HOURS=24, MAX_JOB_AGE_HOURS=144, MIN_MATCH_SCORE=0.65)
        self.base = {
            "date_saved": (self.now - timedelta(hours=36)).isoformat(),
            "platform": "Other",
            "title": "Robotics Engineer",
            "employment_type": "Full-time",
            "url": "https://jobs.example.com/view/123?utm_source=feed",
            "score": "80",
            "status": "Pending",
            "manual_apply": "FALSE",
            "automatic_apply": "FALSE",
            "reject_failure": "FALSE",
            "pending action": "FALSE",
        }

    def row(self, **changes):
        return {**self.base, **changes}

    def test_goal_counts_failure_in_denominator_and_deduplicates_success(self):
        success = self.row(
            url="https://jobs.example.com/view/123",
            automatic_apply="TRUE",
            status="Applied",
        )
        duplicate = self.row(url="https://jobs.example.com/view/123?trk=public_jobs")
        failed = self.row(url="https://jobs.example.com/view/456", reject_failure="TRUE", status="Error")
        pending = self.row(url="https://jobs.example.com/view/789", **{"pending action": "TRUE"})
        manual = self.row(url="https://jobs.example.com/view/987", manual_apply="TRUE")
        rejection_checkbox_only = self.row(url="https://jobs.example.com/view/345", reject_failure="TRUE")
        student = self.row(url="https://jobs.example.com/view/654", title="Werkstudent Robotics")
        thesis = self.row(url="https://jobs.example.com/view/655", title="Thesis Driving Scenario Quality Assessment")

        self.assertEqual(
            application_goal_progress([duplicate, success, failed, pending, manual, student, thesis, rejection_checkbox_only], self.config, self.now),
            (1, 6, 1 / 6),
        )

    def test_automatic_checkbox_without_applied_status_is_not_a_success(self):
        inconsistent = self.row(
            url="https://jobs.example.com/view/456",
            automatic_apply="TRUE",
            reject_failure="TRUE",
            status="Error",
        )
        self.assertEqual(
            application_goal_progress([inconsistent], self.config, self.now),
            (0, 1, 0.0),
        )


    def test_eligibility_ignores_reject_failure_and_obeys_other_flags(self):
        mature = self.row(url="https://jobs.example.com/view/200")
        too_new = self.row(
            url="https://jobs.example.com/view/201",
            date_saved=(self.now - timedelta(hours=23)).isoformat(),
        )
        low_score = self.row(url="https://jobs.example.com/view/202", score="64")
        rejected = self.row(url="https://jobs.example.com/view/203", reject_failure="TRUE")
        prior_error = self.row(
            url="https://jobs.example.com/view/205",
            status="Error",
            reject_failure="TRUE",
        )
        duplicate_valid = self.row(url="https://jobs.example.com/view/204", platform="Other")
        duplicate_unsupported = self.row(url="https://jobs.example.com/view/204", platform="Unsupported")
        blocked_wrong_route = self.row(url="https://jobs.example.com/view/206", status="Blocked")
        closed_but_still_in_window = self.row(
            url="https://jobs.example.com/view/207",
            status="Closed",
        )

        eligible = eligible_application_rows(
            [too_new, low_score, rejected, prior_error, duplicate_unsupported, duplicate_valid, mature,
             blocked_wrong_route, closed_but_still_in_window],
            self.config,
            self.now,
        )
        self.assertEqual(
            {row["url"] for row in eligible},
            {mature["url"], duplicate_valid["url"], rejected["url"], prior_error["url"],
             },
        )
        self.assertEqual(application_goal_progress([blocked_wrong_route], self.config, self.now), (0, 1, 0.0))
        self.assertEqual(application_goal_progress([closed_but_still_in_window], self.config, self.now), (0, 1, 0.0))

    def test_confirmed_closed_or_wrong_route_rows_are_not_retried(self):
        closed = self.row(url="https://jobs.example.com/closed", status="Closed")
        blocked = self.row(url="https://jobs.example.com/wrong-route", status="Blocked")
        self.assertEqual(eligible_application_rows([closed, blocked], self.config, self.now), [])

    def test_jobmesh_redirects_and_linkedin_listings_are_attempted(self):
        jobmesh_redirect = self.row(
            platform="JobMESH",
            url="https://jmmst.com/123",
            reject_failure="TRUE",
            status="Needs Manual Apply",
        )
        linkedin_easy_apply = self.row(
            platform="LinkedIn",
            url="https://www.linkedin.com/jobs/view/456",
            easy_apply="Yes",
        )
        supported_external = self.row(
            platform="LinkedIn",
            url="https://www.linkedin.com/jobs/view/789",
            easy_apply="No",
        )

        self.assertEqual(
            application_goal_progress(
                [jobmesh_redirect, linkedin_easy_apply, supported_external],
                self.config,
                self.now,
            ),
            (0, 3, 0.0),
        )
        self.assertEqual(
            {row["url"] for row in eligible_application_rows(
                [jobmesh_redirect, linkedin_easy_apply, supported_external],
                self.config,
                self.now,
            )},
            {jobmesh_redirect["url"], linkedin_easy_apply["url"], supported_external["url"]},
        )

    def test_mature_needs_manual_apply_rows_are_retried_and_counted(self):
        manual_only = self.row(
            url="https://jobs.example.com/view/manual-only",
            status="Needs Manual Apply",
            reject_failure="TRUE",
        )
        self.assertEqual(
            application_goal_progress([manual_only], self.config, self.now),
            (0, 1, 0.0),
        )
        self.assertEqual(eligible_application_rows([manual_only], self.config, self.now), [manual_only])

    def test_pending_action_and_reject_failure_columns_do_not_block_jobs(self):
        pending_action = self.row(
            url="https://jobs.example.com/view/pending-action",
            status="Pending Action",
            reject_failure="TRUE",
            **{"pending action": "TRUE"},
        )
        self.assertEqual(
            application_goal_progress([pending_action], self.config, self.now),
            (0, 1, 0.0),
        )
        self.assertEqual(eligible_application_rows([pending_action], self.config, self.now), [pending_action])

    def test_fresh_pending_jobs_are_prioritized_before_retries(self):
        blocked = self.row(
            url="https://jobs.example.com/view/blocked",
            date_saved=(self.now - timedelta(days=7)).isoformat(),
            status="Pending Action",
        )
        pending = self.row(
            url="https://jobs.example.com/view/pending",
            date_saved=(self.now - timedelta(days=2)).isoformat(),
            status="Pending",
        )
        retryable_error = self.row(
            url="https://jobs.example.com/view/error",
            status="Error",
        )

        self.assertEqual(
            eligible_application_rows([blocked, retryable_error, pending], self.config, self.now),
            [pending, retryable_error],
        )

    def test_jobs_more_than_144_hours_old_are_stale_by_posted_date(self):
        stale = self.row(
            url="https://jobs.example.com/view/stale-posted",
            posted=(self.now - timedelta(hours=145)).isoformat(),
        )
        recent = self.row(
            url="https://jobs.example.com/view/recent-posted",
            posted=(self.now - timedelta(hours=143)).isoformat(),
        )

        self.assertEqual(
            application_goal_progress([stale, recent], self.config, self.now),
            (0, 1, 0.0),
        )
        self.assertEqual(
            eligible_application_rows([stale, recent], self.config, self.now),
            [recent],
        )

    def test_goal_excludes_stale_successes_without_reapplying_them(self):
        old_success = self.row(
            url="https://jobs.example.com/view/old-success",
            posted=(self.now - timedelta(hours=145)).isoformat(),
            automatic_apply="TRUE", status="Applied",
        )
        recent_success = self.row(
            url="https://jobs.example.com/view/recent-success",
            automatic_apply="TRUE", status="Applied",
        )
        pending = self.row(url="https://jobs.example.com/view/pending")
        self.assertEqual(
            application_goal_progress([old_success, recent_success, pending], self.config, self.now),
            (1, 2, 0.5),
        )
        self.assertEqual(eligible_application_rows([old_success, recent_success, pending], self.config, self.now), [pending])

    def test_stale_age_falls_back_to_sheet_saved_at_when_posted_is_blank(self):
        stale_unknown_posted = self.row(
            url="https://jobs.example.com/view/stale-unknown-posted",
            date_saved=(self.now - timedelta(hours=145)).isoformat(),
        )
        recent_unknown_posted = self.row(
            url="https://jobs.example.com/view/recent-unknown-posted",
            date_saved=(self.now - timedelta(hours=36)).isoformat(),
        )

        self.assertEqual(
            application_goal_progress([stale_unknown_posted, recent_unknown_posted], self.config, self.now),
            (0, 1, 0.0),
        )
        self.assertEqual(
            eligible_application_rows([stale_unknown_posted, recent_unknown_posted], self.config, self.now),
            [recent_unknown_posted],
        )

    def test_relative_posted_age_is_parsed_conservatively(self):
        stale = self.row(url="https://jobs.example.com/view/old-relative", posted="Vor 7 Tagen veröffentlicht")
        recent = self.row(url="https://jobs.example.com/view/new-relative", posted="Vor 2 Tagen veröffentlicht")
        self.assertEqual(application_goal_progress([stale, recent], self.config, self.now), (0, 1, 0.0))

    def test_month_and_year_posted_ages_are_parsed_as_stale(self):
        for posted in ("6 months ago", "Vor 6 Monaten veröffentlicht", "2 years ago", "Vor 2 Jahren"):
            row = self.row(posted=posted)
            with self.subTest(posted=posted):
                self.assertIsNotNone(_posted_at(row, self.now))
                self.assertTrue(_is_stale(row, self.config, self.now))

    def test_rows_older_than_six_days_are_excluded_even_if_retried(self):
        stale = self.row(
            status="Stale",
            date_saved=(self.now - timedelta(days=7)).isoformat(),
        )
        self.assertEqual(application_goal_progress([stale], self.config, self.now), (0, 0, 0.0))
        self.assertEqual(eligible_application_rows([stale], self.config, self.now), [])

    def test_explicit_stale_status_excludes_listing_even_when_posted_date_is_missing(self):
        stale = self.row(
            status="Stale",
            posted="",
            date_saved=(self.now - timedelta(hours=36)).isoformat(),
        )
        self.assertTrue(_is_stale(stale, self.config, self.now))
        self.assertEqual(application_goal_progress([stale], self.config, self.now), (0, 0, 0.0))
        self.assertEqual(eligible_application_rows([stale], self.config, self.now), [])

    def test_interrupted_applying_status_is_retryable(self):
        interrupted = self.row(
            url="https://jobs.example.com/view/interrupted",
            status="Applying",
        )
        untouched = self.row(
            url="https://jobs.example.com/view/untouched",
            status="Pending",
        )
        self.assertEqual(
            eligible_application_rows([untouched, interrupted], self.config, self.now),
            [interrupted, untouched],
        )

    def test_unsupported_platform_status_remains_in_goal_denominator(self):
        unsupported = self.row(status="Unsupported")
        self.assertEqual(application_goal_progress([unsupported], self.config, self.now), (0, 1, 0.0))

    def test_already_applied_site_rows_are_not_retried_or_counted_as_automatic(self):
        already_applied = self.row(status="Already Applied")
        self.assertEqual(application_goal_progress([already_applied], self.config, self.now), (0, 1, 0.0))
        self.assertEqual(eligible_application_rows([already_applied], self.config, self.now), [])
        self.assertEqual(eligible_application_rows([already_applied], self.config, self.now), [])

    def test_closed_expired_and_invalid_statuses_remain_in_goal_denominator(self):
        rows = [
            self.row(url="https://jobs.example.com/closed", status="Closed"),
            self.row(url="https://jobs.example.com/expired", status="Expired"),
            self.row(url="https://jobs.example.com/invalid", status="Invalid URL"),
        ]
        self.assertEqual(application_goal_progress(rows, self.config, self.now), (0, 3, 0.0))

    def test_reject_failure_flag_and_rejected_status_do_not_remove_active_job_from_denominator(self):
        rejected = self.row(
            url="https://jobs.example.com/view/rejected",
            reject_failure="TRUE",
            status="Rejected",
        )
        self.assertEqual(application_goal_progress([rejected], self.config, self.now), (0, 1, 0.0))

    def test_linkedin_hosted_listing_is_eligible_for_local_saved_account_login(self):
        external = self.row(
            platform="LinkedIn",
            url="https://www.linkedin.com/jobs/view/123?utm_source=feed",
            easy_apply="No",
        )
        self.assertEqual(
            {row["url"] for row in eligible_application_rows([external], self.config, self.now)},
            {external["url"]},
        )

    def test_previously_unsupported_linkedin_listing_is_retried(self):
        external = self.row(
            platform="LinkedIn", url="https://auth.linkedin.com/jobs/view/123",
            status="Unsupported", easy_apply="Yes",
        )
        self.assertEqual(eligible_application_rows([external], self.config, self.now), [external])

    def test_linkedin_sourced_job_with_external_application_url_remains_eligible(self):
        external = self.row(
            platform="LinkedIn",
            url="https://careers.example.com/jobs/robotics-engineer",
            easy_apply="No",
        )
        self.assertEqual(
            eligible_application_rows([external], self.config, self.now),
            [external],
        )

    def test_explicit_foreign_location_is_not_applicable_or_counted(self):
        foreign = self.row(location="Oosterhout, Noord-Brabant, Netherlands")
        self.assertEqual(eligible_application_rows([foreign], self.config, self.now), [])
        self.assertEqual(application_goal_progress([foreign], self.config, self.now), (0, 1, 0.0))

    def test_explicit_authorization_conflict_in_reasoning_is_not_counted(self):
        foreign = self.row(
            location="Zwaring + 0 weitere",
            reasoning="The location (Austria) is outside the candidate's confirmed work authorization.",
        )
        self.assertEqual(eligible_application_rows([foreign], self.config, self.now), [])
        self.assertEqual(application_goal_progress([foreign], self.config, self.now), (0, 1, 0.0))


class FormEngineDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_sync_engine_timeout_closes_agent_browser_and_returns_failure(self):
        config = SimpleNamespace(
            APPLICATION_FORM_TIMEOUT_SECONDS=1200,
            EMAIL_APPLICATIONS_ENABLED=False,
            SESSIONS_DIR="C:/job-agent/sessions",
        )

        async def fail_on_deadline(awaitable, timeout):
            awaitable.close()
            raise asyncio.TimeoutError

        with (
            patch("job_applier.applypilot_adapter.apply_job", return_value=None),
            patch("job_applier.applier.asyncio.wait_for", new=fail_on_deadline),
            patch("job_applier.applier._terminate_agent_browser_sessions", return_value=2) as terminate,
        ):
            result = await _run_form_engine(
                "https://jobs.example.com/post", config=config,
            )

        self.assertEqual(result.status, "failed")
        self.assertIn("20-minute time limit", result.message)
        terminate.assert_called_once_with(config)


if __name__ == "__main__":
    unittest.main()
