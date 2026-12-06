"""Bridge the Job Agent's sheet policy to Yaima/agent-apply's form engine.

The Job Agent retains ownership of eligibility, schedules, credentials, files,
notifications, and Google Sheets updates. This adapter passes one already
selected row to the MIT-licensed ATS form filler.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from integrations.accounts_log import get_account_for_hostname
from job_applier.identity_guard import application_identity_mismatch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
VENDOR_DIR = PROJECT_ROOT / "job_applier" / "vendor" / "job_agent_vendor"
if str(VENDOR_DIR.parent) not in sys.path:
    sys.path.insert(0, str(VENDOR_DIR.parent))

from job_agent_vendor import ats, llm  # noqa: E402
from job_agent_vendor.forms.apply import run as fill_and_apply  # noqa: E402

logger = logging.getLogger("job_applier.agent_apply")

_FAILED_LOGIN_HOSTS: set[str] = set()


def _xing_submission_confirmation(page_text: str) -> bool:
    """Recognize only explicit XING application-success wording."""
    text = re.sub(r"\s+", " ", str(page_text or "")).strip()
    return bool(re.search(
        r"\bapplication submitted\b|\byour application (?:was )?submitted\b|"
        r"\bbewerbung erfolgreich (?:gesendet|eingereicht)\b",
        text,
        re.I,
    ))

_XING_ALREADY_APPLIED_RX = re.compile(
    r"\byou applied for this job\b|\byou have already applied\b|"
    r"\bdu hast dich auf diese stelle beworben\b|"
    r"\bsie haben sich auf diese stelle beworben\b",
    re.I,
)


def _xing_already_applied_notice(text: str) -> bool:
    """Recognize XING's explicit prior-application notice without submitting."""
    return bool(_XING_ALREADY_APPLIED_RX.search(text or ""))


def _xing_unavailable_notice(text: str) -> bool:
    """Recognize the board's explicit withdrawn-listing message."""
    return bool(re.search(
        r"\bthis job ad (?:isn['’]t|is not) available\b|"
        r"\bdiese stellenanzeige ist nicht mehr verf[üu]gbar\b",
        text or "", re.I,
    ))

_CURSOR_MARKER = r"""(() => {
  const install = () => {
    if (document.getElementById('job-agent-cursor')) return;
    const marker = document.createElement('div');
    marker.id = 'job-agent-cursor';
    marker.style.cssText = 'position:fixed;left:-100px;top:-100px;width:34px;height:34px;'
      + 'border:5px solid #00e5ff;border-radius:50%;background:rgba(255,255,0,.18);'
      + 'box-shadow:0 0 0 3px #111,0 0 14px 5px rgba(0,229,255,.8);'
      + 'z-index:2147483647;pointer-events:none;transform:translate(-50%,-50%);';
    document.documentElement.appendChild(marker);
    const style = document.createElement('style');
    style.textContent = 'html, body, * { cursor: auto !important; }';
    document.documentElement.appendChild(style);
    const place = (x, y) => { marker.style.left = x + 'px'; marker.style.top = y + 'px'; };
    document.addEventListener('mousemove', e => place(e.clientX, e.clientY), true);
    document.addEventListener('pointermove', e => place(e.clientX, e.clientY), true);
    document.addEventListener('focusin', e => {
      const r = e.target && e.target.getBoundingClientRect ? e.target.getBoundingClientRect() : null;
      if (r && r.width && r.height) place(r.left + r.width / 2, r.top + r.height / 2);
    }, true);
  };
  if (document.documentElement) install();
  else document.addEventListener('DOMContentLoaded', install, {once:true});
})();"""


class AgentApplyResult:
    def __init__(self, status: str, message: str = "", pending_action: bool = False,
                 registration_detected: bool = False):
        self.status = status
        self.message = message
        self.pending_action = pending_action
        self.registration_detected = registration_detected


