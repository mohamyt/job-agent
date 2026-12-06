"""Apply mature, eligible seeker matches from the shared Google Sheet."""
import asyncio
import inspect
import json
import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from integrations.gsheets import get_all_rows, update_application_flags, update_status
from integrations.sheets import (
    STATUS_ALREADY_APPLIED,
    STATUS_APPLIED,
    STATUS_ERROR,
    STATUS_MANUAL,
    STATUS_PENDING_ACTION,
)
from job_seeker.role_filters import (
    conflicts_with_confirmed_work_authorization,
    is_outside_confirmed_work_country,
    is_unrequested_freelance_role,
    is_unrequested_student_role,
    is_unsubstantiated_generic_role,
)
from integrations.url_utils import canonical_job_url, resolve_tracking_job_url

logger = logging.getLogger("job_applier")

_TRUE_VALUES = {"true", "yes", "1", "checked", "x"}
_READY_STATUSES = {
    "", "pending", "ready", "applying", "stale", STATUS_ERROR.casefold(), STATUS_MANUAL.casefold(),
    STATUS_PENDING_ACTION.casefold(),
}
# The form agent follows JobMESH redirects to the source listing or employer
# application page. LinkedIn applications use the saved account locally.
_UNSUPPORTED_APPLICATION_HOSTS: set[str] = set()


def _terminate_agent_browser_sessions(config) -> int:
    """Close only browser processes launched with this agent's session profiles.

    A timed-out worker thread cannot be cancelled by asyncio. Closing its
    dedicated browser session prevents it from submitting a form after the
    controller has moved on to the next listing.
    """
    try:
        import psutil
        sessions_root = str(Path(config.SESSIONS_DIR).resolve()).casefold()
    except Exception:
        logger.exception("Could not initialize agent browser cleanup")
        return 0

    matched = []
    for process in psutil.process_iter(("pid", "name", "cmdline")):
        try:
            name = str(process.info.get("name") or "").casefold()
            command = " ".join(process.info.get("cmdline") or []).casefold()
            if name in {"chrome.exe", "chromium.exe", "msedge.exe", "firefox.exe"} and sessions_root in command:
                matched.append(process)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    # Include browser children whose command line omits the profile path.
    targets = {}
    for process in matched:
        try:
            for child in process.children(recursive=True):
                targets[child.pid] = child
            targets[process.pid] = process
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    processes = list(targets.values())
    for process in processes:
        try:
            process.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _gone, alive = psutil.wait_procs(processes, timeout=2)
    for process in alive:
        try:
            process.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    if processes:
        logger.warning("Closed %d agent browser process(es) after the application deadline", len(processes))
    return len(processes)


async def _aihawk_retry_if_empty(url: str, kwargs: dict[str, Any], result, deadline: float | None = None):
    """Retry a known pre-submit empty or incomplete form through AIHawk."""
    if (
        getattr(result, "status", "") not in {"failed", "pending_action"}
        or not _retryable_empty_form(str(getattr(result, "message", "")))
    ):
        return result
    host = (urlsplit(url).hostname or "").casefold()
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        # LinkedIn sign-in uses the locally stored account in ApplyPilot. The
        # independent LLM browser must never receive or enter those credentials.
        return result
    if host == "xing.com" or host.endswith(".xing.com"):
        # XING already went through its saved-account-aware adapter and the
        # ApplyPilot XING handoff. AIHawk cannot use those local credentials;
        # retrying there only loops on the XING login/activity page.
        logger.info("Skipping AIHawk fallback after the XING-specific application routes failed: %s", url)
        return result
    from job_applier.aihawk_adapter import apply_job as ai_hawk_apply

    try:
        config = kwargs.get("config")
        remaining = (deadline - time.monotonic()) if deadline is not None else 1800.0
        if remaining < 30.0:
            return result
        timeout = float(getattr(config, "AIHAWK_FALLBACK_TIMEOUT_SECONDS", 1800))
        timeout = min(1800.0, max(30.0, timeout), remaining)
        old_form_timeout = getattr(config, "APPLICATION_FORM_TIMEOUT_SECONDS", 1800)
        if config is not None:
            config.APPLICATION_FORM_TIMEOUT_SECONDS = min(float(old_form_timeout), remaining)
        try:
            fallback = await asyncio.wait_for(ai_hawk_apply(url=url, **kwargs), timeout=timeout)
        finally:
            if config is not None:
                config.APPLICATION_FORM_TIMEOUT_SECONDS = old_form_timeout
    except asyncio.TimeoutError:
        logger.warning("AIHawk fallback timed out for %s", url)
        return result
    if getattr(fallback, "status", "") != "failed":
        return fallback
    return result


