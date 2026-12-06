"""Local Gmail API access for job application verification and email routes.

OAuth tokens are encrypted with Windows DPAPI and kept separate from the
Google Sheets token. Message searches are deliberately narrow; callers must
provide job-related Gmail search terms.
"""
from __future__ import annotations

import base64
import json
import os
import re
import tempfile
from email.message import EmailMessage
from pathlib import Path
from typing import Iterable

TOKEN_PREFIX = b"JOBAGENT-GMAIL-TOKEN-1\n"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
]

def _expected_account(config=None) -> str:
    """Use the configured mailbox instead of binding the application to one user."""
    if config is None:
        from config import Config

        config = Config
    return str(getattr(config, "EMAIL_ADDRESS", "") or "").strip()


class GmailAuthorizationRequired(RuntimeError):
    """Gmail OAuth has not been configured or authorized for this user."""


def _paths(config=None) -> tuple[Path, Path]:
    root = Path(__file__).resolve().parents[1]
    credentials = Path(getattr(config, "GMAIL_OAUTH_CREDENTIALS_FILE", root / "gmail_oauth_client.json"))
    token = Path(getattr(config, "GMAIL_TOKEN_FILE", root / "data/gmail_token_cache.dpapi"))
    if not credentials.is_absolute():
        credentials = root / credentials
    if not token.is_absolute():
        token = root / token
    return credentials, token


