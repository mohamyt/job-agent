import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from integrations.email_reader import EmailReader
from job_applier import applypilot_adapter

APPLYPILOT_TOOLS = ROOT / "job_applier" / "vendor" / "applypilot" / "tools"
if str(APPLYPILOT_TOOLS) not in sys.path:
    sys.path.insert(0, str(APPLYPILOT_TOOLS))
import autopilot as applypilot


class GmailVerificationParsingTests(unittest.TestCase):
    def test_extracts_labeled_german_code_from_html_without_matching_markup_numbers(self):
        body = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            '<style>.x { color: #555555; }</style></head><body>'
            '<p>Geben Sie den Code in das Anmelde-Formular ein, um Ihre E-Mail '
            'Adresse zu verifizieren und Ihr Benutzerkonto zu aktivieren.</p>'
            '<div>481726</div><p>Tel. 05251/5401-0</p></body></html>'
        )

        self.assertEqual(EmailReader()._extract_code(body), "481726")

    def test_extracts_confirmation_link_from_html_anchor(self):
        body = '<a href="https://jobs.example.test/confirm?token=abc">E-Mail bestätigen</a>'

        self.assertEqual(
            EmailReader()._extract_link(body),
            "https://jobs.example.test/confirm?token=abc",
        )

    def test_gmail_search_includes_german_registration_terms(self):
        now_ms = int(datetime.now().timestamp() * 1000)
        message = {
            "internal_date": now_ms,
            "subject": "Ihre Registrierung für Mein Jobware",
            "body": "Geben Sie den Code in das Anmelde-Formular ein: 481726",
        }
        reader = EmailReader(email_addr="candidate@example.com", provider="gmail_api")
        with patch("integrations.gmail_api.search_messages", return_value=[message]) as search:
            self.assertEqual(reader._scan(), ("481726", None))

        query = search.call_args.args[0]
        self.assertIn("registrierung", query)
        self.assertIn("verifizieren", query)

    def test_applypilot_uses_the_active_site_host_to_match_a_german_code_email(self):
        now_ms = int(datetime.now().timestamp() * 1000)
        message = {
            "internal_date": now_ms,
            "from": "Mein Jobware <noreply@jobware.de>",
            "subject": "Ihre Registrierung für Mein Jobware",
            "body": "Geben Sie den Code in das Anmelde-Formular ein: 481726",
        }
        with patch.object(applypilot, "_gmail_api_recent", return_value=[message]) as search:
            code = applypilot._imap_fetch_code(
                {"email": {"provider": "gmail_api"}},
                prefer="ISIOS GmbH",
                prefer_host="www.jobware.de",
            )

        self.assertEqual(code, "481726")
        self.assertIn("registrierung", search.call_args.args[0])

    def test_applypilot_matches_german_verification_code_to_the_active_site_host(self):
        now_ms = int(datetime.now().timestamp() * 1000)
        message = {
            "internal_date": now_ms,
            "from": "Mein Jobware <noreply@jobware.de>",
            "subject": "Ihre Registrierung für Mein Jobware",
            "body": "Geben Sie den Code in das Anmelde-Formular ein: 481726",
        }
        with patch.object(applypilot, "_gmail_api_recent", return_value=[message]) as search:
            code = applypilot._imap_fetch_code(
                {"email": {"provider": "gmail_api"}},
                prefer="ISIOS GmbH",
                prefer_host="www.jobware.de",
            )

        self.assertEqual(code, "481726")
        self.assertIn("registrierung", search.call_args.args[0])


