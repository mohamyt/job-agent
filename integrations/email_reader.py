"""Read narrowly searched Gmail messages for local account verification."""
import email
import email.utils
import html
import imaplib
import re
import time
import logging
from datetime import datetime, timedelta
from email.header import decode_header
from html.parser import HTMLParser

logger = logging.getLogger("job_agent.email_reader")


class _MailHTMLParser(HTMLParser):
    """Extract readable text and links from HTML verification messages."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text_parts = []
        self.links = []
        self._active_link = None
        self._ignored_depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"script", "style", "head"}:
            self._ignored_depth += 1
        if tag == "a" and attrs.get("href"):
            self._active_link = {"href": html.unescape(attrs["href"]), "text": []}

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"} and self._ignored_depth:
            self._ignored_depth -= 1
        if tag == "a" and self._active_link is not None:
            self._active_link["text"] = " ".join(self._active_link["text"]).strip()
            self.links.append(self._active_link)
            self._active_link = None

    def handle_data(self, data):
        if self._ignored_depth:
            return
        value = data.strip()
        if not value:
            return
        self.text_parts.append(value)
        if self._active_link is not None:
            self._active_link["text"].append(value)


def _mail_content(value: str) -> tuple[str, list[dict[str, str]]]:
    """Return normalized visible text and anchor targets without HTML noise."""
    source = str(value or "")
    if "<" not in source or ">" not in source:
        return html.unescape(source), []
    parser = _MailHTMLParser()
    try:
        parser.feed(source)
        parser.close()
    except Exception:
        return html.unescape(re.sub(r"<[^>]*>", " ", source)), []
    return " ".join(parser.text_parts), parser.links


class EmailReader:
    def __init__(self, imap_host: str = "imap.gmail.com", imap_port: int = 993,
                 email_addr: str = "", password: str = "", *, provider: str = "imap"):
        self.imap_host = imap_host
        self.imap_port = imap_port
        self.email_addr = email_addr
        self.password = password
        self.provider = provider.casefold()

    def _connect(self) -> imaplib.IMAP4_SSL:
        mail = imaplib.IMAP4_SSL(self.imap_host, self.imap_port)
        mail.login(self.email_addr, self.password)
        return mail

    def _get_text(self, msg) -> str:
        parts = []
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() in ("text/plain", "text/html"):
                    try:
                        parts.append(part.get_payload(decode=True).decode("utf-8", errors="replace"))
                    except Exception:
                        pass
        else:
            try:
                parts.append(msg.get_payload(decode=True).decode("utf-8", errors="replace"))
            except Exception:
                pass
        subject = decode_header(msg.get("Subject") or "")[0]
        try:
            subj_text = subject[0].decode(subject[1] or "utf-8") if isinstance(subject[0], bytes) else str(subject[0] or "")
            parts.append(subj_text)
        except Exception:
            pass
        return "\n".join(parts)

    def _is_recent(self, msg, max_minutes: int = 60) -> bool:
        date_str = msg.get("Date", "")
        try:
            msg_dt = email.utils.parsedate_to_datetime(date_str)
            cutoff = datetime.now(tz=msg_dt.tzinfo) - timedelta(minutes=max_minutes)
            return msg_dt >= cutoff
        except Exception:
            return True  # assume recent if we can't parse

    def _extract_code(self, text: str) -> str | None:
        clean_text, _ = _mail_content(text)
        # Prefer digits near an explicit verification-code label. This avoids
        # mistaking HTML colors, dates, phone numbers, or IDs for a code.
        labeled = re.search(
            r"(?:verification|security|confirmation|bestätigungs|sicherheits)?\s*"
            r"(?:code|kode|pin)\b[^\d]{0,300}(\d{4,8})\b|"
            r"\b(\d{4,8})\b[^\w]{0,40}(?:verification|security|confirmation|bestätigungs|sicherheits)?\s*"
            r"(?:code|kode|pin)\b",
            clean_text,
            re.I,
        )
        if labeled:
            return next((value for value in labeled.groups() if value), None)
        # 4–8 digit numeric codes (most common). Prefer six digits, then fall
        # back to the first shorter/longer code for sites using other lengths.
        numeric = re.findall(r"\b(\d{4,8})\b", clean_text)
        for value in numeric:
            if len(value) == 6:
                return value
        for value in numeric:
            return value
        # 6–10 char uppercase alphanumeric codes
        for m in re.finditer(r'\b([A-Z0-9]{6,10})\b', clean_text):
            return m.group(1)
        return None

    def _extract_link(self, text: str) -> str | None:
        clean_text, links = _mail_content(text)
        link_hint = re.compile(r"verif|confirm|activate|token|validate|click|auth|bestätig|aktivier", re.I)
        for item in links:
            url = str(item.get("href") or "").strip()
            if url.startswith(("https://", "http://")) and (
                link_hint.search(url) or link_hint.search(str(item.get("text") or ""))
            ):
                return url.rstrip(".,;)")
        pattern = re.compile(
            r'https?://[^\s<>"\']+(?:verif|confirm|activate|token|validate|click|auth'
            r'|reset|password|recover|forgot|change.pass|pwd|bestätig|aktivier)[^\s<>"\']*',
            re.IGNORECASE,
        )
        for m in pattern.finditer(clean_text):
            url = m.group(0).rstrip(".,;)")
            return url
        return None

    # Folders to scan in order; non-existent ones are silently skipped.
    _SCAN_FOLDERS = ["INBOX", "[Gmail]/Spam", "Spam", "Junk", "Junk E-mail", "Junk Email", "SPAM"]

    def _scan(self) -> tuple[str | None, str | None]:
        """Return (code, link) from the most recent matching email across INBOX and spam folders."""
        if self.provider == "gmail_api":
            try:
                from integrations.gmail_api import search_messages
                messages = search_messages(
                    'newer_than:2d {verification verify confirmation confirm "security code" "sign in" '
                    'registrierung bestätigen bestätigen aktivieren verifizieren bestätigungscode sicherheitscode}',
                    # Verification messages are recent and can be followed by
                    # many account alerts. Fetch a small latest-message window
                    # so polling does not fan out into dozens of Gmail API calls.
                    max_results=10,
                )
                cutoff = datetime.now().astimezone() - timedelta(minutes=60)
                for message in messages:
                    try:
                        internal_date = int(message.get("internal_date") or 0)
                        sent = (
                            datetime.fromtimestamp(internal_date / 1000, tz=cutoff.tzinfo)
                            if internal_date else email.utils.parsedate_to_datetime(message.get("date", ""))
                        )
                        if sent.tzinfo is None:
                            sent = sent.astimezone()
                        if sent < cutoff:
                            continue
                    except Exception:
                        continue
                    text = (message.get("subject", "") + "\n" + message.get("body", ""))
                    if not re.search(
                        r"verif|confirm|security code|bestätig|sicherheitscode|registrier|aktivier|"
                        r"verification code|confirmation code",
                        text,
                        re.I,
                    ):
                        continue
                    code = self._extract_code(text)
                    link = self._extract_link(text)
                    if code or link:
                        return code, link
            except Exception as exc:
                logger.warning("Gmail inbox polling failed (%s)", type(exc).__name__)
                pass
            return None, None
        try:
            mail = self._connect()
            today = datetime.now().strftime("%d-%b-%Y")
            for folder in self._SCAN_FOLDERS:
                try:
                    status, _ = mail.select(folder, readonly=True)
                    if status != "OK":
                        continue
                except Exception:
                    continue
                _, data = mail.search(None, f"SINCE {today}")
                nums = (data[0] or b"").split()
                for num in reversed(nums):
                    try:
                        _, raw = mail.fetch(num, "(RFC822)")
                        msg = email.message_from_bytes(raw[0][1])
                    except Exception:
                        continue
                    if not self._is_recent(msg):
                        continue
                    text = self._get_text(msg)
                    code = self._extract_code(text)
                    link = self._extract_link(text)
                    if code or link:
                        mail.logout()
                        return code, link
            mail.logout()
        except Exception:
            pass
        return None, None

    def poll_for_code(self, timeout: int = 300, interval: int = 60) -> str | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            code, _ = self._scan()
            if code:
                return code
            time.sleep(interval)
        return None

    def poll_for_link(self, timeout: int = 300, interval: int = 60) -> str | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, link = self._scan()
            if link:
                return link
            time.sleep(interval)
        return None

    def poll_for_code_or_link(self, timeout: int = 300, interval: int = 60) -> tuple[str | None, str | None]:
        """Return (code, link) — whichever arrives first."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            code, link = self._scan()
            if code or link:
                return code, link
            time.sleep(interval)
        return None, None