async def _run_form_engine(url: str, **kwargs):
    """Route supported ATS pages to their existing purpose-built engine."""
    # Form adapters do not own Discord interaction and must receive only the
    # supported application arguments.
    kwargs.pop("bot", None)
    config = kwargs.get("config")
    try:
        row_timeout = min(1800.0, max(30.0, float(
            getattr(config, "APPLICATION_FORM_TIMEOUT_SECONDS", 1800)
        )))
    except (TypeError, ValueError):
        row_timeout = 1800.0
    deadline = time.monotonic() + row_timeout

    async def run_sync_with_deadline(engine, **engine_kwargs):
        remaining = deadline - time.monotonic()
        if remaining < 30.0:
            from types import SimpleNamespace
            return SimpleNamespace(status="failed", message="The per-application time limit expired before another engine could start.")
        config_obj = engine_kwargs.get("config")
        old_timeout = getattr(config_obj, "APPLICATION_FORM_TIMEOUT_SECONDS", 1800)
        if config_obj is not None:
            config_obj.APPLICATION_FORM_TIMEOUT_SECONDS = min(float(old_timeout), remaining)
        try:
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(engine, **engine_kwargs), timeout=remaining,
                )
            except asyncio.TimeoutError:
                _terminate_agent_browser_sessions(config_obj)
                logger.error("Application engine exceeded its %.0f-second deadline for %s", row_timeout, url)
                from types import SimpleNamespace
                return SimpleNamespace(
                    status="failed",
                    message=(
                        f"Application exceeded the {row_timeout / 60:g}-minute time limit. "
                        "The agent browser was closed to prevent a delayed submission."
                    ),
                )
            # Some adapters expose async entry points while others are sync
            # browser workers. Tests and optional routing adapters may return
            # an awaitable even when invoked from the worker thread.
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, timeout=max(0.1, deadline - time.monotonic()))
            return result
        except asyncio.TimeoutError:
            _terminate_agent_browser_sessions(config_obj)
            logger.error("Application engine exceeded its %.0f-second deadline for %s", row_timeout, url)
            from types import SimpleNamespace
            return SimpleNamespace(
                status="failed",
                message=(
                    f"Application exceeded the {row_timeout / 60:g}-minute time limit. "
                    "The agent browser was closed to prevent a delayed submission."
                ),
            )
        finally:
            if config_obj is not None:
                config_obj.APPLICATION_FORM_TIMEOUT_SECONDS = old_timeout
    if (urlsplit(url).hostname or "").casefold().removeprefix("www.") == "jmmst.com":
        resolved_url = await asyncio.to_thread(resolve_tracking_job_url, url)
        if resolved_url != url:
            logger.info("Resolved job tracker URL to its published listing host %s", urlsplit(resolved_url).hostname)
            url = resolved_url
    from job_applier.email_apply_adapter import apply_if_email_requested
    if getattr(kwargs.get("config"), "EMAIL_APPLICATIONS_ENABLED", False):
        email_result = await apply_if_email_requested(
            url=url,
            title=str(kwargs.get("title") or ""),
            company=str(kwargs.get("company") or ""),
            profile=kwargs.get("profile") or {},
            config=kwargs.get("config"),
            cv_path=kwargs.get("cv_path"),
            cover_letter_path=kwargs.get("cover_letter_path"),
        )
        if email_result is not None:
            return email_result

    host = (urlsplit(url).hostname or "").casefold()
    if host == "xing.com" or host.endswith(".xing.com"):
        # Yaima/agent-apply handles XING's embedded five-step form and custom
        # country selector. ApplyPilot stopped at the listing with no submit
        # control, while this engine reached the form and exposed the selector
        # lookup issue now fixed in its shared form helper.
        from job_applier.agent_apply_adapter import apply_job as agent_apply_job
        result = await run_sync_with_deadline(agent_apply_job, url=url, **kwargs)
        message = str(getattr(result, "message", "")).casefold()
        if getattr(result, "status", "") == "failed" and any(
            marker in message for marker in (
                "no-application-form", "no-submit-button", "no visible form fields",
                "form did not advance", "next-step control stayed disabled",
                "exceeded the 12-step safety limit",
            )
        ):
            # A blank or late-loading XING form is a recoverable navigation
            # failure. Try the independent ApplyPilot XING handoff once; both
            # engines report confirmed submission before the sheet is updated.
            from job_applier.applypilot_adapter import apply_job as applypilot_job
            fallback = await run_sync_with_deadline(applypilot_job, url=url, **kwargs)
            if getattr(fallback, "status", "") != "failed":
                return fallback
            result = fallback
        return await _aihawk_retry_if_empty(url, kwargs, result, deadline)

    from job_applier.autoapply_adapter import apply_job as autoapply_job, supports_url

    if supports_url(url):
        result = await run_sync_with_deadline(autoapply_job, url=url, **kwargs)
        return await _aihawk_retry_if_empty(url, kwargs, result, deadline)

    from job_applier.applypilot_adapter import apply_job as applypilot_job

    # ApplyPilot implements its own review path and does not consume the bot
    # callback used by AutoApply's submit confirmation.
    result = await run_sync_with_deadline(applypilot_job, url=url, **kwargs)
    return await _aihawk_retry_if_empty(url, kwargs, result, deadline)


def _retryable_empty_form(reason: str) -> bool:
    return bool(re.search(
        r"only\s+0\s+field(?:s|\(s\))?\s+filled|no\s+submit\s+button\s+found|"
        r"no-application-form|no-submit-button|no visible form fields|form did not advance|"
        r"required fields incomplete|"
        r"next-step control stayed disabled|exceeded the 12-step safety limit",
        str(reason or ""), re.I,
    ))


