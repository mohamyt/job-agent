"""Microsoft Graph mail sending with a Windows DPAPI-protected MSAL cache."""
from __future__ import annotations

import base64
import json
import os
import tempfile
from pathlib import Path

TOKEN_CACHE_PATH = Path(__file__).resolve().parents[1] / "data" / "outlook_token_cache.dpapi"
TOKEN_CACHE_PREFIX = b"JOBAGENT-OUTLOOK-TOKEN-1\n"
SCOPES = ["Mail.Send"]


class OutlookAuthorizationRequired(RuntimeError):
    """Outlook has not been connected or its delegated authorization expired."""


def _verify_account_email(account_email: str, expected_email: str) -> str:
    account_email = str(account_email or "").strip()
    expected_email = str(expected_email or "").strip()
    if expected_email and account_email.casefold() != expected_email.casefold():
        raise OutlookAuthorizationRequired(
            f"The connected Outlook account is {account_email or 'unknown'}, but email applications must use {expected_email}. "
            "Reconnect with the correct Outlook account."
        )
    return account_email


def _msal_app(config):
    client_id = str(getattr(config, "OUTLOOK_CLIENT_ID", "") or "").strip()
    if not client_id:
        raise OutlookAuthorizationRequired(
            "Outlook email is enabled, but Outlook is not connected. Set OUTLOOK_CLIENT_ID in .env, "
            "then run `python -m job_applier.outlook_auth` once to authorize Mail.Send."
        )

    try:
        import msal
    except ImportError as exc:
        raise OutlookAuthorizationRequired(
            "Outlook email needs the MSAL dependency. Install the project requirements, then connect Outlook."
        ) from exc

    cache = msal.SerializableTokenCache()
    if TOKEN_CACHE_PATH.exists():
        from integrations.accounts_log import _dpapi_transform

        encrypted = TOKEN_CACHE_PATH.read_bytes()
        if not encrypted.startswith(TOKEN_CACHE_PREFIX):
            raise OutlookAuthorizationRequired("The Outlook token cache format is invalid. Reconnect Outlook.")
        try:
            encoded = encrypted[len(TOKEN_CACHE_PREFIX):]
            serialized = _dpapi_transform(base64.b64decode(encoded), protect=False).decode("utf-8")
            cache.deserialize(serialized)
        except Exception as exc:
            raise OutlookAuthorizationRequired(
                "The Outlook token cache cannot be opened for this Windows user. Reconnect Outlook."
            ) from exc

    authority = str(getattr(config, "OUTLOOK_AUTHORITY", "") or "https://login.microsoftonline.com/common").strip()
    return msal.PublicClientApplication(client_id, authority=authority, token_cache=cache), cache


def _save_cache(cache) -> None:
    if not cache.has_state_changed:
        return
    from integrations.accounts_log import _dpapi_transform

    TOKEN_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    encrypted = TOKEN_CACHE_PREFIX + base64.b64encode(
        _dpapi_transform(cache.serialize().encode("utf-8"), protect=True)
    )
    fd, temporary_name = tempfile.mkstemp(prefix="outlook-token-", suffix=".tmp", dir=TOKEN_CACHE_PATH.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, TOKEN_CACHE_PATH)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def connect_outlook(config) -> str:
    """Run one interactive device-code consent and persist its token cache locally."""
    app, cache = _msal_app(config)
    flow = app.initiate_device_flow(scopes=SCOPES)
    if not flow.get("user_code") or not flow.get("message"):
        raise RuntimeError("Microsoft did not start a device sign-in flow.")
    print(flow["message"], flush=True)
    result = app.acquire_token_by_device_flow(flow)
    if not result or not result.get("access_token"):
        error = str((result or {}).get("error_description") or (result or {}).get("error") or "Sign-in did not complete.")
        raise RuntimeError(error)
    claims = result.get("id_token_claims") or {}
    account_email = str(claims.get("preferred_username") or claims.get("email") or "").strip()
    expected_email = str(getattr(config, "OUTLOOK_SENDER_EMAIL", "candidate@example.com") or "").strip()
    try:
        _verify_account_email(account_email, expected_email)
    except OutlookAuthorizationRequired as exc:
        raise RuntimeError(
            f"Signed in as {account_email or 'an unknown account'}. {exc} No token cache was saved."
        ) from exc
    _save_cache(cache)
    return account_email or "Outlook account connected"


