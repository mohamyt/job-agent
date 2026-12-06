"""Send a job application only when the listing explicitly requests email."""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

from job_applier.outlook_graph import OutlookAuthorizationRequired, send_graph_message
from integrations.gmail_api import GmailAuthorizationRequired, send_message as send_gmail_message

logger = logging.getLogger("job_applier.email_apply")

_EMAIL_RE = re.compile(
    r"(?<![\w.+-])[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+[A-Z]{2,}(?![\w.-])",
    re.I,
)
_EMAIL_APPLICATION_RE = re.compile(
    r"(?:bewerbung|bewerben).{0,90}(?:per|via|an)\s*(?:e[ -]?mail|email)|"
    r"(?:bewerbung|bewerbungsunterlagen|unterlagen).{0,120}\ban\s+"
    r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@(?:[A-Z0-9-]+\.)+[A-Z]{2,}|"
    r"(?:sende|schicke|senden|schicken).{0,100}(?:bewerbung|bewerbungsunterlagen|unterlagen).{0,120}\ban\s+"
    r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@(?:[A-Z0-9-]+\.)+[A-Z]{2,}|"
    r"(?:per|via)\s*(?:e[ -]?mail|email).{0,90}(?:bewerbung|bewerben)|"
    r"(?:application|apply|send).{0,90}(?:by|via|to)\s*(?:e[ -]?mail|email)|"
    r"(?:e[ -]?mail|email).{0,90}(?:application|apply)",
    re.I | re.S,
)


def email_application_details(body: str, anchors: list[dict]) -> tuple[str, str] | None:
    """Return (recipient, language) only for an explicit email application route."""
    body = str(body or "")
    if not _EMAIL_APPLICATION_RE.search(body):
        return None

    contextual: set[str] = set()
    all_anchor_emails: set[str] = set()
    for anchor in anchors or []:
        text = str(anchor.get("text") or "")
        href = unquote(str(anchor.get("href") or ""))
        found = {address.casefold() for address in _EMAIL_RE.findall(f"{text} {href}")}
        all_anchor_emails.update(found)
        if re.search(r"bewerb|career|apply|recruit|personalabteilung|hr\b|kontakt", text, re.I):
            contextual.update(found)

    body_emails = {address.casefold() for address in _EMAIL_RE.findall(body)}
    candidates = contextual or all_anchor_emails or body_emails
    candidates &= body_emails or candidates
    if len(candidates) != 1:
        return None

    language = "de" if re.search(r"\b(?:bewerbung|bewerben|wir freuen uns|ihre unterlagen)\b", body, re.I) else "en"
    return next(iter(candidates)), language


def _send_message(config, *, recipient: str, title: str, company: str,
                  candidate_name: str, language: str, cv_path: Path,
                  cover_letter_path: Path, supporting_documents: tuple[Path, ...] = ()) -> None:
    application_email = str(config.APPLICATION_EMAIL or "").strip()
    provider = str(getattr(config, "EMAIL_PROVIDER", "gmail_api") or "gmail_api").strip().casefold()
    if not application_email:
        raise RuntimeError("The confirmed application reply address is not configured.")

    clean_title = " ".join(str(title or "").split()).replace("\r", " ").replace("\n", " ")
    clean_company = " ".join(str(company or "").split()).replace("\r", " ").replace("\n", " ")
    clean_name = " ".join(str(candidate_name or "").split())
    if language == "de":
        subject = f"Bewerbung: {clean_title}"
        body = (
            f"Guten Tag,\n\n"
            f"hiermit bewerbe ich mich um die Stelle {clean_title} bei {clean_company}. "
            "Meinen Lebenslauf und mein auf die Stelle abgestimmtes Anschreiben finden Sie im Anhang.\n\n"
            "Vielen Dank, dass Sie sich Zeit für meine Bewerbung nehmen. Ich freue mich über die Gelegenheit, "
            "meine Eignung im Gespräch zu erläutern.\n\n"
            f"Freundliche Grüße\n{clean_name}\n{application_email}"
        )
    else:
        subject = f"Application: {clean_title}"
        body = (
            f"Hello Hiring Team,\n\n"
            f"I am applying for the {clean_title} position at {clean_company}. "
            "I have attached my CV and tailored cover letter for your review.\n\n"
            "Thank you for taking the time to consider my application. I would be glad to discuss how my background "
            "fits your team’s needs.\n\n"
            f"Warm regards,\n{clean_name}\n{application_email}"
        )

    if provider in {"outlook", "outlook_graph", "microsoft_graph"}:
        send_graph_message(
            config,
            recipient=recipient,
            subject=subject,
            body=body,
            reply_to=application_email,
            attachments=[(Path(cv_path), Path(cv_path).name), (Path(cover_letter_path), "Cover letter" + Path(cover_letter_path).suffix)] + [(p, p.name) for p in supporting_documents],
        )
        return

    if provider in {"gmail", "gmail_api"}:
        send_gmail_message(
            sender_name=clean_name,
            sender_email=str(config.EMAIL_ADDRESS or "candidate@example.com").strip(),
            reply_to=application_email,
            recipient=recipient,
            subject=subject,
            body=body,
            attachments=[(Path(cv_path), Path(cv_path).name), (Path(cover_letter_path), "Cover letter" + Path(cover_letter_path).suffix)] + [(p, p.name) for p in supporting_documents],
        )
        return

    if provider not in {"gmail", "gmail_smtp"}:
        raise RuntimeError(f"Unsupported email provider: {provider}")

    login_email = str(config.EMAIL_ADDRESS or "").strip()
    app_password = str(config.EMAIL_APP_PASSWORD or "").strip()
    if not login_email or not app_password:
        raise RuntimeError("Gmail SMTP credentials are not configured.")

    message = EmailMessage()
    message["From"] = formataddr((clean_name, application_email))
    message["Reply-To"] = application_email
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    for path, filename in [(cv_path, Path(cv_path).name), (cover_letter_path, "Cover letter" + Path(cover_letter_path).suffix)] + [(p, p.name) for p in supporting_documents]:
        data = path.read_bytes()
        mime_type, _ = mimetypes.guess_type(path.name)
        maintype, subtype = (mime_type or "application/octet-stream").split("/", 1)
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)

    context = ssl.create_default_context()
    smtp_host = str(getattr(config, "EMAIL_SMTP_HOST", "smtp.gmail.com") or "smtp.gmail.com")
    smtp_port = int(getattr(config, "EMAIL_SMTP_PORT", 465) or 465)
    with smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=25) as smtp:
        smtp.login(login_email, app_password)
        refused = smtp.send_message(message)
    if refused:
        raise RuntimeError("The recipient mail server refused the application email.")