def _field(row: dict[str, Any], name: str, default: str = "") -> str:
    wanted = name.strip().lower().replace(" ", "_")
    for key, value in row.items():
        if str(key).strip().lower().replace(" ", "_") == wanted:
            return str(value or "").strip()
    return default


def _flag_is(row: dict[str, Any], name: str, values: set[str], default: str = "") -> bool:
    return _field(row, name, default).strip().casefold() in values


def _canonical_url(url: str) -> str:
    return canonical_job_url(url)


def _saved_at(row: dict[str, Any]) -> datetime | None:
    value = _field(row, "date_saved")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return parsed
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M", "%m/%d/%Y %H:%M"):
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                pass
    return None


def _posted_at(row: dict[str, Any], now: datetime | None = None) -> datetime | None:
    """Parse known posting timestamps from the sheet without guessing on blanks."""
    value = _field(row, "posted")
    current = now or datetime.now()
    if current.tzinfo:
        current = current.astimezone().replace(tzinfo=None)
    if not value:
        # Some scrapers leave the dedicated `posted` cell blank while retaining
        # the board's relative age in the saved description snippet (for example,
        # Xing: "Vor 16 Stunden ... veröffentlicht"). Anchor that age to the
        # row's saved timestamp, not the current time, because the snippet was
        # captured when the seeker found the job. Without this fallback, a job
        # already older than MAX_JOB_AGE_HOURS could stay runnable until its
        # sheet row itself became stale.
        snippet = _field(row, "description_snippet")
        saved = _saved_at(row)
        if not snippet or saved is None:
            return None
        relative = re.search(
            r"\bvor\s*(\d+(?:[.,]\d+)?)\s*(minutes?|mins?|minuten?|hours?|hrs?|stunden?|"
            r"days?|tage?n?|weeks?|wochen?|months?|monate?n?|years?|jahre?n?)\b|"
            r"\b(?:posted|published)\s*(\d+(?:[.,]\d+)?)\s*(minutes?|mins?|minuten?|hours?|"
            r"hrs?|stunden?|days?|tage?n?|weeks?|wochen?|months?|monate?n?|years?|jahre?n?)\s*ago\b|"
            r"\b(\d+(?:[.,]\d+)?)\s*(minutes?|mins?|minuten?|hours?|hrs?|stunden?|"
            r"days?|tage?n?|weeks?|wochen?|months?|monate?n?|years?|jahre?n?)\s*ago\b",
            snippet,
            re.I,
        )
        if not relative:
            return None
        groups = relative.groups()
        amount_text = next((groups[i] for i in (0, 2, 4) if groups[i] is not None), None)
        unit = next((groups[i] for i in (1, 3, 5) if groups[i] is not None), "").casefold()
        try:
            amount = float(amount_text.replace(",", "."))
        except (AttributeError, ValueError):
            return None
        if unit.startswith("min"):
            age = timedelta(minutes=amount)
        elif unit.startswith(("hour", "hr", "stund")):
            age = timedelta(hours=amount)
        elif unit.startswith(("week", "woch")):
            age = timedelta(days=7 * amount)
        elif unit.startswith(("month", "monat")):
            age = timedelta(days=30 * amount)
        elif unit.startswith(("year", "jahr")):
            age = timedelta(days=365 * amount)
        else:
            age = timedelta(days=amount)
        return saved - age
    numeric = re.fullmatch(r"\d{9,13}(?:\.\d+)?", value)
    if numeric:
        try:
            timestamp = float(value)
            if timestamp > 10_000_000_000:  # epoch milliseconds
                timestamp /= 1000
            parsed = datetime.fromtimestamp(timestamp).astimezone().replace(tzinfo=None)
            return parsed
        except (OSError, OverflowError, ValueError):
            return None
    relative = re.search(
        r"(?:vor|posted|published)?\s*(\d+(?:[.,]\d+)?)\s*"
        r"(minutes?|mins?|minuten?|hours?|hrs?|stunden?|days?|tage?n?|weeks?|wochen?|months?|monate?n?|years?|jahre?n?)\b",
        value,
        re.I,
    )
    if relative:
        amount = float(relative.group(1).replace(",", "."))
        unit = relative.group(2).casefold()
        if unit.startswith(("min",)):
            age = timedelta(minutes=amount)
        elif unit.startswith(("hour", "hr", "stund")):
            age = timedelta(hours=amount)
        elif unit.startswith(("week", "woch")):
            age = timedelta(days=7 * amount)
        elif unit.startswith(("month", "monat")):
            age = timedelta(days=30 * amount)
        elif unit.startswith(("year", "jahr")):
            age = timedelta(days=365 * amount)
        else:
            age = timedelta(days=amount)
        return current - age
    if re.search(r"\b(today|heute)\b", value, re.I):
        return current
    if re.search(r"\b(yesterday|gestern)\b", value, re.I):
        return current - timedelta(days=1)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        date_only = len(value) == 10
        if parsed.tzinfo:
            parsed = parsed.astimezone().replace(tzinfo=None)
        # A date-only value has no time. Use the end of that date so it only
        # becomes stale once it is definitely beyond the configured window.
        if date_only:
            parsed += timedelta(days=1, microseconds=-1)
        return parsed
    except ValueError:
        for fmt in ("%d.%m.%Y", "%m/%d/%Y"):
            try:
                return datetime.strptime(value, fmt) + timedelta(days=1, microseconds=-1)
            except ValueError:
                pass
    return None


