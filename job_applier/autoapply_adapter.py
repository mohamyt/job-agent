"""Run direct Greenhouse and Lever forms through the MIT AutoApply engine.

The Job Agent remains the source of truth for row eligibility and sheet state.
This adapter only owns one already-approved ATS form session.
"""
from __future__ import annotations

import hashlib
import logging
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
AUTOAPPLY_SOURCE = PROJECT_ROOT / "job_applier" / "vendor" / "autoapply" / "src"
logger = logging.getLogger("job_applier.autoapply")


def supports_url(url: str) -> bool:
    """Return whether the integrated engine has a direct ATS adapter for URL."""
    host = (urlsplit(url).hostname or "").casefold().removeprefix("www.")
    return host == "greenhouse.io" or host.endswith(".greenhouse.io") or host == "lever.co" or host.endswith(".lever.co")


def _load_autoapply():
    if str(AUTOAPPLY_SOURCE) not in sys.path:
        sys.path.insert(0, str(AUTOAPPLY_SOURCE))
    from autoapply.automation.errors import ApplicationAborted
    from autoapply.automation.runner import Runner
    from autoapply.config import (
        AppConfig,
        AutomationConfig,
        BrowserConfig,
        PathsConfig,
        RateLimitConfig,
    )
    from autoapply.profile.models import UserProfile
    from autoapply.store.db import Job, JobStatus, JobStore

    return SimpleNamespace(
        ApplicationAborted=ApplicationAborted,
        Runner=Runner,
        AppConfig=AppConfig,
        AutomationConfig=AutomationConfig,
        BrowserConfig=BrowserConfig,
        PathsConfig=PathsConfig,
        RateLimitConfig=RateLimitConfig,
        UserProfile=UserProfile,
        Job=Job,
        JobStatus=JobStatus,
        JobStore=JobStore,
    )