class JobSpecificTermsApprovalTests(unittest.TestCase):
    def test_detects_kempten_terms_gate_from_required_consent_copy(self):
        class Body:
            def inner_text(self, timeout=None):
                return (
                    "Nutzungsbedingungen. Um mit der Bewerbung fortfahren zu können, müssen Sie die Hinweise "
                    "gelesen und diesen zugestimmt haben. Hiermit bestätige ich, die Nutzungsbedingungen "
                    "gelesen zu haben und stimme diesen zu."
                )

        class Page:
            def locator(self, selector): return Body()

        self.assertTrue(applypilot_adapter._terms_agreement_copy_present(Page()))

    def test_privacy_notice_without_terms_agreement_is_not_blocked(self):
        class Body:
            def inner_text(self, timeout=None):
                return "Datenschutzhinweise zur Verarbeitung personenbezogener Daten."

        class Page:
            def locator(self, selector): return Body()

        self.assertFalse(applypilot_adapter._terms_agreement_copy_present(Page()))

    def test_terms_are_checked_only_for_an_exactly_authorized_job_url(self):
        class Control:
            def __init__(self, label):
                self.label = label
                self.checked = False
                self.clicked = False

            def evaluate(self, _script):
                return self.label

            def is_checked(self):
                return self.checked

            def check(self, timeout=None):
                self.checked = True

            def click(self, timeout=None):
                self.clicked = True
                self.checked = not self.checked

        class Controls:
            def __init__(self, items): self.items = items
            def count(self): return len(self.items)
            def nth(self, index): return self.items[index]

        class Page:
            def __init__(self, controls): self.controls = controls
            def locator(self, _selector): return Controls(self.controls)

        url = "https://www.stepstone.de/stellenangebote--kempten-123.html"
        job = {"url": url, "_job_agent_original_url": url}
        control = Control("Hiermit bestätige ich, die Nutzungsbedingungen gelesen zu haben und stimme diesen zu.")

        with patch.dict("os.environ", {"JOB_AGENT_TERMS_APPROVED_URLS": url}), \
             patch.object(applypilot_adapter, "_TERMS_APPROVAL_USED_URLS", set()):
            self.assertTrue(applypilot_adapter._accept_job_specific_terms(Page([control]), job, {}))

        self.assertTrue(control.checked)

    def test_unapproved_terms_stay_unchecked(self):
        class Control:
            checked = False
            def evaluate(self, _script):
                return "I agree to the Terms of Use"
            def is_checked(self): return self.checked
            def check(self, timeout=None): self.checked = True
            def click(self, timeout=None): self.checked = True

        class Controls:
            def count(self): return 1
            def nth(self, _index): return control

        class Page:
            def locator(self, _selector): return Controls()

        control = Control()
        with patch.dict("os.environ", {"JOB_AGENT_TERMS_APPROVED_URLS": ""}), \
             patch.object(applypilot_adapter, "_TERMS_APPROVAL_USED_URLS", set()):
            accepted = applypilot_adapter._accept_job_specific_terms(
                Page(), {"url": "https://www.stepstone.de/other-job"}, {},
            )

        self.assertFalse(accepted)
        self.assertFalse(control.checked)


class ConfirmedApplicationAnswerTests(unittest.TestCase):
    def test_confirmed_kempten_answers_are_mapped_without_generalizing_employment(self):
        cfg = {
            "profile": {},
            "apply": {"answers": {
                "bavaria_state_employment": "Yes",
                "disability_status_sgb_ix": "Yes",
            }},
        }
        self.assertEqual(
            applypilot.offline_answer("Waren Sie bereits beim Freistaat Bayern beschäftigt?", ["Ja", "Nein"], cfg),
            "Ja",
        )
        self.assertEqual(
            applypilot.offline_answer("Liegt eine Schwerbehinderung oder Gleichstellung gemäß SGB IX vor?", ["Ja", "Nein"], cfg),
            "Ja",
        )
        referral_cfg = {"profile": {"job_source": "StepStone"}, "apply": {"answers": {"referral_source": "StepStone"}}}
        self.assertEqual(
            applypilot.offline_answer("Wie haben Sie von unserer Ausschreibung erfahren?", ["LinkedIn", "StepStone", "Website"], referral_cfg),
            "StepStone",
        )
        self.assertIsNone(
            applypilot.offline_answer("Have you ever been employed by another employer?", ["Yes", "No"], cfg)
        )


if __name__ == "__main__":
    unittest.main()