def _is_stale(row: dict[str, Any], config, now: datetime | None = None) -> bool:
    """Exclude listings older than the maximum age; use saved time if posting date is unknown."""
    try:
        maximum_age = float(getattr(config, "MAX_JOB_AGE_HOURS", 144))
    except (TypeError, ValueError):
        maximum_age = 144.0
    if maximum_age <= 0:
        return False
    status = _field(row, "status").casefold()
    verified_age = re.search(r"verified_age_hours\s*=\s*(\d+(?:[.,]\d+)?)", status)
    if verified_age:
        try:
            return float(verified_age.group(1).replace(",", ".")) > maximum_age
        except ValueError:
            pass
    # A plain Stale status is an explicit freshness decision from a prior
    # listing check. Keep it excluded even when the posting date is absent;
    # otherwise the fallback to the sheet save timestamp can make a known-old
    # listing eligible again.
    if status.startswith("stale"):
        return True
    reference = _posted_at(row, now) or _saved_at(row)
    if reference is None:
        return False
    current = now or datetime.now()
    if current.tzinfo:
        current = current.astimezone().replace(tzinfo=None)
    return current - reference > timedelta(hours=maximum_age)


def _score(row: dict[str, Any]) -> float | None:
    raw = _field(row, "score").replace("%", "").replace(",", ".")
    try:
        value = float(raw)
    except ValueError:
        return None
    return value / 100 if value > 1 else value


def _confirmed_monthly_salary_eur(config) -> float | None:
    """Read only the explicitly confirmed salary floor from the profile file."""
    configured = getattr(config, "MIN_MONTHLY_GROSS_EUR", None)
    if configured is not None:
        try:
            value = float(configured)
            return value if value > 0 else None
        except (TypeError, ValueError):
            return None
    try:
        profile_path = Path(__file__).resolve().parents[1] / "user_confirmed_profile.json"
        confirmed = json.loads(profile_path.read_text(encoding="utf-8"))
        salary = confirmed.get("salary_expectation") or {}
        if (
            str(salary.get("currency", "")).upper() == "EUR"
            and str(salary.get("gross_or_net", "")).casefold() == "gross"
            and str(salary.get("period", "")).casefold() in {"month", "monthly"}
        ):
            value = float(salary.get("amount"))
            return value if value > 0 else None
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return None


def _salary_is_below_confirmed_floor(row: dict[str, Any], config) -> bool:
    """Reject only a clearly stated EUR monthly/yearly salary below the floor.

    Ambiguous, undisclosed, non-EUR, or hourly figures remain unknown and are not
    treated as proof that the job misses the preference.
    """
    salary = _field(row, "salary")
    floor_monthly = _confirmed_monthly_salary_eur(config)
    if not salary or not floor_monthly:
        return False
    text = salary.casefold().replace("\u00a0", " ")
    if not re.search(r"€|\beur(?:o)?\b", text):
        return False
    if re.search(r"\bnet(?:to)?\b", text):
        return False
    if re.search(r"\b(?:hour|hourly|per hour|/h|pro stunde)\b", text):
        return False
    annual = bool(re.search(
        r"\b(?:year|yearly|annual|annually|per annum|pa|p\.a\.|jahr|jährlich|pro jahr)\b|/\s*(?:yr|year)",
        text,
    ))
    monthly = bool(re.search(
        r"\b(?:month|monthly|per month|monat|monatlich|pro monat)\b|/\s*(?:mo|month)",
        text,
    ))
    if annual == monthly:  # both absent or conflicting; do not guess the period
        return False

    number_pattern = re.compile(r"(?<![\w])(?:\d{1,3}(?:[.\s]\d{3})+|\d+(?:[.,]\d+)?)(?:\s*k)?(?![\w])", re.I)
    values = []
    for match in number_pattern.finditer(text):
        token = re.sub(r"\s+", "", match.group(0)).casefold()
        is_k = token.endswith("k")
        token = token.removesuffix("k")
        if "." in token and re.fullmatch(r"\d{1,3}(?:\.\d{3})+", token):
            number = float(token.replace(".", ""))
        elif "," in token and re.fullmatch(r"\d{1,3}(?:,\d{3})+", token):
            number = float(token.replace(",", ""))
        elif "," in token:
            number = float(token.replace(",", "."))
        else:
            number = float(token)
        values.append(number * (1000 if is_k else 1))
    if not values:
        return False
    stated_ceiling = max(values)
    threshold = floor_monthly * (12 if annual else 1)
    return stated_ceiling < threshold