def _candidate_name(profile: dict) -> str:
    for key in ("name", "full_name"):
        value = str(profile.get(key) or "").strip()
        if value:
            return value
    candidate = profile.get("candidate") or {}
    return " ".join(filter(None, (
        str(candidate.get("first_name") or "").strip(),
        str(candidate.get("last_name") or "").strip(),
    )))


async def apply_if_email_requested(*, url: str, title: str, company: str,
                                   profile: dict, config, cv_path: Path,
                                   cover_letter_path: Path | None):
    """Send via SMTP when a public posting explicitly instructs applicants to email."""
    from playwright.async_api import async_playwright

    supporting_documents: tuple[Path, ...] = ()
    if re.search(r"\b(?:ph\.?\s*d\.?|doctoral|doctorate|promotion|promotionsstelle)\b", f"{title} {company}", re.I):
        root = Path(getattr(config, "DOCUMENTS_DIR", Path(__file__).resolve().parents[1] / "application_documents"))
        from job_applier.documents import supporting_documents_for_phd_email
        supporting_documents = supporting_documents_for_phd_email(root)

    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=True,
                executable_path=str(getattr(config, "BROWSER_EXECUTABLE_PATH", "") or "") or None,
            )
            try:
                page = await browser.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=35000)
                await page.wait_for_timeout(1200)
                target_url = url
                source_host = (urlsplit(url).hostname or "").casefold()
                if source_host == "xing.com" or source_host.endswith(".xing.com"):
                    try:
                        from job_applier.agent_apply_adapter import _xing_employer_application_url
                        target_url = await _xing_employer_application_url(page, url)
                        if target_url and target_url != url and page.url != target_url:
                            await page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                            await page.wait_for_timeout(900)
                    except Exception as exc:
                        logger.info("Could not inspect XING's explicit email-application destination (%s)", type(exc).__name__)
                        target_url = page.url or url
                if target_url and target_url != url:
                    try:
                        from job_applier.identity_guard import application_identity_mismatch
                        page_title = await page.title()
                        headings = await page.locator("h1, h2, h3, [role=heading]").all_inner_texts()
                        page_body = await page.locator("body").inner_text(timeout=2000)
                        mismatch = application_identity_mismatch(
                            expected_title=title,
                            expected_company=company,
                            source_url=url,
                            target_url=target_url,
                            page_title=page_title,
                            headings=headings,
                            body=page_body,
                        )
                        if mismatch:
                            logger.warning("Ignoring email instructions from a mismatched XING handoff: %s", mismatch)
                            return None
                    except Exception as exc:
                        logger.info("Could not verify XING email destination identity (%s)", type(exc).__name__)
                body = await page.locator("body").inner_text(timeout=2500)
                anchors = await page.locator("a").evaluate_all(
                    "els => els.map(a => ({text: a.innerText || '', href: a.getAttribute('href') || ''}))"
                )
                details = email_application_details(body, anchors)
            finally:
                await browser.close()
    except Exception as exc:
        logger.debug("Could not inspect email application instructions (%s)", type(exc).__name__)
        return None

    if details is None:
        return None
    recipient, language = details
    recipient = parseaddr(recipient)[1]
    if not recipient or not Path(cv_path).is_file() or not cover_letter_path or not Path(cover_letter_path).is_file():
        return SimpleNamespace(
            status="pending_action",
            message="The posting requests an email application, but the confirmed CV or template cover letter is unavailable.",
            pending_action=True,
        )

    try:
        await asyncio.to_thread(
            _send_message,
            config,
            recipient=recipient,
            title=title,
            company=company,
            candidate_name=_candidate_name(profile),
            language=language,
            cv_path=Path(cv_path),
            cover_letter_path=Path(cover_letter_path),
            supporting_documents=supporting_documents,
        )
    except (GmailAuthorizationRequired, OutlookAuthorizationRequired) as exc:
        return SimpleNamespace(
            status="pending_action",
            message=str(exc),
            pending_action=True,
        )
    except Exception as exc:
        logger.warning("Email application was not sent for %s (%s)", url, type(exc).__name__)
        return SimpleNamespace(
            status="failed",
            message=f"The explicitly requested email application could not be sent ({type(exc).__name__}).",
            pending_action=False,
        )

    logger.info("Email application accepted by configured mail provider for %s", url)
    return SimpleNamespace(
        status="applied",
        message="Application email was accepted by the configured mail provider with the CV and template cover letter attached.",
        pending_action=False,
    )
