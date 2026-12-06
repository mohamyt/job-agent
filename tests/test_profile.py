import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.profile import apply_confirmed_profile
from agent.cv_parser import parse_cv_local
import agent.cv_parser as cv_parser


class ConfirmedProfileTests(unittest.TestCase):
    def test_completion_merges_into_dict_education_and_tolerates_string_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "confirmed.json"
            path.write_text(json.dumps({"education_completion": [{
                "degree": "Master of Science in Engineering",
                "status": "completed",
                "completion_date": "June 2020",
            }]}), encoding="utf-8")
            profile = {"education": [
                "Master of Science in Engineering, Example University",
                {"degree": "Master of Science in Engineering", "school": "Example University"},
            ]}

            result = apply_confirmed_profile(profile, path)

        self.assertEqual(result["education"][0], "Master of Science in Engineering, Example University")
        self.assertEqual(result["education"][1]["status"], "completed")
        self.assertEqual(result["education"][1]["completion_date"], "June 2020")
        self.assertEqual(result["education_completion"][0]["status"], "completed")

    def test_local_cv_parser_extracts_phone_from_fontawesome_contact_line(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "CV.tex"
            path.write_text(
                r"\textbf{Test Candidate}\\\faPhone~+49 1234 567890",
                encoding="utf-8",
            )
            profile = parse_cv_local(path)

        self.assertEqual(profile["phone"], "+49 1234 567890")

    def test_local_cv_parser_uses_applicant_contact_and_ignores_reference_phones(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "CV.tex"
            path.write_text(
                r"\newcommand{\cvloc}{Example City, Germany +1 555 0100}"
                "\n\\section*{References}\n"
                r"\faPhone~+49 1111 2222333\n\faPhone~+49 4444 5555926",
                encoding="utf-8",
            )
            profile = parse_cv_local(path)

        self.assertEqual(profile["phone"], "+1 555 0100")

    def test_deepseek_parser_falls_back_to_phone_explicitly_in_local_cv(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "CV.tex"
            path.write_text(
                r"\textbf{Test Candidate}\\\faPhone~+49 1234 567890",
                encoding="utf-8",
            )
            with patch.object(cv_parser, "_profile_cache", None), patch(
                "agent.llm.call_text",
                return_value='{"name":"Test Candidate","email":"","phone":""}',
            ):
                profile = cv_parser.parse_cv(path, "test-key", "test-model")

        self.assertEqual(profile["phone"], "+49 1234 567890")


if __name__ == "__main__":
    unittest.main()
