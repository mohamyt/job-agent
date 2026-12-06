import base64
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from job_applier.outlook_graph import (
    OutlookAuthorizationRequired,
    _verify_account_email,
    access_token,
    send_graph_message,
)


class OutlookGraphTests(unittest.TestCase):
    def test_missing_client_id_stops_before_network_auth(self):
        with self.assertRaisesRegex(OutlookAuthorizationRequired, "OUTLOOK_CLIENT_ID"):
            access_token(SimpleNamespace(OUTLOOK_CLIENT_ID=""))

    def test_sign_in_account_must_match_requested_outlook_sender(self):
        self.assertEqual(_verify_account_email("candidate@example.com", "candidate@example.com"), "candidate@example.com")
        with self.assertRaises(OutlookAuthorizationRequired):
            _verify_account_email("someone-else@outlook.com", "candidate@example.com")

    def test_graph_send_uses_outlook_me_with_attachments_and_reply_alias(self):
        with TemporaryDirectory() as folder:
            cv = Path(folder) / "CV.pdf"
            letter = Path(folder) / "cover.docx"
            cv.write_bytes(b"resume")
            letter.write_bytes(b"letter")
            response = Mock(status_code=202)
            with patch("job_applier.outlook_graph.access_token", return_value="local-token"), \
                 patch("httpx.post", return_value=response) as post:
                send_graph_message(
                    SimpleNamespace(),
                    recipient="jobs@example.org",
                    subject="Application: Robotics Engineer",
                    body="Hello Hiring Team",
                    reply_to="candidate+jobs@example.com",
                    attachments=[cv, letter],
                )

            kwargs = post.call_args.kwargs
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer local-token")
            message = kwargs["json"]["message"]
            self.assertEqual(message["toRecipients"][0]["emailAddress"]["address"], "jobs@example.org")
            self.assertEqual(message["replyTo"][0]["emailAddress"]["address"], "candidate+jobs@example.com")
            self.assertEqual(message["body"]["content"], "Hello Hiring Team")
            self.assertEqual(message["body"]["contentType"], "Text")
            self.assertNotIn("from", message)
            self.assertEqual(
                [item["name"] for item in message["attachments"]],
                ["CV.pdf", "cover.docx"],
            )
            self.assertEqual(message["attachments"][0]["contentBytes"], base64.b64encode(b"resume").decode())

    def test_graph_refuses_incomplete_application_email_before_auth_or_network(self):
        with patch("job_applier.outlook_graph.access_token") as token, patch("httpx.post") as post:
            with self.assertRaisesRegex(RuntimeError, "message body"):
                send_graph_message(
                    SimpleNamespace(), recipient="jobs@example.org", subject="Application", body="",
                    reply_to="candidate+jobs@example.com", attachments=[Path("CV.pdf"), Path("cover.docx")],
                )
            with self.assertRaisesRegex(RuntimeError, "both the CV and the cover letter"):
                send_graph_message(
                    SimpleNamespace(), recipient="jobs@example.org", subject="Application", body="Hello",
                    reply_to="candidate+jobs@example.com", attachments=[Path("CV.pdf")],
                )
        token.assert_not_called()
        post.assert_not_called()

    def test_graph_unauthorized_response_requires_reconnect(self):
        response = Mock(status_code=401)
        with TemporaryDirectory() as folder:
            cv = Path(folder) / "CV.pdf"
            letter = Path(folder) / "cover.docx"
            cv.write_bytes(b"resume")
            letter.write_bytes(b"letter")
            with patch("job_applier.outlook_graph.access_token", return_value="token"), \
                 patch("httpx.post", return_value=response):
                with self.assertRaises(OutlookAuthorizationRequired):
                    send_graph_message(
                        SimpleNamespace(),
                        recipient="jobs@example.org",
                        subject="Application",
                        body="Hello",
                        reply_to="candidate+jobs@example.com",
                        attachments=[cv, letter],
                    )


if __name__ == "__main__":
    unittest.main()
