"""
Logs job listings that passed the match threshold to Google Sheets for later review.
Written immediately after scoring — before any application attempt.
"""
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from integrations import gsheets
from integrations.url_utils import canonical_job_url


def _extract_german_level(text: str) -> str:
    if not text:
        return ""
    t = text.lower()
    for level in ["c2", "c1", "b2/c1", "b1/b2", "b2", "b1", "a2", "a1"]:
        pattern = level.replace("/", r"[/\-]?")
        if re.search(
            r"(?:german|deutsch|sprach)[^.]{0,40}\b" + pattern + r"\b"
            r"|" r"\b" + pattern + r"\b[^.]{0,40}(?:german|deutsch)",
            t,
        ):
            return level.upper()
    if re.search(r"\b(c1|c2)\b", t):
        return re.search(r"\b(c1|c2)\b", t).group(1).upper()
    if re.search(r"\b(b2)\b", t):
        return "B2"
    if re.search(r"\b(b1)\b", t):
        return "B1"
    if any(w in t for w in ["muttersprache", "native german", "native speaker deutsch"]):
        return "Native"
    if any(w in t for w in ["verhandlungssicher", "fluent german", "fließend deutsch"]):
        return "C1+"
    if any(w in t for w in ["german", "deutsch"]):
        return "Required (level unspecified)"
    return ""


def _extract_work_type(text: str) -> str:
    t = text.lower()
    if "hybrid" in t:
        return "Hybrid"
    if "remote" in t or "homeoffice" in t or "home office" in t:
        return "Remote"
    if any(w in t for w in ["on-site", "onsite", "on site", "vor ort", "in-person"]):
        return "On-site"
    return ""


def _extract_employment_type(text: str) -> str:
    t = text.lower()
    if any(w in t for w in ["werkstudent", "working student", "student employee"]):
        return "Werkstudent"
    if any(w in t for w in ["internship", "praktikum", "intern "]):
        return "Internship"
    if any(w in t for w in ["part-time", "part time", "teilzeit"]):
        return "Part-time"
    if any(w in t for w in ["full-time", "full time", "vollzeit"]):
        return "Full-time"
    if any(w in t for w in ["contract", "freelance", "freiberuflich"]):
        return "Contract"
    return ""


def _extract_salary(text: str) -> str:
    if not text:
        return ""
    m = re.search(
        r"(?:€|EUR)\s*[\d.,]+(?:\s*[kK])?|[\d.,]+\s*(?:€|EUR)(?:\s*(?:per|/|pro)\s*\w+)?",
        text,
        re.IGNORECASE,
    )
    return m.group(0).strip() if m else ""


def log_match(
    _path: Any,          # kept for call-site compatibility, not used
    platform: str,
    title: str,
    company: str,
    location: str,
    url: str,
    score: float,
    easy_apply: bool,
    posted: str,
    description: str,
    reasoning: str,
) -> None:
    """Append one matched job to the Google Sheet with status 'Pending'."""
    snippet = (description or "")[:250].replace("\n", " ").strip()
    row = {
        "date_saved":          datetime.now().strftime("%Y-%m-%d %H:%M"),
        "platform":            platform,
        "title":               title,
        "company":             company,
        "location":            location,
        "url":                 url,
        "score":               f"{score:.0%}",
        "easy_apply":          "Yes" if easy_apply else "No",
        "posted":              posted,
        "german_level":        _extract_german_level(description),
        "work_type":           _extract_work_type(description),
        "employment_type":     _extract_employment_type(title + " " + description),
        "salary":              _extract_salary(description),
        "status":              "Pending",
        "reasoning":           reasoning,
        "description_snippet": snippet,
    }
    gsheets.append_row(row)


def get_all_touched_urls(_path: Any = None) -> set[str]:
    """Return normalized URLs already in the sheet regardless of status."""
    try:
        rows = gsheets.get_all_rows()
        return {key for r in rows if (key := canonical_job_url(r.get("url", "")))}
    except Exception:
        return set()


def get_all_touched_company_title(_path: Any = None) -> set[tuple[str, str]]:
    """Return company/title pairs already present, including pending matches."""
    try:
        rows = gsheets.get_all_rows()
        return {
            (r["company"].strip().lower(), r["title"].strip().lower())
            for r in rows
            if r.get("company") and r.get("title")
        }
    except Exception:
        return set()


def update_match_status(_path: Any, url: str, status: str) -> None:
    """Update the status cell for the row matching the given URL."""
    try:
        gsheets.update_status(url, status)
    except Exception:
        pass