def _passes_candidate_constraints(row: dict[str, Any], config) -> bool:
    title = _field(row, "title").casefold()
    description = _field(row, "description_snippet")
    employment_type = _field(row, "employment_type").casefold()
    if is_unrequested_student_role(title, description, employment_type):
        return False
    try:
        profile_path = Path(__file__).resolve().parents[1] / "user_confirmed_profile.json"
        confirmed_types = json.loads(profile_path.read_text(encoding="utf-8")).get("employment_types", [])
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        confirmed_types = []
    if is_unrequested_freelance_role(title, description, confirmed_types):
        return False
    if is_unsubstantiated_generic_role(title, description):
        return False
    if is_outside_confirmed_work_country(_field(row, "location")) or conflicts_with_confirmed_work_authorization(
        _field(row, "reasoning")
    ):
        return False
    if employment_type and not any(term in employment_type for term in ("full-time", "full time", "part-time", "part time")):
        return False
    if _salary_is_below_confirmed_floor(row, config):
        return False
    score = _score(row)
    if score is None or score < float(config.MIN_MATCH_SCORE):
        return False
    status = _field(row, "status").casefold()
    host = (urlsplit(_canonical_url(_field(row, "url"))).hostname or "").casefold()
    is_linkedin = host == "linkedin.com" or host.endswith(".linkedin.com")
    if "unsupported" in status and not is_linkedin:
        return False
    return True


def _within_delay(row: dict[str, Any], config, now: datetime | None = None) -> bool:
    saved = _saved_at(row)
    if saved is None:
        return False
    current = now or datetime.now()
    if saved > current:
        return False
    try:
        delay = float(config.APPLY_DELAY_HOURS)
    except (TypeError, ValueError):
        delay = 24.0
    return current - saved >= timedelta(hours=delay)


def _applicable_row(
    row: dict[str, Any],
    config,
    now: datetime | None = None,
) -> bool:
    raw_url = _field(row, "url")
    url = _canonical_url(raw_url)
    platform = _field(row, "platform").casefold()
    if not url or not platform:
        return False
    host = (urlsplit(url).hostname or "").casefold()
    if any(host == blocked or host.endswith("." + blocked) for blocked in _UNSUPPORTED_APPLICATION_HOSTS):
        return False
    if _flag_is(row, "manual_apply", _TRUE_VALUES):
        return False
    if _is_stale(row, config, now) or not _within_delay(row, config, now) or not _passes_candidate_constraints(row, config):
        return False
    if _field(row, "status").casefold() == "applied" and not _flag_is(row, "automatic_apply", _TRUE_VALUES):
        return False
    return True


def application_goal_progress(rows: list[dict[str, Any]], config, now: datetime | None = None) -> tuple[int, int, float]:
    """Return confirmed successes over unique mature, non-stale sheet jobs.

    The goal denominator follows the user's rule: every dated seeker listing
    past the configured delay is applicable. Only an explicit manual_apply
    selection removes a job. pending_action and reject_failure are ignored.
    Execution-time safety and support checks remain in _applicable_row.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = _canonical_url(_field(row, "url"))
        if (
            not key
            or _is_stale(row, config, now)
            or not _within_delay(row, config, now)
        ):
            continue
        grouped.setdefault(key, []).append(row)

    applicable_groups = [
        duplicates for duplicates in grouped.values()
        if any(not _flag_is(row, "manual_apply", _TRUE_VALUES) for row in duplicates)
    ]
    denominator = len(applicable_groups)
    # Historical applications stay checked in Sheets, but the current goal
    # uses the same age window for successful and unsubmitted listings.
    numerator = sum(any(
        _field(row, "status").casefold() == STATUS_APPLIED.casefold()
        and _flag_is(row, "automatic_apply", _TRUE_VALUES)
        for row in duplicates
    ) for duplicates in applicable_groups)
    return numerator, denominator, numerator / denominator if denominator else 0.0


def eligible_application_rows(rows: list[dict[str, Any]], config, now: datetime | None = None) -> list[dict[str, Any]]:
    """Select mature matches except confirmed terminal outcomes and user selections."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        url = _canonical_url(_field(row, "url"))
        if url:
            grouped.setdefault(url, []).append(row)

    selected = []
    for duplicates in grouped.values():
        if any(
            any(_flag_is(row, name, _TRUE_VALUES) for name in (
                "manual_apply", "automatic_apply",
            ))
            for row in duplicates
        ):
            continue
        # Respect reliable sheet evidence of a prior application, whether it
        # was made by the bot or recorded as already applied elsewhere. Other
        # statuses such as Blocked, Closed, or Pending Action are rechecked
        # during the six-day window, matching the user's age-based rule.
        statuses = {_field(row, "status").casefold() for row in duplicates}
        if "already applied" in statuses:
            continue
        terminal_statuses = {"closed", "blocked", "already applied"}
        if statuses and statuses.issubset(terminal_statuses):
            continue
        # Closed listings and verified wrong-job handoffs are already confirmed
        # outcomes. Retrying them each scheduled cycle wastes time without
        # changing the application result. They remain in the age-based goal
        # denominator, and a user can reset the status if the listing changes.
        eligible = next((
            row for row in duplicates
            if (
                _field(row, "status").casefold() not in terminal_statuses
            )
            and _applicable_row(row, config, now)
        ), None)
        if eligible is not None:
            selected.append(eligible)
    # Work fresh pending listings first. Pending Action and Error jobs remain
    # retryable, but putting them ahead of untouched jobs can spend most of a
    # cycle repeating known blockers before the first application attempt.
    priority = {
        # Resume an interrupted in-flight listing first after a controller
        # restart; its Sheet status is the only durable indication that a
        # browser form may have been partially filled.
        "applying": -1,
        "pending": 0,
        "ready": 0,
        "": 0,
        STATUS_ERROR.casefold(): 1,
        STATUS_MANUAL.casefold(): 1,
        "unsupported": 1,
        STATUS_PENDING_ACTION.casefold(): 2,
    }
    selected.sort(key=lambda row: (
        0 if (urlsplit(_canonical_url(_field(row, "url"))).hostname or "").casefold().endswith((".personio.de", ".personio.com")) else 1,
        priority.get(_field(row, "status").casefold(), 1),
        -(_saved_at(row).timestamp() if _saved_at(row) else float("-inf")),
    ))
    return selected