def access_token(config) -> str:
    """Get a delegated Graph token silently. Never starts an unattended login prompt."""
    app, cache = _msal_app(config)
    expected_email = str(getattr(config, "OUTLOOK_SENDER_EMAIL", "candidate@example.com") or "").strip()
    all_accounts = app.get_accounts()
    accounts = app.get_accounts(username=expected_email) if expected_email else all_accounts
    if not accounts and all_accounts:
        _verify_account_email(str(all_accounts[0].get("username") or ""), expected_email)
    if not accounts:
        raise OutlookAuthorizationRequired(
            "Outlook email needs a one-time sign-in. Run `python -m job_applier.outlook_auth` and authorize Mail.Send."
        )
    account_email = str(accounts[0].get("username") or "").strip()
    _verify_account_email(account_email, expected_email)
    result = app.acquire_token_silent(SCOPES, account=accounts[0])
    if not result or not result.get("access_token"):
        raise OutlookAuthorizationRequired(
            "Outlook authorization needs renewal. Run `python -m job_applier.outlook_auth` to reconnect."
        )
    _save_cache(cache)
    return result["access_token"]


def send_graph_message(config, *, recipient: str, subject: str, body: str,
                       reply_to: str, attachments: list[Path]) -> None:
    """Send one message through the signed-in Outlook mailbox using Graph Mail.Send."""
    import httpx

    recipient = str(recipient or "").strip()
    subject = str(subject or "").strip()
    body = str(body or "").strip()
    attachments = list(attachments or [])
    if not recipient or not subject or not body:
        raise RuntimeError("The application email needs a recipient, subject, and message body.")
    if len(attachments) < 2:
        raise RuntimeError("The application email must include both the CV and the cover letter.")

    files = []
    total_bytes = 0
    for attachment in attachments:
        path, filename = attachment if isinstance(attachment, tuple) else (attachment, None)
        path = Path(path)
        if not path.is_file():
            raise RuntimeError(f"The application email attachment is missing: {path.name}")
        data = path.read_bytes()
        total_bytes += len(data)
        if total_bytes > 2_000_000:
            raise RuntimeError("The CV and cover letter exceed the Outlook direct-send attachment limit.")
        import mimetypes
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        files.append({
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": filename or path.name,
            "contentType": content_type,
            "contentBytes": base64.b64encode(data).decode("ascii"),
        })

    message = {
        "subject": subject,
        "body": {"contentType": "Text", "content": body},
        "toRecipients": [{"emailAddress": {"address": recipient}}],
        "replyTo": [{"emailAddress": {"address": reply_to}}] if reply_to else [],
        "attachments": files,
    }
    try:
        response = httpx.post(
            "https://graph.microsoft.com/v1.0/me/sendMail",
            headers={"Authorization": f"Bearer {access_token(config)}"},
            json={"message": message, "saveToSentItems": True},
            timeout=30.0,
        )
    except OutlookAuthorizationRequired:
        raise
    except Exception as exc:
        raise RuntimeError(f"Outlook connection failed ({type(exc).__name__}).") from exc

    if response.status_code == 202:
        return
    if response.status_code in {401, 403}:
        raise OutlookAuthorizationRequired(
            f"Outlook rejected the send authorization (HTTP {response.status_code}). Reconnect Outlook and check Mail.Send consent."
        )
    raise RuntimeError(f"Outlook rejected the email application (HTTP {response.status_code}).")
