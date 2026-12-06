import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from job_applier.email_apply_adapter import _send_message, email_application_details
from job_applier.outlook_graph import OutlookAuthorizationRequired


class EmailApplicationAdapterTests(unittest.TestCase):
    def test_gmail_api_sends_from_base_mailbox_with_application_alias_reply_to(self):
        with TemporaryDirectory() as folder:
            cv = Path(folder) / "CV.pdf"
            letter = Path(folder) / "Anschreiben.docx"
            cv.write_bytes(b"cv")
            letter.write_bytes(b"letter")
            config = SimpleNamespace(
                APPLICATION_EMAIL="candidate+jobs@example.com",
                EMAIL_ADDRESS="candidate@example.com",
                EMAIL_PROVIDER="gmail_api",
            )
            with patch("job_applier.email_apply_adapter.send_gmail_message") as send_gmail:
                _send_message(
                    config, recipient="jobs@example.org", title="Robotics Engineer",
                    company="Example Company", candidate_name="Alex Example", language="en",
                    cv_path=cv, cover_letter_path=letter,
                )
            send_gmail.assert_called_once()
            args = send_gmail.call_args.kwargs
            self.assertEqual(args["sender_email"], "candidate@example.com")
            self.assertEqual(args["reply_to"], "candidate+jobs@example.com")
            self.assertEqual(args["attachments"], [(cv, "CV.pdf"), (letter, "Cover letter.docx")])

    def test_requires_explicit_email_application_instruction_and_unique_recipient(self):
        body = "Wir freuen uns auf Ihre Bewerbung per E-Mail. Kontakt: jobs@petkus.com"
        anchors = [{"text": "jobs@petkus.com", "href": "https://mailto:jobs@petkus.com"}]
        self.assertEqual(email_application_details(body, anchors), ("jobs@petkus.com", "de"))

    def test_german_application_address_is_detected_when_the_copy_omits_email_word(self):
        body = "Bitte sende uns Deine Bewerbung an personal@industrialdynamics.de oder rufe uns an."
        self.assertEqual(
            email_application_details(body, []),
            ("personal@industrialdynamics.de", "de"),
        )

    def test_does_not_infer_email_route_from_contact_address_alone(self):
        self.assertIsNone(email_application_details(
            "Contact us at jobs@petkus.com.",
            [{"text": "jobs@petkus.com", "href": "mailto:jobs@petkus.com"}],
        ))

    def test_ambiguous_addresses_do_not_trigger_an_email_application(self):
        body = "Send your application by email. HR: jobs@example.com, press@example.com"
        anchors = [
            {"text": "jobs@example.com", "href": "mailto:jobs@example.com"},
            {"text": "press@example.com", "href": "mailto:press@example.com"},
        ]
        self.assertIsNone(email_application_details(body, anchors))

    def test_sends_only_to_explicit_recipient_with_cv_and_template_letter(self):
        with TemporaryDirectory() as folder:
            cv = Path(folder) / "CV.pdf"
            letter = Path(folder) / "Anschreiben.docx"
            cv.write_bytes(b"cv")
            letter.write_bytes(b"letter")
            class FakeSMTP:
                def __enter__(self): return self
                def __exit__(self, *_args): return None
                def login(self, username, password): self.login_args = (username, password)
                def send_message(self, message): self.message = message; return {}

            fake_smtp = FakeSMTP()
            config = SimpleNamespace(
                APPLICATION_EMAIL="candidate+ajob@gmail.com",
                EMAIL_ADDRESS="candidate@gmail.com",
                EMAIL_APP_PASSWORD="local-secret",
                EMAIL_PROVIDER="gmail_smtp",
            )
            with patch("job_applier.email_apply_adapter.smtplib.SMTP_SSL", return_value=fake_smtp):
                _send_message(
                    config,
                    recipient="jobs@petkus.com",
                    title="Machine Learning Engineer",
                    company="PETKUS",
                    candidate_name="Candidate Name",
                    language="de",
                    cv_path=cv,
                    cover_letter_path=letter,
                )

            self.assertEqual(fake_smtp.login_args, ("candidate@gmail.com", "local-secret"))
            self.assertEqual(fake_smtp.message["To"], "jobs@petkus.com")
            self.assertIn("candidate+ajob@gmail.com", fake_smtp.message["From"])
            self.assertEqual([part.get_filename() for part in fake_smtp.message.iter_attachments()], ["CV.pdf", "Cover letter.docx"])

    def test_outlook_application_uses_graph_and_warm_style_with_reply_alias(self):
        with TemporaryDirectory() as folder:
            cv = Path(folder) / "CV.pdf"
            letter = Path(folder) / "Anschreiben.docx"
            cv.write_bytes(b"cv")
            letter.write_bytes(b"letter")
            config = SimpleNamespace(
                APPLICATION_EMAIL="candidate+jobs@example.com",
                EMAIL_PROVIDER="outlook_graph",
                OUTLOOK_SENDER_EMAIL="candidate@example.com",
            )
            with patch("job_applier.email_apply_adapter.send_graph_message") as send_graph:
                _send_message(
                    config,
                    recipient="jobs@example.org",
                    title="Robotics Engineer",
                    company="Example Company",
                    candidate_name="Alex Example",
                    language="en",
                    cv_path=cv,
                    cover_letter_path=letter,
                )

            send_graph.assert_called_once()
            args = send_graph.call_args.kwargs
            self.assertEqual(args["recipient"], "jobs@example.org")
            self.assertEqual(args["reply_to"], "candidate+jobs@example.com")
            self.assertEqual(args["attachments"], [(cv, "CV.pdf"), (letter, "Cover letter.docx")])
            self.assertIn("Thank you for taking the time", args["body"])
            self.assertIn("Warm regards", args["body"])
            self.assertIn("candidate+jobs@example.com", args["body"])

    def test_missing_outlook_authorization_is_not_replaced_with_gmail(self):
        with TemporaryDirectory() as folder:
            cv = Path(folder) / "CV.pdf"
            letter = Path(folder) / "Anschreiben.docx"
            cv.write_bytes(b"cv")
            letter.write_bytes(b"letter")
            config = SimpleNamespace(
                APPLICATION_EMAIL="candidate+jobs@example.com",
                EMAIL_PROVIDER="outlook_graph",
                OUTLOOK_SENDER_EMAIL="candidate@example.com",
                EMAIL_ADDRESS="candidate@gmail.com",
                EMAIL_APP_PASSWORD="must-not-be-used",
            )
            with patch(
                "job_applier.email_apply_adapter.send_graph_message",
                side_effect=OutlookAuthorizationRequired("Outlook is not connected."),
            ), patch("job_applier.email_apply_adapter.smtplib.SMTP_SSL") as smtp:
                with self.assertRaises(OutlookAuthorizationRequired):
                    _send_message(
                        config,
                        recipient="jobs@example.org",
                        title="Robotics Engineer",
                        company="Example Company",
                        candidate_name="Alex Example",
                        language="en",
                        cv_path=cv,
                        cover_letter_path=letter,
                    )
            smtp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
