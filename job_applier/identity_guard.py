"""Conservative identity checks for third-party job application handoffs."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit


_LEGAL_SUFFIXES = {
    "gmbh", "ag", "kg", "mbh", "co", "group", "company", "inc", "llc", "ltd",
    "limited", "se", "bv", "oy", "ab", "plc", "sarl", "sa",
}
_COMMON_WORDS = {"and", "the", "for", "with", "from", "into", "your", "you", "bei", "der", "die", "das", "und"}
_GENERIC_HOST_LABELS = {
    "www", "jobs", "job", "careers", "career", "apply", "application", "applications",
    "work", "join", "talent", "team", "group", "service", "xing", "de", "com", "org", "net", "eu", "io", "co",
    "uk", "at", "ch", "fr", "nl", "es", "it", "bund",
}
_ATS_HOST_LABELS = {
    "greenhouse", "lever", "workday", "successfactors", "personio", "smartrecruiters",
    "sapsf",
    "softgarden", "onlyfy", "recruitee", "ashbyhq", "workable", "taleo", "icims",
    "teamtailor", "jobvite", "bamboohr", "rexx", "dvinci", "umantis", "jobylon",
    "comeet", "oraclecloud", "pinpoint", "bullhorn", "join", "applytojob",
}


def _tokens(value: str) -> list[str]:
    normalized = unicodedata.normalize("NFKD", str(value or "").replace("\u00ad", ""))
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    return [token for token in re.findall(r"[a-z0-9]+", normalized.casefold())
            if len(token) >= 3 and token not in _LEGAL_SUFFIXES | _COMMON_WORDS]


def application_identity_mismatch(
    *, expected_title: str, expected_company: str, source_url: str, target_url: str,
    page_title: str = "", headings: list[str] | tuple[str, ...] = (), body: str = "",
) -> str | None:
    """Return a reason when a XING handoff clearly opens a different employer/job."""
    source_host = (urlsplit(str(source_url or "")).hostname or "").casefold()
    target = urlsplit(str(target_url or ""))
    target_host = (target.hostname or "").casefold()
    if not ((source_host == "xing.com" or source_host.endswith(".xing.com")) and target_host):
        return None

    # XING's explicit application CTA can open an account/login gate while
    # preserving the source listing's numeric ID in an /external-apply/ URL.
    # Such a gate often contains only generic authentication headings, which
    # the content-based check below mistakes for a different listing. Matching
    # IDs prove this is still the selected job, so let the normal login/form
    # handling continue. A different ID remains blocked.
    if target_host == "xing.com" or target_host.endswith(".xing.com"):
        source_path = urlsplit(str(source_url or "")).path
        target_path = target.path
        source_id = re.search(r"-(\d{6,})(?:/|$)", source_path)
        target_id = re.search(r"-(\d{6,})(?:/|$)", target_path)
        target_is_application_route = bool(re.search(
            r"/jobs/(?:external-apply|apply|custom-apply)/", target_path, re.I,
        ))
        if (
            target_is_application_route
            and source_id and target_id
            and source_id.group(1) == target_id.group(1)
        ):
            return None

    expected_company_tokens = set(_tokens(expected_company))
    # The destination host is independent of the source XING page. Check its
    # brand before reading page text, because the current tab can still show
    # the expected XING listing while the external application URL points to
    # an unrelated employer (for example, an AKKODIS listing routed to HENSOLDT).
    host_labels = [label for label in re.split(r"[^a-z0-9]+", target_host) if label]
    branded_labels = [
        label for label in host_labels
        if label not in _GENERIC_HOST_LABELS | _ATS_HOST_LABELS
        and not re.fullmatch(r"career\d+", label)
        and len(label) >= 3
    ]
    # A branded host may add a recruiting phrase (for example,
    # zukunft-schiesser.com). If the expected employer itself appears in the
    # hostname, treat the extra label as part of its careers domain.
    if expected_company_tokens & set(branded_labels):
        return None
    foreign_host_brand = next(
        (label for label in branded_labels if label not in expected_company_tokens), "",
    )
    if foreign_host_brand:
        return (
            f"XING handed off to {target_host}, whose employer brand '{foreign_host_brand}' "
            f"does not match the sheet company '{expected_company}'. No application data was entered."
        )

    expected_title_tokens = set(_tokens(expected_title))
    evidence = " ".join([page_title, *(headings or ()), str(body or "")[:6000]])
    observed_tokens = set(_tokens(evidence))
    company_matches = expected_company_tokens & observed_tokens
    if company_matches:
        return None

    title_matches = expected_title_tokens & observed_tokens
    if len(title_matches) >= 2 and len(title_matches) / max(1, len(expected_title_tokens)) >= 0.45:
        return None

    # Employer-branded pages often show a different company in their heading
    # even when the hostname is a generic hosted careers domain.
    if expected_company_tokens and expected_title_tokens and (page_title or headings):
        heading_tokens = set(_tokens(" ".join([page_title, *(headings or ())])))
        if heading_tokens and not (heading_tokens & expected_company_tokens) and not (
            heading_tokens & expected_title_tokens
        ):
            return (
                f"XING's destination page does not identify the expected listing "
                f"'{expected_company} — {expected_title}'. No application data was entered."
            )
    return None