async def _close_browser_context(context, timeout: float = 10.0) -> None:
    """Bound Playwright cleanup so one broken page cannot hold the queue."""
    cancelled = None
    try:
        await asyncio.wait_for(context.close(), timeout=timeout)
        return
    except asyncio.CancelledError as exc:
        cancelled = exc
        logger.warning("Playwright context cleanup was cancelled; forcing browser shutdown")
    except asyncio.TimeoutError:
        logger.warning("Playwright context close timed out; forcing browser shutdown")
    except Exception as exc:
        logger.warning("Playwright context close failed (%s); forcing browser shutdown", type(exc).__name__)

    browser = getattr(context, "browser", None)
    if browser is not None:
        try:
            await asyncio.wait_for(browser.close(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Playwright browser shutdown timed out")
        except Exception as exc:
            logger.warning("Playwright browser shutdown failed (%s)", type(exc).__name__)
    if cancelled is not None:
        raise cancelled


def _retryable_form_stall(reason: str, detail: str) -> bool:
    """Identify engine/navigation stalls that need a retry, not candidate input."""
    if reason != "required-fields-unresolved":
        return False
    return bool(re.search(
        r"form did not advance|next-step control stayed disabled|exceeded the 12-step safety limit",
        str(detail or ""), re.I,
    ))


def _application_form_timeout(config) -> float:
    """Keep the browser watchdog aligned with the configured per-form limit."""
    try:
        seconds = float(getattr(config, "APPLICATION_FORM_TIMEOUT_SECONDS", 1800))
    except (TypeError, ValueError):
        seconds = 1800.0
    return min(1800.0, max(30.0, seconds))


def _profile_for_form(profile: dict, config, cv_path: Path, cover_letter_path: Path | None,
                     cover_letter_text: str = "") -> dict:
    from job_applier.documents import resolve_document_by_category, resolve_upload_document

    confirmed = {}
    try:
        import json
        confirmed = json.loads((PROJECT_ROOT / "user_confirmed_profile.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass

    name = str(profile.get("name") or "").strip()
    name_parts = name.split()
    skills = profile.get("skills") or {}
    if isinstance(skills, dict):
        skills = [str(item) for group in skills.values() if isinstance(group, (list, tuple)) for item in group]
    education = profile.get("education") or []
    experience = profile.get("experience") or []
    projects = profile.get("projects") or []
    languages = profile.get("languages") or []

    salary = confirmed.get("salary_expectation") or {}
    listing_employment_type = str(profile.get("job_employment_type") or "")
    relocation_preference = (
        str(confirmed.get("relocation_preference") or "")
        if re.search(r"full.?time|full time|vollzeit", listing_employment_type, re.I)
        else ""
    )
    salary_text = ""
    if isinstance(salary, dict) and salary.get("amount"):
        salary_text = f"€{salary['amount']} {salary.get('gross_or_net', 'gross')} per month minimum"

    email = config.APPLICATION_EMAIL or "candidate+jobs@example.com"
    candidate = {
        "full_name": name,
        "first_name": name_parts[0] if name_parts else "",
        "last_name": " ".join(name_parts[1:]) if len(name_parts) > 1 else "",
        "email": email,
        "phone": str(profile.get("phone") or ""),
        "gender": str(confirmed.get("gender") or ""),
        "salutation": str(confirmed.get("salutation") or ""),
        "birthplace": str(confirmed.get("birthplace") or ""),
        "place_of_birth": str(confirmed.get("birthplace") or ""),
        "linkedin": str(profile.get("linkedin") or ""),
        "website": str(profile.get("website") or profile.get("portfolio") or ""),
        "location": str(confirmed.get("city") or profile.get("location") or ""),
        "city": str(confirmed.get("city") or ""),
        "country": str(confirmed.get("country") or ""),
        "address": str(confirmed.get("home_address") or ""),
        "street": str(confirmed.get("street") or ""),
        "house_number": str(confirmed.get("house_number") or ""),
        "date_of_birth": str(confirmed.get("date_of_birth") or ""),
        "zip": str(confirmed.get("zip_code") or ""),
        "education": education,
        "experience": experience,
        "projects": projects,
        "skills": skills,
        "languages": languages,
        "resume_path": str(cv_path.resolve()),
        "cover_letter_path": str(cover_letter_path.resolve()) if cover_letter_path else "",
        "cv_text": str(profile.get("cv_local_text") or ""),
        "certificate_path": str(resolve_document_by_category(config.DOCUMENTS_DIR, "degree_certificate") or ""),
        "transcript_path": str(resolve_document_by_category(config.DOCUMENTS_DIR, "academic_transcript") or ""),
        "residence_permit_path": str(resolve_document_by_category(config.DOCUMENTS_DIR, "residence_permit") or ""),
    }
    # Drop empty facts so the form engine cannot mistake placeholders for evidence.
    candidate = {key: value for key, value in candidate.items() if value not in (None, "", [], {})}
    work = {
        "work_authorization": str(confirmed.get("work_authorization") or ""),
        "work_authorization_country": str(confirmed.get("work_authorization_country") or ""),
        "visa_status": str(confirmed.get("visa_status") or ""),
        "employment_types": confirmed.get("employment_types") or [],
        "relocation_preference": relocation_preference,
        "listing_employment_type": listing_employment_type,
        **({"robot_imitation_learning_years": str(
            confirmed["robot_imitation_learning_years"]
        )} if confirmed.get("robot_imitation_learning_years") is not None else {}),
        "requires_sponsorship": None,
        "salary_expectation": salary_text,
        "salary_monthly_amount": str(salary.get("amount") or "") if isinstance(salary, dict) else "",
        "salary_currency": str(salary.get("currency") or "") if isinstance(salary, dict) else "",
        "salary_gross_or_net": str(salary.get("gross_or_net") or "") if isinstance(salary, dict) else "",
        "notice_period": str(confirmed.get("earliest_start_date") or ""),
        "most_recent_employer": "",
        "current_title": "",
        "how_heard": "",
    }
    work = {key: value for key, value in work.items() if value not in (None, "", [], {})}
    custom_answers = ([{
        "match": r"cover.?letter|motivation letter|anschreiben|motivationsschreiben",
        "answer": cover_letter_text,
    }] if cover_letter_text else [])
    return {"candidate": candidate, "work": work, "answers": {"custom": custom_answers},
            "policy": {"min_confidence": 0.85}}


async def _xing_employer_application_url(page, url: str, title: str = "", company: str = "") -> str:
    """Follow only XING's explicit employer-site application link, when present."""
    import re
    from urllib.parse import urljoin, urlsplit

    host = (urlsplit(url).hostname or "").casefold()
    if host != "xing.com" and not host.endswith(".xing.com"):
        return url
    from job_applier.applypilot_adapter import _xing_context_matches_job

    async def selected_listing_context(link) -> bool:
        if not title or not company:
            return True
        try:
            contexts = await link.evaluate("""el => {
              const contexts = [];
              const isEmployerCta = node => /visit (?:the )?(?:employer|company) website|employer website|website des arbeitgebers|zur (?:unternehmens|arbeitgeber)[- ]website|(?:unternehmens|arbeitgeber)website besuchen/i.test((node.innerText || node.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim());
              for (let node = el, depth = 0; node && depth < 10; node = node.parentElement, depth++) {
                const text = (node.innerText || node.textContent || '').replace(/\\s+/g, ' ').trim();
                const ctas = Array.from(node.querySelectorAll('a,button,[role="link"],[role="button"]')).filter(isEmployerCta);
                if (isEmployerCta(node)) ctas.push(node);
                const targets = [...new Set(ctas.map(item => item.href || item.getAttribute('href') || '').filter(Boolean))];
                if (text && text.length <= 5000) contexts.push({text, targets, ctaCount: ctas.length});
              }
              return contexts;
            }""")
        except Exception:
            return False
        return any(
            isinstance(context, dict)
            and (
                len(context.get("targets") or []) == 1
                # XING may wrap one styled CTA in both an <a> and a <button>.
                or (len(context.get("targets") or []) == 0 and 1 <= context.get("ctaCount", 0) <= 2)
            )
            and _xing_context_matches_job(str(context.get("text") or ""), title, company)
            for context in contexts or ()
        )
    label = re.compile(
        r"visit (?:the )?(?:employer|company) website|employer website|"
        r"website des arbeitgebers|zur (?:unternehmens|arbeitgeber)[- ]website|"
        r"(?:unternehmens|arbeitgeber)website besuchen",
        re.I,
    )
    # Dismiss XING's privacy layer using its decline/customize path. Never
    # grant optional tracking consent as a side effect of applying. Its CMP
    # sometimes renders the controls inside a cross-origin frame.
    settings_rx = re.compile(
        r"edit or decline|manage (?:cookie|privacy)|cookie settings|privacy settings|einstellungen",
        re.I,
    )
    decline_rx = re.compile(
        r"^(?:reject|decline) (?:all|optional)|^only necessary|^essential only|"
        r"^necessary cookies only|^nur notwendige|^nur erforderliche|^alles ablehnen$",
        re.I,
    )
    for scope in list(page.frames):
        try:
            settings = scope.get_by_role("button", name=settings_rx)
            if await settings.count() and await settings.first.is_visible():
                await settings.first.click(timeout=5000)
                await page.wait_for_timeout(500)
            decline = scope.get_by_role("button", name=decline_rx)
            if await decline.count() and await decline.first.is_visible():
                await decline.first.click(timeout=5000)
                await page.wait_for_timeout(900)
                break
        except Exception:
            # If the site offers no clear decline path, leave the consent
            # dialog untouched and let normal blocked-form handling stop.
            continue

    for role in ("link", "button"):
        links = page.get_by_role(role, name=label)
        try:
            for index in range(min(await links.count(), 8)):
                href = (await links.nth(index).get_attribute("href") or "").strip()
                target = urljoin(page.url, href)
                target_host = (urlsplit(target).hostname or "").casefold()
                target_path = urlsplit(target).path.casefold()
                if (
                    (target_host == "xing.com" or target_host.endswith(".xing.com"))
                    and re.search(r"/jobs/(?:external-apply|apply|custom-apply)(?:/|$)", target_path)
                    and await selected_listing_context(links.nth(index))
                ):
                    return target
                if target.startswith("https://") and target_host and not (
                    target_host == "xing.com" or target_host.endswith(".xing.com")
                ):
                    if not await selected_listing_context(links.nth(index)):
                        continue
                    return target
        except Exception:
            continue

    # Some current XING pages render the application CTA as a button without
    # an href. It navigates in the same tab to XING's external-apply/account
    # gate. Follow that explicit action instead of treating the job detail
    # page as an application form.
    try:
        for role in ("button", "link"):
            actions = page.get_by_role(role, name=label)
            for index in range(min(await actions.count(), 4)):
                action = actions.nth(index)
                if not await action.is_visible():
                    continue
                if not await selected_listing_context(action):
                    continue
                before = page.url
                await action.click(timeout=5000)
                for _ in range(20):
                    if page.url != before:
                        break
                    await page.wait_for_timeout(250)
                if page.url != before:
                    target_host = (urlsplit(page.url).hostname or "").casefold()
                    target_path = urlsplit(page.url).path.casefold()
                    if (target_host == "xing.com" or target_host.endswith(".xing.com")) and (
                        "/jobs/external-apply/" in target_path
                        or "/jobs/apply" in target_path
                        or "/jobs/custom-apply" in target_path
                    ):
                        return page.url
                    if target_host and target_host != "xing.com" and not target_host.endswith(".xing.com"):
                        return page.url
    except Exception as exc:
        logger.debug("Could not follow XING's explicit application button (%s)", type(exc).__name__)

    # Some XING pages expose the handoff as a button which opens a new tab.
    try:
        for role in ("button", "link"):
            actions = page.get_by_role(role, name=label)
            for index in range(min(await actions.count(), 4)):
                action = actions.nth(index)
                if not await action.is_visible():
                    continue
                if not await selected_listing_context(action):
                    continue
                before = page.url
                try:
                    async with page.expect_popup(timeout=5000) as popup_info:
                        await action.click(timeout=5000)
                    popup = await popup_info.value
                    await popup.wait_for_load_state("domcontentloaded", timeout=15000)
                    target = popup.url
                    target_host = (urlsplit(target).hostname or "").casefold()
                    if target.startswith("https://") and target_host and not (
                        target_host == "xing.com" or target_host.endswith(".xing.com")
                    ):
                        await page.goto(target, wait_until="domcontentloaded", timeout=20000)
                        await popup.close()
                        return target
                    await popup.close()
                except Exception:
                    target_host = (urlsplit(page.url).hostname or "").casefold()
                    if page.url != before and target_host and not (
                        target_host == "xing.com" or target_host.endswith(".xing.com")
                    ):
                        return page.url
    except Exception:
        pass
    return url


async def _hoerbiger_application_url(page, url: str) -> str:
    """Follow HOERBIGER's explicit SuccessFactors application CTA safely."""
    host = (urlsplit(url).hostname or "").casefold()
    if host != "careers.hoerbiger.com":
        return url
    if (page.url or "") != url:
        await page.goto(url, wait_until="domcontentloaded", timeout=20000)
        await page.wait_for_timeout(700)
    try:
        cta = page.locator('a[href*="/talentcommunity/apply/"]').first
        if not await cta.count() or not await cta.is_visible(timeout=500):
            return page.url or url
        before_url = page.url
        before_pages = list(page.context.pages)
        await cta.click(timeout=5000)
        for _ in range(32):
            new_pages = [candidate for candidate in page.context.pages if candidate not in before_pages]
            if new_pages:
                popup = new_pages[-1]
                try:
                    await popup.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                target = str(popup.url or "")
                if target:
                    await page.goto(target, wait_until="domcontentloaded", timeout=20000)
                    try:
                        await popup.close()
                    except Exception:
                        pass
                    return page.url or target
            if (page.url or "") != before_url:
                return page.url
            await page.wait_for_timeout(250)
        return page.url or url
    except Exception as exc:
        logger.info("HOERBIGER application handoff did not complete (%s)", type(exc).__name__)
        return page.url or url


async def _generic_search_page_mismatch(page, title: str) -> bool:
    """Reject employer search/results pages that do not show the selected job."""
    try:
        body = await page.locator("body").inner_text(timeout=1800)
    except Exception:
        return False
    if not re.search(
        r"\b\d+\s+stelle\(n\)(?:\s+entsprechen\b|\s+entspricht\b)?|"
        r"\b\d+\s+(?:open\s+)?jobs?\b|"
        r"jobs? in [\wÄÖÜäöüß -]{2,50}|stellen(?:angebote)? in [\wÄÖÜäöüß -]{2,50}|"
        r"search results|job search results|nach offenen stellen suchen",
        body,
        re.I,
    ):
        return False
    tokens = [
        token.casefold()
        for token in re.findall(r"[\wÄÖÜäöüß]+", title or "", re.I)
        if len(token) >= 4 and token.casefold() not in {
            "mwd", "mdiv", "div", "wmd", "wdiv", "w", "d", "fuer", "und", "oder",
        }
    ]
    if not tokens:
        return True
    normalized_body = re.sub(r"[^\wÄÖÜäöüß]+", " ", body.casefold())
    matched = sum(token in normalized_body for token in tokens)
    required_matches = 1 if len(tokens) == 1 else max(2, (len(tokens) + 1) // 2)
    return matched < required_matches


async def _xing_handoff_identity_mismatch(page, source_url: str, target_url: str,
                                          title: str, company: str) -> str | None:
    try:
        page_title = await page.title()
    except Exception:
        page_title = ""
    try:
        headings = await page.locator("h1, h2, h3, [role=heading]").all_inner_texts()
    except Exception:
        headings = []
    try:
        body = await page.locator("body").inner_text(timeout=1200)
    except Exception:
        body = ""
    return application_identity_mismatch(
        expected_title=title, expected_company=company,
        source_url=source_url, target_url=target_url,
        page_title=page_title, headings=headings, body=body,
    )


def apply_job(*, url: str, title: str, company: str, location: str, source: str,
              description: str, score: float | None, profile: dict, config,
              cv_path: Path, cover_letter_path: Path | None,
              cover_letter_text: str = "", review: bool = False) -> AgentApplyResult:
    """Run one already-approved sheet row through the ATS form engine."""
    if review:
        # Preserve the existing explicit !diligent review path while the new
        # engine's ordinary, authorized path applies unattended.
        from job_applier.applypilot_adapter import apply_job as applypilot_job
        return applypilot_job(
            url=url, title=title, company=company, location=location, source=source,
            description=description, score=score, profile=profile, config=config,
            cv_path=cv_path, cover_letter_path=cover_letter_path,
            cover_letter_text=cover_letter_text, review=True,
        )

    from integrations.external_ai_authorization import application_forms_authorized
    if not application_forms_authorized():
        return AgentApplyResult("pending_action", "DeepSeek application-form authorization is not active.", True)
    if not config.DEEPSEEK_API_KEY:
        return AgentApplyResult("pending_action", "DeepSeek is not configured for authorized form filling.", True)
    llm.configure(config.DEEPSEEK_API_KEY, config.AI_MODEL, "https://api.deepseek.com/v1")
    candidate = _profile_for_form(profile, config, cv_path, cover_letter_path, cover_letter_text)
    if source:
        candidate["work"]["how_heard"] = str(source)

    async def _run() -> dict:
        from playwright.async_api import async_playwright

        screenshot_dir = PROJECT_ROOT / "screenshots" / "agent_apply"
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        url_key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]
        screenshot = screenshot_dir / f"agent_apply_{url_key}.png"
        browser_dir = PROJECT_ROOT / "sessions" / "agent_apply_profile"
        browser_dir.mkdir(parents=True, exist_ok=True)
        async with async_playwright() as playwright:
            launch_args = {"headless": bool(config.HEADLESS)}
            executable = str(getattr(config, "BROWSER_EXECUTABLE_PATH", "") or "").strip()
            if executable:
                launch_args["executable_path"] = executable
            context = await playwright.chromium.launch_persistent_context(
                str(browser_dir), **launch_args,
            )
            try:
                await context.add_init_script(_CURSOR_MARKER)
                page = context.pages[0] if context.pages else await context.new_page()
                application_url = url
                if "xing.com" in (urlsplit(url).hostname or "").casefold():
                    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    await page.wait_for_timeout(1800)
                    try:
                        listing_text = await page.locator("body").inner_text(timeout=1500)
                    except Exception:
                        listing_text = ""
                    if _xing_already_applied_notice(listing_text):
                        return {
                            "status": "already_applied",
                            "reason": "already-applied",
                            "detail": "XING shows that an application for this listing was already submitted. No duplicate application was sent.",
                        }
                    if _xing_unavailable_notice(listing_text):
                        await page.screenshot(path=str(screenshot), full_page=True)
                        logger.info("XING explicitly reports the selected job ad is unavailable: %s", url)
                        return {
                            "status": "failed", "reason": "posting-closed",
                            "detail": "XING explicitly states this job ad is unavailable. No form data was entered.",
                        }
                    application_url = await _xing_employer_application_url(page, url, title, company)
                    application_host = (urlsplit(application_url).hostname or "").casefold()
                    logger.info(
                        "Resolved XING application handoff (expected=%s — %s; source=%s; destination=%s%s)",
                        company, title, urlsplit(url).path, application_host,
                        urlsplit(application_url).path,
                    )
                    if application_host == "careers.hoerbiger.com":
                        # The XING CTA returns a SuccessFactors landing URL.
                        # Navigate to that host before looking for HOERBIGER's
                        # actual talent-community apply link. Searching the
                        # still-open XING DOM for that link leaves the adapter
                        # on the board and can fall through to a generic
                        # employer results page with no form controls.
                        await page.goto(application_url, wait_until="domcontentloaded", timeout=30000)
                        await page.wait_for_timeout(1200)
                        application_url = await _hoerbiger_application_url(page, application_url)
                        if page.url and page.url.startswith("https://"):
                            application_url = page.url
                    mismatch_reason = await _xing_handoff_identity_mismatch(
                        page, url, application_url, title, company,
                    )
                    if mismatch_reason:
                        checkpoint_dir = PROJECT_ROOT / "screenshots" / "agent_apply" / "checkpoints"
                        checkpoint_dir.mkdir(parents=True, exist_ok=True)
                        checkpoint = checkpoint_dir / (
                            f"{datetime.now().astimezone():%Y%m%d_%H%M%S}_"
                            f"{url_key[:10]}_xing_handoff_mismatch.png"
                        )
                        try:
                            await page.screenshot(path=str(checkpoint), full_page=True, timeout=10000)
                        except Exception:
                            pass
                        logger.error("Stopped mismatched XING handoff before form entry: %s", mismatch_reason)
                        return {
                            "status": "failed",
                            "reason": "job-listing-mismatch",
                            "detail": mismatch_reason,
                        }
                    if await _generic_search_page_mismatch(page, title):
                        checkpoint_dir = PROJECT_ROOT / "screenshots" / "agent_apply" / "checkpoints"
                        checkpoint_dir.mkdir(parents=True, exist_ok=True)
                        checkpoint = checkpoint_dir / (
                            f"{datetime.now().astimezone():%Y%m%d_%H%M%S}_"
                            f"{url_key[:10]}_job_listing_mismatch.png"
                        )
                        try:
                            await page.screenshot(path=str(checkpoint), full_page=True, timeout=10000)
                        except Exception:
                            pass
                        logger.warning(
                            "Stopped before form actions: %s opened a generic search page without the selected title %r",
                            application_url, title,
                        )
                        return {
                            "status": "failed",
                            "reason": "job-listing-mismatch",
                            "detail": "The employer site opened a general job-search results page instead of the selected listing. No form data was entered or submitted.",
                        }
                credentials = get_account_for_hostname(application_url)
                application_host = (urlsplit(application_url).hostname or "").casefold().removeprefix("www.")
                if credentials and application_host in _FAILED_LOGIN_HOSTS:
                    logger.info("Skipping another rejected saved-login attempt for %s", application_host)
                    return {
                        "status": "exception",
                        "reason": "invalid-saved-credentials",
                        "detail": "Credentials for this host were rejected earlier in this run.",
                    }
                ats_type = ats.classify(application_url)
                job = {"company": company, "title": title, "location": location,
                       "url": application_url, "description": description or "", "score": score}
                candidate_data = candidate.get("candidate") or {}
                registration = {
                    "profile": {
                        # Keep account registration on the base Gmail address.
                        # The candidate profile still uses APPLICATION_EMAIL
                        # for application contact fields after registration.
                        "email": str(
                            getattr(config, "REGISTRATION_FALLBACK_EMAIL", "candidate@example.com")
                            or "candidate@example.com"
                        ).strip(),
                        "first_name": str(candidate_data.get("first_name") or "").strip(),
                        "last_name": str(candidate_data.get("last_name") or "").strip(),
                    },
                    "log_path": config.ACCOUNTS_LOG_FILE,
                    "company": company,
                    "job_title": title,
                    "url": application_url,
                }
                result = await fill_and_apply(
                    page, application_url, ats_type, candidate, job, str(screenshot),
                    live=True, credentials=credentials,
                    registration=registration,
                )
                # XING's confirmation route can render its success page after the
                # generic engine has lost the submit button during navigation.
                # Count it only when the live page itself states the application
                # was submitted; a click or account-creation message is insufficient.
                if application_host == "xing.com" and result.get("status") != "submitted":
                    try:
                        confirmation_text = await page.locator("body").inner_text(timeout=1200)
                    except Exception:
                        confirmation_text = ""
                    if _xing_submission_confirmation(confirmation_text):
                        result = {
                            **result,
                            "status": "submitted",
                            "reason": "site-confirmation",
                            "detail": "XING displayed its explicit ‘Application submitted’ confirmation.",
                        }
                logger.info(
                    "Application flow outcome (host=%s, status=%s, reason=%s)",
                    application_host, result.get("status"), result.get("reason"),
                )
                if str(result.get("reason") or "").casefold() == "invalid-saved-credentials" and credentials:
                    _FAILED_LOGIN_HOSTS.add(application_host)
                    logger.warning("Saved credentials were rejected by %s; further sign-in retries will be skipped this run", application_host)
                try:
                    await page.screenshot(path=str(screenshot), full_page=True)
                except Exception:
                    pass
                result["registration_detected"] = bool(
                    getattr(page, "_job_agent_registration_detected", False))
                return result
            finally:
                await _close_browser_context(context)

    try:
        # A site with a stalled browser or form step must not hold the whole
        # sheet queue indefinitely. The async body closes its Playwright
        # context in `finally` when this deadline cancels the current job.
        form_timeout = _application_form_timeout(config)
        result = asyncio.run(asyncio.wait_for(_run(), timeout=form_timeout))
    except asyncio.TimeoutError:
        logger.warning("ATS application flow timed out for %s", url)
        return AgentApplyResult("failed", f"The application flow timed out after {int(form_timeout / 60)} minutes.")
    except Exception as exc:
        # Keep any browser input values out of logs and notification details.
        logger.error("ATS application engine failed for %s (%s)", url, type(exc).__name__)
        return AgentApplyResult("failed", f"The application engine failed ({type(exc).__name__}).")

    reason = str(result.get("reason") or "")
    detail = str(result.get("detail") or result.get("unmapped") or "Application did not complete.")
    registration = bool(result.get("registration_detected"))
    if result.get("status") == "submitted":
        return AgentApplyResult("applied", detail, registration_detected=registration)
    if result.get("status") == "already_applied":
        return AgentApplyResult("already_applied", detail, registration_detected=registration)
    if reason in {"posting-closed", "closed", "job-not-found"}:
        return AgentApplyResult("closed", detail, registration_detected=registration)
    if _retryable_form_stall(reason, detail):
        return AgentApplyResult("failed", f"{reason}: {detail}", registration_detected=registration)
    pending_reasons = {
        "login-wall", "invalid-saved-credentials", "captcha-needs-human",
        "recaptcha-v3-apply-by-hand", "required-fields-unresolved",
        "ai-policy-human-required", "required file", "registration-required",
        "email-verification-required",
    }
    if reason in pending_reasons or result.get("status") == "dry-run-ok":
        if reason == "login-wall":
            detail = "The site requires account sign-in or registration, and no matching saved credentials were available."
        elif reason == "registration-required":
            detail = f"Account registration needs a required field or supported registration control: {detail}"
        elif reason == "email-verification-required":
            detail = "The account was created and its credentials were saved locally. The site requires email verification before the application can continue."
        elif reason == "invalid-saved-credentials":
            detail = "The site rejected the saved account credentials. Update them before retrying."
        elif reason in {"captcha-needs-human", "recaptcha-v3-apply-by-hand"}:
            detail = "The site requires a CAPTCHA or verification step. The application was not submitted."
        elif reason == "required-fields-unresolved":
            detail = f"A required application field needs confirmed information: {detail}"
        return AgentApplyResult("pending_action", f"{reason or 'application-paused'}: {detail}", True, registration)
    return AgentApplyResult("failed", f"{reason or 'application-failed'}: {detail}", registration_detected=registration)
