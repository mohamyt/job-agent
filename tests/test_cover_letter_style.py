import unittest
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

from docx import Document

from job_applier.cover_letter import (
    _plain_text, _style_violations, _tailored_point, generate_cover_letter,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _synthetic_template(path: Path) -> Path:
    document = Document()
    document.add_paragraph("[date]")
    document.add_paragraph("Dear [hiring person name],")
    document.add_paragraph("I am applying for the [position] role at [company].")
    document.add_paragraph("Relevant strengths for [Company]:")
    document.add_paragraph("[some short tailored list]")
    document.add_paragraph("Relevant evidence for [Company] as [role]:")
    document.add_paragraph("I value clear technical communication and careful testing.")
    document.add_paragraph("Contact: candidate@example.com")
    document.save(path)
    return path


class CoverLetterStyleTests(unittest.TestCase):
    def test_style_checker_matches_prohibited_words_as_whole_words(self):
        self.assertIn("can", _style_violations("I can apply."))
        self.assertNotIn("can", _style_violations("Company robotics role."))
        self.assertIn("em dash", _style_violations("Short sentence — then another."))
        for word in ("navigating", "landscape", "stark", "testament"):
            with self.subTest(word=word):
                self.assertIn(word, _style_violations(f"A {word} view."))

    def test_synthetic_template_is_style_compliant_and_keeps_job_placeholders(self):
        with tempfile.TemporaryDirectory() as folder:
            template = _synthetic_template(Path(folder) / "template.docx")
            text = _plain_text(Document(str(template)))
        self.assertEqual(_style_violations(text), [])
        self.assertIn("[position]", text)
        self.assertIn("[some short tailored list]", text)
        self.assertIn("[date]", text)

    def test_generator_fills_current_template_and_date_without_style_violations(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as output_dir:
            template = _synthetic_template(Path(output_dir) / "template.docx")
            with patch("job_applier.cover_letter._document_page_count", return_value=1), patch("job_applier.cover_letter._export_pdf"):
                path, text = generate_cover_letter(
                    "Robotics Engineer", "Example Company", "Robotics and controls role.",
                    {"experience": [], "projects": [], "skills": [], "email": "candidate@example.com", "application_email": "candidate+jobs@example.com"}, template,
                    Path(output_dir),
                )
            self.assertIsNotNone(path)
            self.assertEqual(_style_violations(text), [])
            self.assertIn(date.today().strftime("%m/%d/%Y"), text)
            self.assertNotIn("[", text)
            self.assertIn("candidate+jobs@example.com", text)
            self.assertNotIn("candidate@example.com", text)

    def test_generator_handles_public_listing_with_no_company_name(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as output_dir:
            template = _synthetic_template(Path(output_dir) / "template.docx")
            with patch("job_applier.cover_letter._document_page_count", return_value=1), patch("job_applier.cover_letter._export_pdf"):
                path, text = generate_cover_letter(
                    "Research Engineer", "", "Public-sector research role.", {}, template,
                    Path(output_dir),
                )
            self.assertIsNotNone(path)
            self.assertEqual(_style_violations(text), [])
            self.assertIn("role.", text)
            self.assertIn("Relevant strengths:", text)
            self.assertIn("Relevant evidence for the Research Engineer role", text)
            self.assertNotIn("at .", text)
            self.assertNotIn("for :", text)
            self.assertNotIn("[]", text)

    def test_tailored_point_uses_explicit_project_evidence(self):
        text = _tailored_point(
            "Data Engineer", "Example Company", "Python data pipelines",
            {"projects": [{"title": "Data pipeline", "summary": "Built a Python data pipeline that reduced processing time by 30 percent."}]},
            "", "",
        )
        self.assertEqual(text, "Data pipeline Built a Python data pipeline that reduced processing time by 30 percent")

    def test_empty_profile_does_not_invent_tailored_evidence(self):
        self.assertEqual(_tailored_point("Computer Vision Engineer", "Example Company", "", {}, "", ""), "")

    def test_job_identifiers_keep_acronyms_without_style_false_positives(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as output_dir:
            template = _synthetic_template(Path(output_dir) / "template.docx")
            with patch("job_applier.cover_letter._document_page_count", return_value=1), patch("job_applier.cover_letter._export_pdf"):
                path, text = generate_cover_letter(
                    "IT Systems Engineer*in — Robotics; AI?",
                    "Company #1*",
                    "Robotics and controls role.",
                    {},
                    template,
                    Path(output_dir),
                )
            self.assertIsNotNone(path)
            self.assertEqual(_style_violations(text.replace("IT Systems Engineerin, Robotics, AI", "")), [])
            self.assertIn("IT Systems Engineerin, Robotics, AI", text)
            self.assertNotIn("*", text)
            self.assertNotIn("—", text)
            self.assertNotIn(";", text)
            self.assertNotIn("#", text)

    def test_generator_rejects_and_removes_a_multi_page_cover_letter(self):
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT) as output_dir:
            template = _synthetic_template(Path(output_dir) / "template.docx")
            with patch("job_applier.cover_letter._document_page_count", return_value=2), patch("job_applier.cover_letter._export_pdf"):
                path, text = generate_cover_letter(
                    "Robotics Engineer", "Example Company", "Robotics role.", {},
                    template, Path(output_dir),
                )
            self.assertIsNone(path)
            self.assertEqual(text, "")
            self.assertEqual(list(Path(output_dir).glob("cover_letter_*.docx")), [])


if __name__ == "__main__":
    unittest.main()
