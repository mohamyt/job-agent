"""URL normalization shared by the seeker and applier."""
from __future__ import annotations

import re
import ipaddress
import html
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit


_TRACKING_PARAMS = {"trk", "trackingid", "lipi", "refid", "ref", "utm_source", "utm_medium", "utm_campaign"}
_REDIRECT_TRACKER_HOSTS = {"jmmst.com"}
_SCRIPT_REDIRECT_HOSTS = {"jmmst.com", "talent.com"}


def _safe_https_destination(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").casefold().rstrip(".")
        if parts.scheme.casefold() != "https" or not host or parts.username or parts.password:
            return False
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return True
        return address.is_global
    except (TypeError, ValueError):
        return False


def resolve_tracking_job_url(url: str, timeout: float = 6.0) -> str:
    """Resolve public HTTPS redirects from a known job-link tracker.

    This follows normal Location headers only. It does not render pages,
    solve challenges, or submit forms. If resolution is unsafe or unavailable,
    the original listing URL is preserved.
    """
    original = str(url or "").strip()
    try:
        parts = urlsplit(original)
        host = (parts.hostname or "").casefold().removeprefix("www.")
        if host not in _REDIRECT_TRACKER_HOSTS or not _safe_https_destination(original):
            return original

        import httpx

        current = original
        with httpx.Client(
            follow_redirects=False,
            timeout=max(1.0, min(float(timeout), 10.0)),
            headers={"User-Agent": "Mozilla/5.0 (compatible; JobAgent/1.0)"},
        ) as client:
            for _ in range(5):
                response = client.get(current)
                location = response.headers.get("location")
                if response.status_code in {301, 302, 303, 307, 308} and location:
                    target = urljoin(current, location)
                else:
                    current_host = (urlsplit(current).hostname or "").casefold().removeprefix("www.")
                    if current_host not in _SCRIPT_REDIRECT_HOSTS and not current_host.endswith(".talent.com"):
                        return current if current != original else original
                    body = getattr(response, "text", "") or ""
                    if len(body) > 100_000:
                        return current if current != original else original
                    body = html.unescape(body)
                    redirect = re.search(
                        r"window\.location\.(?:replace|assign)\(\s*['\"](https://[^'\"]+)['\"]\s*\)|"
                        r"(?:window\.)?location\.href\s*=\s*['\"](https://[^'\"]+)['\"]",
                        body,
                        re.I,
                    )
                    target = next((value for value in redirect.groups() if value), "") if redirect else ""
                    if not target:
                        return current if current != original else original
                if not _safe_https_destination(target):
                    return original
                if target == current:
                    return original
                current = target
        return current if current != original else original
    except Exception:
        return original


def canonical_job_url(url: str) -> str:
    """Normalize job URLs while retaining query values that identify the posting."""
    try:
        parts = urlsplit(str(url or "").strip())
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            return ""
        host = parts.hostname.lower().removeprefix("www.")
        port = f":{parts.port}" if parts.port and parts.port not in {80, 443} else ""
        path = re.sub(r"/+", "/", parts.path or "/").rstrip("/") or "/"
        query = urlencode(sorted(
            (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key.casefold() not in _TRACKING_PARAMS and not key.casefold().startswith("utm_")
        ))
        return urlunsplit(("https", host + port, path, query, ""))
    except (TypeError, ValueError):
        return ""
