import json
import unittest
from unittest.mock import patch

from job_seeker.job_matcher import score_job
from job_seeker.role_filters import (
    conflicts_with_confirmed_work_authorization,
    is_outside_confirmed_work_country,
    is_unrequested_student_role,
)
from job_seeker.searcher import _is_unrequested_student_role
from scrapers.indeed import JobListing


class StudentRoleFilterTests(unittest.TestCase):
    def test_invalid_api_scores_are_rejected_without_a_listing_exception(self):
        responses = [None, [], {}, {"score": None}, {"score": True},
                     {"score": "NaN"}, {"score": "Infinity"}, {"score": 70}]
        for response in responses:
            with self.subTest(response=response), patch(
                "job_seeker.job_matcher.llm.call_text_system", return_value=json.dumps(response)
            ):
                score, _reason, accepted = score_job(
                    "Robotics Engineer", "Test", "Python and robotics software",
                    {}, .65, "test", "test",
                )
                self.assertEqual(score, 0.0)
                self.assertFalse(accepted)

    def test_only_explicit_foreign_country_locations_are_rejected(self):
        self.assertTrue(is_outside_confirmed_work_country("Oosterhout, Noord-Brabant, Netherlands"))
        self.assertTrue(is_outside_confirmed_work_country("Zürich, Schweiz"))
        self.assertFalse(is_outside_confirmed_work_country("Darmstadt, Germany"))
        self.assertFalse(is_outside_confirmed_work_country("Germany, Remote"))
        self.assertFalse(is_outside_confirmed_work_country("Remote"))
        self.assertFalse(is_outside_confirmed_work_country("Darmstadt"))
        for location in ("in Wuppertal", "in Wietmarschen-Lohne", "in Südliches Baden-Württemberg", "in Willstätt"):
            with self.subTest(location=location):
                self.assertFalse(is_outside_confirmed_work_country(location))
        self.assertTrue(is_outside_confirmed_work_country("Bengaluru, IN"))
        self.assertTrue(is_outside_confirmed_work_country("Amsterdam, NL"))
        self.assertTrue(conflicts_with_confirmed_work_authorization(
            "The location (Austria) is outside the candidate's confirmed work authorization."
        ))
        self.assertFalse(conflicts_with_confirmed_work_authorization(
            "Working language and authorization details are unknown."
        ))

    def test_thesis_position_is_rejected_before_external_scoring(self):
        with patch("job_seeker.job_matcher.llm.call_text_system") as scorer:
            result = score_job(
                "Thesis Driving Scenario Quality Assessment (f/m/x)",
                "BMW AG",
                "A 6-month thesis position in driving-scenario quality assessment.",
                {"employment_types": ["full-time", "part-time"]},
                0.65,
                "unused-test-key",
                "unused-test-model",
            )

        self.assertEqual(result[0], 0.0)
        self.assertFalse(result[2])
        scorer.assert_not_called()

    def test_searcher_rejects_thesis_and_german_degree_thesis_titles(self):
        profile = {"employment_types": ["full-time", "part-time"]}
        for title in ("Thesis Driving Scenario Quality Assessment", "Masterarbeit Robotik"):
            with self.subTest(title=title):
                self.assertTrue(_is_unrequested_student_role(JobListing(title=title), profile))

    def test_regular_doctoral_research_role_is_not_mistaken_for_student_placement(self):
        self.assertFalse(is_unrequested_student_role("Student Researcher, PhD", employment_type="Full-time"))


if __name__ == "__main__":
    unittest.main()
