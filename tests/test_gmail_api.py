import base64
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from integrations import gmail_api


def _response(payload):
    response = Mock()
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


def test_search_messages_returns_metadata_and_decoded_body():
    session = Mock()
    session.get.side_effect = [
        _response({"messages": [{"id": "msg-1"}]}),
        _response({
            "id": "msg-1", "threadId": "thread-1", "internalDate": "1794700000000",
            "payload": {
                "headers": [
                    {"name": "Subject", "value": "Verify your account"},
                    {"name": "From", "value": "jobs@example.com"},
                ],
                "body": {"data": base64.urlsafe_b64encode(b"Your code is 123456").decode().rstrip("=")},
            },
        }),
    ]
    with patch("integrations.gmail_api._session", return_value=session):
        result = gmail_api.search_messages('newer_than:2d verification', max_results=5)

    assert result[0]["subject"] == "Verify your account"
    assert result[0]["from"] == "jobs@example.com"
    assert result[0]["body"] == "Your code is 123456"
    assert session.get.call_args_list[0].kwargs["params"] == {"q": "newer_than:2d verification", "maxResults": 5}


def test_send_message_uses_base_gmail_and_keeps_reply_alias():
    with TemporaryDirectory() as temp_dir:
        attachment = Path(temp_dir) / "CV.pdf"
        attachment.write_bytes(b"cv bytes")
        session = Mock()
        session.post.return_value = _response({"id": "sent-1"})
        with patch("integrations.gmail_api.get_profile_email", return_value="candidate@example.com"), \
             patch("integrations.gmail_api._session", return_value=session):
            gmail_api.send_message(
                sender_name="Alex Example", sender_email="candidate@example.com",
                reply_to="candidate+jobs@example.com", recipient="jobs@example.com",
                subject="Application", body="Hello", attachments=[attachment],
            )

        payload = session.post.call_args.kwargs["json"]
        raw = base64.urlsafe_b64decode(payload["raw"] + "=" * (-len(payload["raw"]) % 4))
        assert b"candidate@example.com" in raw
        assert b"candidate+jobs@example.com" in raw
        assert b"jobs@example.com" in raw
        assert b"CV.pdf" in raw


def test_connection_status_identifies_missing_oauth_client():
    with TemporaryDirectory() as temp_dir, patch.dict("os.environ", {"EMAIL_ADDRESS": ""}):
        root = Path(temp_dir)
        status = gmail_api.gmail_connection_status(SimpleNamespace(
            EMAIL_ADDRESS="candidate@example.com",
            GMAIL_OAUTH_CREDENTIALS_FILE=root / "gmail_oauth_client.json",
            GMAIL_TOKEN_FILE=root / "gmail_token.dpapi",
        ))
    assert "Gmail is not connected" in status
    assert "!email connect" in status