def _write_sheet_snapshot(rows: list[dict[str, Any]], phase: str, config=None) -> str:
    """Persist an auditable point-in-time copy used for goal reporting."""
    timestamp = datetime.now().astimezone()
    snapshot_id = timestamp.strftime("%Y%m%dT%H%M%S%f%z")
    directory = Path(__file__).resolve().parents[1] / "data" / "application_snapshots"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{snapshot_id}_{phase}.json"
    payload = {
        "snapshot_id": snapshot_id,
        "phase": phase,
        "captured_at": timestamp.isoformat(),
        "row_count": len(rows),
        "eligibility": {
            "minimum_match_score": getattr(config, "MIN_MATCH_SCORE", None),
            "apply_delay_hours": getattr(config, "APPLY_DELAY_HOURS", None),
            "max_job_age_hours": getattr(config, "MAX_JOB_AGE_HOURS", 144),
            "deduplicate_by": "normalized_url",
        },
        "rows": rows,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return snapshot_id


async def run_application_cycle(config, state, profile: dict, bot) -> None:
    """Apply every currently eligible listing, including LinkedIn via saved local credentials."""
    if state.is_searching:
        return
    state.is_searching = True
    state.current_platform = "Applier"
    state.last_search = datetime.now().strftime("%Y-%m-%d %H:%M")

    try:
        rows = await asyncio.to_thread(get_all_rows)
    except Exception as exc:
        logger.exception("Could not read jobs from Google Sheets")
        await bot.notify(f"❌ Could not read jobs from Google Sheets: {exc}")
        state.is_searching = False
        state.current_platform = ""
        return

    try:
        start_snapshot_id = _write_sheet_snapshot(rows, "start", config)
    except Exception:
        logger.exception("Could not persist the starting Google Sheets snapshot; refusing to apply without an audit point")
        await bot.notify("❌ Could not save a local snapshot of the application sheet. No applications were started.")
        state.is_searching = False
        state.current_platform = ""
        return

    numerator, denominator, ratio = application_goal_progress(rows, config)
    eligible = eligible_application_rows(rows, config)
    if not eligible:
        await bot.notify(
            f"ℹ️ No jobs are eligible now. Automatic-application progress: "
            f"{numerator}/{denominator} ({ratio:.0%}); target 60%. Snapshot `{start_snapshot_id}`."
        )
        state.is_searching = False
        state.current_platform = ""
        return

    from integrations.external_ai_authorization import application_forms_authorized
    external_ai_allowed = application_forms_authorized()
    if not external_ai_allowed:
        external_jobs = eligible
        eligible = []
        if external_jobs and not getattr(state, "external_auth_notice_sent", False):
            await bot.notify(
                f"⏸️ {len(external_jobs)} eligible jobs are waiting for the authorized DeepSeek form-filling scope. "
                f"Current confirmed-application progress: "
                f"{numerator}/{denominator} ({ratio:.0%}). Sheet snapshot `{start_snapshot_id}`. "
                "The application agent sends the confirmed candidate profile, authorized CV and document map, "
                "application form questions, and browser screenshots to DeepSeek. Passwords and one-time codes "
                "stay local. "
                "Authorize the exact files, service, and purpose with `!authorize_external application_documents/CV.tex,user_confirmed_profile.json,application_documents/templates/cover_letter_template_revised.docx,application_documents/document_catalog.json,application_documents/document_assessment.json | DeepSeek: job application form filling, including browser screenshots and application profile fields`."
            )
            state.external_auth_notice_sent = True
        if not eligible:
            state.is_searching = False
            state.current_platform = ""
            return
    else:
        state.external_auth_notice_sent = False

    try:
        attempted_urls: set[str] = set()
        for row in eligible:
            if state.paused or state.shutdown_event.is_set():
                break
            instruction = bot.pop_instruction()
            if instruction in {"skip", "quit", "stop"}:
                if instruction in {"quit", "stop"}:
                    state.paused = True
                continue
            url = _field(row, "url")
            canonical_url = _canonical_url(url)
            if not canonical_url or canonical_url in attempted_urls:
                logger.info("Skipping duplicate URL within this application cycle: %s", url or "(blank)")
                continue
            attempted_urls.add(canonical_url)
            title = _field(row, "title")
            company = _field(row, "company")
            cv_path = config.CV_PDF
            if config.ALTER_CV_BEFORE_APPLY:
                try:
                    from job_applier.cv_tailor import tailor_cv
                    cv_path = await asyncio.to_thread(
                        tailor_cv,
                        config.CV_TEX,
                        title,
                        _field(row, "description_snippet"),
                        config.DOCUMENTS_DIR / "generated" / "cv",
                    )
                except Exception as exc:
                    logger.exception("Local CV tailoring failed for %s", url)
                    await bot.notify(f"⚠️ CV tailoring is enabled, but the local CV could not be built for **{title}**. This job was left unchanged: {exc}")
                    continue
            await asyncio.to_thread(update_status, url, "Applying")
            state.current_job = f"Applying: {title} @ {company}"
            final_status = STATUS_ERROR

            async def account_required(domain: str, reason: str = "") -> None:
                nonlocal final_status
                final_status = STATUS_PENDING_ACTION
                await asyncio.to_thread(update_status, url, STATUS_PENDING_ACTION)
                await bot.notify(
                    f"🔐 Account registration or sign-in is required for **{title}** at **{company}**.\n"
                    f"Site: `{domain}`\n{reason.strip()[:300]}\n{url}\n"
                    f"Save the site's credentials with `!credential add {domain} <email> <password>`, "
                    "then retry the application."
                )

            async def user_action_required(reason: str = "") -> None:
                nonlocal final_status
                final_status = STATUS_PENDING_ACTION
                await asyncio.to_thread(update_status, url, STATUS_PENDING_ACTION)
                details = reason.strip()[:700] or "The form requires a candidate fact that is not confirmed in the profile."
                is_challenge = bool(re.search(
                    r"captcha|human verification|robot check|security check|bot challenge",
                    details,
                    re.I,
                ))
                if is_challenge:
                    await bot.notify(
                        f"🧩 CAPTCHA or human verification needs your attention for **{title}** at **{company}**. "
                        f"The application is paused and was not submitted.\n{details}\n{url}"
                    )
                    return
                await bot.notify(
                    f"🟠 User input is required before continuing **{title}** at **{company}**. "
                    f"The application was paused without submitting.\n{details}\n{url}"
                )

            try:
                apply_profile = dict(profile)
                apply_profile["email"] = config.APPLICATION_EMAIL or "candidate+jobs@example.com"
                letter_profile = dict(profile)
                letter_profile["application_email"] = config.APPLICATION_EMAIL
                apply_profile["job_source"] = _field(row, "platform")
                if not config.ALTER_COVER_LETTER_BEFORE_APPLY:
                    apply_profile["cover_letter_disabled"] = True
                else:
                    try:
                        letter_context = (
                            _field(row, "description_snippet")
                            or f"{title} at {company}"
                        )
                        from job_applier.cover_letter import generate_cover_letter, generate_phd_cover_letter
                        is_phd = bool(re.search(r"\b(?:ph\.?\s*d\.?|doctoral|doctorate|promotion|promotionsstelle)\b", title, re.I))
                        letter_generator = generate_phd_cover_letter if is_phd else generate_cover_letter
                        letter_template = (
                            getattr(config, "PHD_COVER_LETTER_TEMPLATE", config.COVER_LETTER_TEMPLATE)
                            if is_phd else config.COVER_LETTER_TEMPLATE
                        )
                        letter_args = (
                            title,
                            company,
                            letter_context,
                            letter_profile,
                            letter_template,
                            config.GENERATED_DOCUMENTS_DIR,
                        )
                        if is_phd:
                            cl_path, cl_text = await asyncio.to_thread(
                                letter_generator, *letter_args,
                                location=_field(row, "location"),
                            )
                        else:
                            cl_path, cl_text = await asyncio.to_thread(
                                letter_generator,
                                *letter_args,
                                "",  # Template edits use local CV evidence only.
                                config.AI_MODEL,
                            )
                        if cl_text:
                            apply_profile["cover_letter"] = cl_text
                        if cl_path:
                            apply_profile["cover_letter_file"] = str(cl_path)
                    except Exception:
                        logger.exception("Cover letter generation failed for %s", url)
                    if not apply_profile.get("cover_letter") or not apply_profile.get("cover_letter_file"):
                        # Never let the form model improvise around a failed local template generation.
                        apply_profile["cover_letter_disabled"] = True

                cover_letter_path = (
                    Path(apply_profile["cover_letter_file"])
                    if apply_profile.get("cover_letter_file") and not apply_profile.get("cover_letter_disabled")
                    else None
                )

                # Keep both external engines behind the Job Agent's policy
                # and sheet boundary. The ATS adapter handles direct
                # Greenhouse and Lever pages; ApplyPilot handles other pages.
                result = await _run_form_engine(
                    url=url,
                    title=title,
                    company=company,
                    location=_field(row, "location"),
                    source=_field(row, "platform") or "Unknown",
                    description=_field(row, "description_snippet"),
                    score=_score(row),
                    profile={
                        **profile,
                        "job_employment_type": (
                            _field(row, "employment_type") or _field(row, "work_type")
                        ),
                    },
                    config=config,
                    cv_path=cv_path,
                    cover_letter_path=cover_letter_path,
                    cover_letter_text=apply_profile.get("cover_letter", ""),
                    review=bool(state.diligent),
                    bot=bot,
                )
                # Integrated engines may expose different optional metadata.
                # Normalize once here so a confirmed submission cannot be
                # reclassified as failed because an engine omitted a field.
                result_status = str(getattr(result, "status", "failed"))
                result_message = str(getattr(result, "message", "Application engine returned no details."))
                result_pending_action = bool(getattr(result, "pending_action", False))
                registration_detected = bool(getattr(result, "registration_detected", False))
                if registration_detected and not result_pending_action:
                    await bot.notify(
                        f"🔐 The account gate was handled for **{title}** at **{company}**. "
                        "Any newly created credentials were saved in the encrypted local vault.\n"
                        f"{url}"
                    )
                success = result_status == "applied"

                if success:
                    final_status = STATUS_APPLIED
                    state.jobs_applied_today += 1
                    state.jobs_applied_total += 1
                elif result_status == "already_applied":
                    final_status = STATUS_ALREADY_APPLIED
                    await bot.notify(
                        f"ℹ️ The site shows an application already exists for **{title}** at **{company}**. "
                        f"No duplicate was submitted; `automatic_apply` remains FALSE.\n{url}"
                    )
                elif result_status == "closed":
                    final_status = "Closed"
                elif result_status == "stale":
                    age_match = re.search(
                        r"(?:posted about|publication date is about)\s+(\d+(?:[.,]\d+)?)\s*hours?\s+(?:ago|old)",
                        result_message,
                        re.I,
                    )
                    if age_match:
                        age_hours = float(age_match.group(1).replace(",", "."))
                        final_status = f"Stale (verified_age_hours={age_hours:g})"
                    else:
                        limit_match = re.search(r"limit\s+(\d+(?:[.,]\d+)?)\s*hours?", result_message, re.I)
                        if limit_match:
                            age_hours = float(limit_match.group(1).replace(",", ".")) + 0.01
                            final_status = f"Stale (verified_age_hours={age_hours:g})"
                        else:
                            final_status = "Stale (verified)"
                    logger.info("Skipped stale listing %s: %s", url, result_message)
                elif result_status == "unsupported":
                    final_status = "Unsupported"
                elif result_status == "failed" and re.search(
                    r"(?:does not match|doesn't match|while this sheet row is|mismatched XING)",
                    result_message,
                    re.I,
                ):
                    # A verified wrong-job handoff is not a transient form
                    # failure. Leave the application flags false and prevent
                    # unattended cycles from repeatedly opening the same bad route.
                    final_status = "Blocked"
                    await bot.notify(
                        f"⚠️ Application blocked before form entry for **{title}** at **{company}** because the site opened a different job. "
                        f"No application was submitted. The row is marked Blocked and will not be retried automatically.\n"
                        f"{result_message[:700]}\n{url}"
                    )
                elif result_pending_action:
                    final_status = STATUS_PENDING_ACTION
                    if "account" in result_message.casefold() or "sign-in" in result_message.casefold():
                        from urllib.parse import urlsplit
                        await account_required(
                            getattr(result, "account_domain", "") or urlsplit(url).hostname or "job site",
                            result_message,
                        )
                    else:
                        await user_action_required(result_message)
                else:
                    final_status = STATUS_ERROR
                    state.errors_today += 1
                    await bot.notify(
                        f"❌ Application failed for **{title}** at **{company}**: "
                        f"{result_message}\n{url}"
                    )
            except Exception as exc:
                logger.exception("Application failed for %s", url)
                state.errors_today += 1
                await bot.notify(f"❌ Application error for **{title}** at **{company}**: {exc}")
            finally:
                await asyncio.to_thread(update_status, url, final_status)
                await asyncio.to_thread(
                    update_application_flags,
                    url,
                    automatic_apply=final_status == STATUS_APPLIED,
                )
    except Exception as exc:
        logger.exception("Job applier failed")
        await bot.notify(f"❌ Job applier failed: {exc}")
    finally:
        state.is_searching = False
        state.current_platform = ""
        state.current_job = ""

    try:
        updated_rows = await asyncio.to_thread(get_all_rows)
        final_snapshot_id = _write_sheet_snapshot(updated_rows, "final", config)
        numerator, denominator, ratio = application_goal_progress(updated_rows, config)
        await bot.notify(
            f"📊 Automatic-application progress: {numerator}/{denominator} "
            f"({ratio:.0%}); target 60%. Snapshots `{start_snapshot_id}` → `{final_snapshot_id}`."
        )
    except Exception:
        logger.exception("Could not calculate application goal progress")