def _load_credentials(config=None):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    _, token_path = _paths(config)
    if not token_path.exists():
        raise GmailAuthorizationRequired(
            "Gmail is not connected. Add a Google OAuth Desktop client JSON, enable Gmail API, "
            "then run `python -m job_applier.gmail_auth` once."
        )
    try:
        from integrations.accounts_log import _dpapi_transform
        encrypted = token_path.read_bytes()
        if not encrypted.startswith(TOKEN_PREFIX):
            raise ValueError("unexpected token cache format")
        token_json = _dpapi_transform(
            base64.b64decode(encrypted[len(TOKEN_PREFIX):], validate=True), protect=False,
        ).decode("utf-8")
        info = json.loads(token_json)
        creds = Credentials.from_authorized_user_info(info, SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            _save_credentials(creds, token_path)
        if not creds.valid:
            raise ValueError("OAuth token is no longer valid")
        return creds
    except GmailAuthorizationRequired:
        raise
    except Exception as exc:
        raise GmailAuthorizationRequired(
            "The Gmail token is missing required Gmail permissions or cannot be opened. "
            "Run `python -m job_applier.gmail_auth` again to reconnect."
        ) from exc


def _save_credentials(creds, token_path: Path) -> None:
    from integrations.accounts_log import _dpapi_transform
    token_path.parent.mkdir(parents=True, exist_ok=True)
    encrypted = TOKEN_PREFIX + base64.b64encode(
        _dpapi_transform(creds.to_json().encode("utf-8"), protect=True)
    )
    fd, temporary_name = tempfile.mkstemp(prefix="gmail-token-", suffix=".tmp", dir=token_path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, token_path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def connect_gmail(config=None) -> str:
    """Run interactive desktop consent and save an encrypted Gmail token."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    expected = _expected_account(config)
    if not expected:
        raise GmailAuthorizationRequired("Set EMAIL_ADDRESS in .env before connecting Gmail.")
    client_path, token_path = _paths(config)
    if not client_path.is_file():
        raise GmailAuthorizationRequired(
            f"OAuth client file not found at {client_path}. Create a Google OAuth client of type Desktop app, "
            "enable Gmail API, and set GMAIL_OAUTH_CREDENTIALS_FILE in .env."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(client_path), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, prompt="consent")
    _save_credentials(creds, token_path)
    account = get_profile_email(creds)
    if account.casefold() != expected.casefold():
        try:
            token_path.unlink()
        except OSError:
            pass
        raise GmailAuthorizationRequired(
            f"Signed in as {account or 'an unknown account'}, but Job Agent mail must use {expected}. "
            "The token was discarded."
        )
    return account


def gmail_connection_status(config=None) -> str:
    """Describe Gmail authorization state without reading message contents."""
    expected = _expected_account(config)
    if not expected:
        return "Set EMAIL_ADDRESS in .env before connecting Gmail."
    client_path, token_path = _paths(config)
    if not client_path.is_file():
        return (
            f"Gmail is not connected. Add a Google OAuth Desktop client JSON at {client_path}, "
            "enable Gmail API, then run `!email connect`."
        )
    if not token_path.is_file():
        return (
            "Gmail OAuth client is present, but this mailbox has not been authorized yet. "
            f"Run `!email connect` and sign in as {expected}."
        )
    try:
        account = get_profile_email(config=config)
    except GmailAuthorizationRequired as exc:
        return f"Gmail needs reconnecting: {exc}"
    except Exception as exc:
        return f"Gmail authorization exists, but the API check failed ({type(exc).__name__}). Run `!email connect` to reconnect."
    if account.casefold() != expected.casefold():
        return f"Gmail is connected as {account}, but the required mailbox is {expected}. Run `!email connect` again."
    return f"Gmail is connected as {account}. Inbox verification and explicit email applications are enabled."


def _session(creds=None, config=None):
    from google.auth.transport.requests import AuthorizedSession
    return AuthorizedSession(creds or _load_credentials(config))


def _api_get(path: str, params: dict | None = None, *, session=None):
    response = (session or _session()).get(
        f"https://gmail.googleapis.com/gmail/v1/users/me/{path}", params=params, timeout=25,
    )
    response.raise_for_status()
    return response.json()


def get_profile_email(creds=None, config=None) -> str:
    profile = _api_get("profile", session=_session(creds, config))
    return str(profile.get("emailAddress") or "").strip()


def _decode_part(part: dict) -> str:
    data = (part.get("body") or {}).get("data")
    if data:
        try:
            return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
        except Exception:
            return ""
    return "".join(_decode_part(child) for child in (part.get("parts") or []))


def _header(headers: list[dict], name: str) -> str:
    return next((str(item.get("value") or "") for item in headers if item.get("name", "").casefold() == name.casefold()), "")


def search_messages(query: str, *, max_results: int = 20) -> list[dict]:
    """Return decoded message metadata/body for a deliberately scoped Gmail query."""
    query = str(query or "").strip()
    if not query:
        return []
    session = _session()
    result = _api_get("messages", {"q": query, "maxResults": min(max(int(max_results), 1), 50)}, session=session)
    messages = []
    for item in result.get("messages", []):
        data = _api_get(f"messages/{item['id']}", {"format": "full"}, session=session)
        payload = data.get("payload") or {}
        headers = payload.get("headers") or []
        body = _decode_part(payload)
        messages.append({
            "id": item["id"], "thread_id": data.get("threadId", ""),
            "subject": _header(headers, "Subject"), "from": _header(headers, "From"),
            "to": _header(headers, "To"), "date": _header(headers, "Date"),
            "internal_date": int(data.get("internalDate") or 0),
            "body": body,
        })
    return sorted(messages, key=lambda row: row["internal_date"], reverse=True)


def send_message(*, sender_name: str, sender_email: str, reply_to: str, recipient: str,
                 subject: str, body: str, attachments: Iterable[Path] = ()) -> None:
    """Send a MIME email through Gmail API; attachment contents remain local until send."""
    from email.utils import formataddr

    account = get_profile_email()
    expected = _expected_account()
    if not expected or account.casefold() != expected.casefold():
        raise GmailAuthorizationRequired(f"Connected Gmail account is {account}; expected {expected or 'EMAIL_ADDRESS from .env'}.")
    if str(sender_email or "").strip().casefold() != account.casefold():
        raise GmailAuthorizationRequired(
            f"The From address must match the authorized Gmail mailbox ({account}). Use the application alias as Reply-To."
        )
    message = EmailMessage()
    message["From"] = formataddr((sender_name, sender_email))
    message["Reply-To"] = reply_to
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    import mimetypes
    for attachment in attachments:
        path, filename = attachment if isinstance(attachment, tuple) else (attachment, None)
        path = Path(path)
        content_type, _ = mimetypes.guess_type(path.name)
        maintype, subtype = (content_type or "application/octet-stream").split("/", 1)
        message.add_attachment(path.read_bytes(), maintype=maintype, subtype=subtype, filename=filename or path.name)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")
    response = _session().post(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        json={"raw": raw}, timeout=30,
    )
    response.raise_for_status()


def connect_message_matches(*, max_age_seconds: int = 3600, company: str = "", title: str = "") -> list[dict]:
    """Find recent verification/application mail, optionally narrowed to a job."""
    terms = ['newer_than:2d', '{verification verify confirm confirmation activate "security code" "sign in" "application received" "thank you for applying"}']
    # Keep search targeted to the career/application mail types the applier needs.
    if company:
        terms.append('"' + re.sub(r'[^\w .&-]', ' ', company).strip()[:80] + '"')
    if title:
        title_token = re.sub(r'[^\w -]', ' ', title).strip().split()
        if title_token:
            terms.append('"' + " ".join(title_token[:6]) + '"')
    cutoff = __import__("time").time() - max(1, max_age_seconds)
    return [m for m in search_messages(" ".join(terms), max_results=30) if m["internal_date"] / 1000 >= cutoff]