def _profile(profile: dict, config, cover_letter_text: str = ""):
    """Map only CV and user-confirmed data into the engine's typed schema."""
    api = _load_autoapply()
    confirmed_path = PROJECT_ROOT / "user_confirmed_profile.json"
    try:
        import json

        confirmed = json.loads(confirmed_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        confirmed = {}

    name = str(profile.get("name") or "").strip()
    parts = name.split()
    first_name = parts[0] if parts else ""
    last_name = " ".join(parts[1:]) if len(parts) > 1 else ""
    city = str(confirmed.get("city") or "").strip()
    country = str(confirmed.get("country") or "").strip()
    location = str(profile.get("location") or "").strip()
    if not city and location:
        city = location.split(",", 1)[0].strip()
    if not country and "," in location:
        country = location.rsplit(",", 1)[-1].strip()

    education = []
    completions = confirmed.get("education_completion") or []
    for entry in profile.get("education") or []:
        item = entry if isinstance(entry, dict) else {"degree": str(entry)}
        degree = str(item.get("degree") or "")
        completion = next((
            row for row in completions
            if isinstance(row, dict) and row.get("degree", "").casefold() in degree.casefold()
        ), {})
        education.append({
            "school": str(item.get("institution") or item.get("school") or ""),
            "degree": degree,
            "major": str(item.get("major") or ""),
            "graduation": _graduation(completion.get("completion_date") or item.get("completion_date")),
        })
    experience = []
    for entry in profile.get("experience") or []:
        if isinstance(entry, dict):
            experience.append({
                "company": str(entry.get("company") or ""),
                "title": str(entry.get("title") or entry.get("role") or ""),
                "location": str(entry.get("location") or ""),
                "start": str(entry.get("start_date") or entry.get("start") or "") or None,
                "end": str(entry.get("end_date") or entry.get("end") or "") or None,
                "current": bool(entry.get("current", False)),
                "highlights": [str(value) for value in entry.get("highlights", []) if value],
            })
    projects = []
    for entry in profile.get("projects") or []:
        if isinstance(entry, dict):
            projects.append({
                "name": str(entry.get("name") or entry.get("title") or ""),
                "url": str(entry.get("url") or "") or None,
                "description": str(entry.get("description") or ""),
                "technologies": [str(value) for value in entry.get("technologies", []) if value],
            })

    salary = confirmed.get("salary_expectation") or {}
    salary_expectation = None
    if isinstance(salary, dict) and salary.get("amount"):
        salary_expectation = (
            f"{salary.get('currency', 'EUR')} {salary['amount']} "
            f"{salary.get('gross_or_net', 'gross')} per {salary.get('period', 'month')}"
        )
    relocate = confirmed.get("relocation_preference")
    willing_to_relocate = None
    if isinstance(relocate, bool):
        willing_to_relocate = relocate
    elif str(relocate).casefold() in {"yes", "true"}:
        willing_to_relocate = True
    elif str(relocate).casefold() in {"no", "false"}:
        willing_to_relocate = False

    gender = str(confirmed.get("gender") or "decline")
    user_profile = {
        "personal": {
            "first_name": first_name,
            "last_name": last_name,
            "salutation": str(confirmed.get("salutation") or "") or None,
            "email": config.APPLICATION_EMAIL or "candidate+jobs@example.com",
            "phone": str(profile.get("phone") or ""),
            "location": {
                "city": city,
                "country": country,
                "postal_code": str(confirmed.get("zip_code") or ""),
            },
        },
        "links": {
            "linkedin": str(profile.get("linkedin") or "") or None,
            "github": str(profile.get("github") or "") or None,
        },
        "education": [item for item in education if item["school"] or item["degree"]],
        "experience": [item for item in experience if item["company"] or item["title"]],
        "projects": [item for item in projects if item["name"]],
        "skills": _flatten_skills(profile.get("skills")),
        # The upstream mapper is US-specific. Keep US values unknown. A local
        # Germany-only override below uses the user's explicit confirmation.
        "work_authorization": {},
        "eeoc": {
            "gender": gender,
            "race_ethnicity": "decline",
            "hispanic_latino": "decline",
            "veteran_status": "decline",
            "disability_status": "decline",
        },
        "preferences": {
            "salary_expectation": salary_expectation,
            "willing_to_relocate": willing_to_relocate,
        },
        "answers": ([{
            "pattern": r"cover.?letter|motivation letter|anschreiben",
            "answer": cover_letter_text,
        }] if cover_letter_text else []),
    }
    return api.UserProfile.model_validate(user_profile)


def _graduation(value: str | None) -> str | None:
    if not value:
        return None
    match = re.search(r"(20\d{2})(?:[-/ ](0?[1-9]|1[0-2]))?", str(value))
    return f"{match.group(1)}-{int(match.group(2)):02d}" if match and match.group(2) else (
        match.group(1) if match else None
    )


def _flatten_skills(skills) -> list[str]:
    if isinstance(skills, dict):
        return [str(value) for values in skills.values() if isinstance(values, (list, tuple)) for value in values if value]
    if isinstance(skills, (list, tuple)):
        return [str(value) for value in skills if value]
    return []


class _NoPrompt:
    """Turn required unknowns and bot walls into a durable pending action."""

    def __init__(self, api, *, bot=None, review: bool = False):
        self.api = api
        self.bot = bot
        self.review = review

    async def ask_field(self, page, job, field, reason):
        label = field.clean_label or field.name or "Required form field"
        if field.input_type.casefold() == "password" or re.search(r"password|passwort", label, re.I):
            message = f"Account sign-in or registration needs saved credentials for {urlsplit(page.url).hostname or 'this site'}."
        else:
            message = f"Needs confirmed information: {label[:180]}. {reason[:300]}"
        raise self.api.ApplicationAborted(
            self.api.JobStatus.PENDING_INPUT,
            message,
        )

    async def ask_challenge(self, page, job, kind):
        raise self.api.ApplicationAborted(
            self.api.JobStatus.PENDING_INPUT,
            f"Employer verification required: {kind}. The agent stopped without bypassing it.",
        )

    async def ask_manual(self, page, job, reason):
        raise self.api.ApplicationAborted(self.api.JobStatus.PENDING_INPUT, reason)

    async def confirm_submit(self, page, job, filled):
        if not self.review:
            return "submit"
        if self.bot is None or not hasattr(self.bot, "ask_user"):
            raise self.api.ApplicationAborted(
                self.api.JobStatus.PENDING_INPUT,
                "Diligent review needs a CLI or Discord response before submission.",
            )
        prompt = (
            f"Diligent review is ready for {job.role} at {job.company}. "
            f"Review the open browser form, then reply SUBMIT to send it. "
            f"Any other reply stops this submission.\n{job.url}"
        )
        answer = await self.bot.ask_user(prompt)
        if str(answer).strip().casefold() in {"submit", "yes", "y", "approve"}:
            return "submit"
        raise self.api.ApplicationAborted(
            self.api.JobStatus.PENDING_INPUT,
            "Submission stopped during diligent review; user approval is required to continue.",
        )

    async def confirm_outcome(self, page, job):
        return False


async def apply_job(
    *, url: str, title: str, company: str, location: str, source: str,
    description: str, score: float | None, profile: dict, config,
    cv_path: Path, cover_letter_path: Path | None, cover_letter_text: str,
    review: bool = False, bot=None,
):
    """Apply through the integrated ATS adapter; return normalized engine result."""
    if not supports_url(url):
        raise ValueError("AutoApply adapter only accepts direct Greenhouse or Lever URLs")
    api = _load_autoapply()
    from autoapply.automation.field_mapper import FieldMapper, Rule, _rx
    from autoapply.profile.models import SavedAnswer
    from autoapply.automation.runner import Runner
    from rich.console import Console

    candidate_profile = _profile(profile, config, cover_letter_text)
    confirmed_path = PROJECT_ROOT / "user_confirmed_profile.json"
    try:
        import json

        confirmed = json.loads(confirmed_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        confirmed = {}
    work_auth = str(confirmed.get("work_authorization") or "").casefold()
    authorization_country = confirmed.get("work_authorization_country") or confirmed.get("country") or ""
    authorized_in_germany = bool(
        "germany" in str(authorization_country).casefold()
        and re.search(r"authori[sz].{0,30}(full.?time|part.?time)|full.?time.{0,30}part.?time", work_auth)
    )
    mapper = FieldMapper(candidate_profile)
    visa_status = str(confirmed.get("visa_status") or "").strip()
    if visa_status:
        candidate_profile.answers.insert(
            0,
            SavedAnswer(pattern=r"visa status|type of visa|current visa|residence permit type", answer=visa_status),
        )
    home_address = str(confirmed.get("home_address") or confirmed.get("street") or "").strip()
    if home_address:
        address_rule = Rule(
            "confirmed_home_address",
            _rx(r"^street address|^home address|^residential address|address line 1"),
            lambda _profile, _field: home_address,
        )
        mapper.rules = (address_rule, *mapper.rules)
    if authorized_in_germany:
        # Derive only an explicit Germany-specific yes from the user's confirmed
        # statement. Do not reuse it for US or other-country authorization.
        germany_rule = Rule(
            "confirmed_germany_work_authorization",
            _rx(r"authori[sz]ed to work in germany|right to work in germany|legally (?:work|employed) in germany"),
            lambda _profile, _field: "Yes",
        )
        mapper.rules = (germany_rule, *mapper.rules)

    db_path = PROJECT_ROOT / "logs" / "autoapply-engine.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    job_id = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
    engine_job = api.Job(
        job_id=job_id,
        company=company or "Unknown",
        role=title or "Unknown",
        location=location or "",
        url=url,
        portal_type="greenhouse" if "greenhouse.io" in (urlsplit(url).hostname or "") else "lever",
        source=source or "Job Agent",
    )

    from job_applier.documents import resolve_document_by_category

    documents = config.DOCUMENTS_DIR
    paths = api.PathsConfig(
        resume_pdf=Path(cv_path).resolve(),
        cover_letter_docx=Path(cover_letter_path).resolve() if cover_letter_path else None,
        certificate_pdf=resolve_document_by_category(documents, "degree_certificate"),
        transcript_pdf=resolve_document_by_category(documents, "academic_transcript"),
        residence_permit_pdf=resolve_document_by_category(documents, "residence_permit"),
        database=db_path,
        logs_dir=PROJECT_ROOT / "logs" / "autoapply-engine",
    )
    browser = api.BrowserConfig(
        headless=False,
        channel=None,
        executable_path=Path(config.BROWSER_EXECUTABLE_PATH) if config.BROWSER_EXECUTABLE_PATH else None,
        slow_mo_ms=100,
        default_timeout_ms=20000,
        user_data_dir=PROJECT_ROOT / "sessions" / "autoapply-engine",
    )
    engine_config = api.AppConfig(
        automation=api.AutomationConfig(
            require_submit_confirmation=review,
            dry_run=False,
            ask_on_optional_unknown=True,
            screenshot_on_failure=True,
        ),
        browser=browser,
        rate_limits=api.RateLimitConfig(
            max_applications_per_run=1,
            min_delay_seconds=0,
            max_delay_seconds=0,
            max_per_company_per_day=100,
        ),
        paths=paths,
        project_root=PROJECT_ROOT,
    )

    with api.JobStore(db_path) as store:
        existing = store.get(job_id)
        if existing and str(existing.status) == "applied":
            return SimpleNamespace(
                status="applied",
                message="Earlier confirmed submission exists in the local application ledger.",
                pending_action=False,
            )
        if existing and str(existing.status) == "in_progress":
            return SimpleNamespace(
                status="pending_action",
                message="A prior run stopped during submission. Verify the employer portal before retrying to avoid a duplicate application.",
                pending_action=True,
            )
        store.upsert(engine_job)
        store.set_status(job_id, api.JobStatus.QUEUED)
        runner = Runner(
            engine_config,
            candidate_profile,
            store,
            Console(quiet=True),
            headless=False,
            limit=1,
            statuses=(api.JobStatus.QUEUED,),
            hitl=_NoPrompt(api, bot=bot, review=review),
        )
        await runner.run()
        result = store.get(job_id)

    status = str(result.status) if result else "failed"
    reason = result.notes if result else "No result was recorded by the ATS engine."
    if status == "applied":
        return SimpleNamespace(status="applied", message=reason or "ATS confirmation page detected.", pending_action=False)
    if status == "pending_input":
        return SimpleNamespace(status="pending_action", message=reason, pending_action=True)
    if status == "skipped" and "posting closed" in reason.casefold():
        return SimpleNamespace(status="closed", message=reason, pending_action=False)
    return SimpleNamespace(status="failed", message=reason or status, pending_action=False)
