"""
LinkedIn Jobs scraper.

Flow:
  1. login()              – signs in (skipped if session cookie valid)
  2. search_jobs()        – yields JobListing dicts for each result page
  3. apply_easy_apply()   – steps through the Easy Apply modal

LinkedIn has strong anti-bot measures; we:
  • run in a visible browser (headless=False)
  • add human-like delays between every action
  • persist the session cookie so we log in only once
"""
import asyncio
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import AsyncGenerator
from urllib.parse import urlparse, urlencode

from playwright.async_api import Page

from .base import BaseScraper
from .common import fetch_html

from bs4 import BeautifulSoup

logger = logging.getLogger("linkedin")


def _credential_context(hostname: str, saved) -> str:
    if saved:
        return (
            f"[SAVED ACCOUNT CREDENTIALS AVAILABLE FOR {hostname}. Use exact field-value placeholders "
            "__SAVED_ACCOUNT_EMAIL__ and __SAVED_ACCOUNT_PASSWORD__. Never include credential values in prompts. "
            "If mandatory sign-in or registration blocks the job, use these placeholders.]"
        )
    return (
        f"[NO SAVED ACCOUNT CREDENTIALS FOR {hostname}. If sign-in or account registration is mandatory "
        "and there is no guest path, return account_required without submitting registration.]"
    )


def _resolve_saved_credential(value: str, url: str) -> tuple[str, bool]:
    if value not in ("__SAVED_ACCOUNT_EMAIL__", "__SAVED_ACCOUNT_PASSWORD__"):
        return value, False
    from integrations.accounts_log import get_account_for_hostname
    credentials = get_account_for_hostname(url)
    if not credentials:
        return "", True
    return credentials[0 if value == "__SAVED_ACCOUNT_EMAIL__" else 1], True


def _is_dead_end_redirect(old_url: str, new_url: str) -> bool:
    """
    Return True when a click navigated to an obvious dead-end — company homepage,
    social-media profile, /about page, etc. — rather than an application step.
    """
    if not new_url or new_url == old_url or new_url.startswith("about:"):
        return False
    try:
        old_p = urlparse(old_url)
        new_p = urlparse(new_url)
    except Exception:
        return False

    new_host = new_p.netloc.lower()
    if new_host.startswith("www."):
        new_host = new_host[4:]
    new_path = (new_p.path or "/").lower()

    # Social media / job boards that are never part of an application form
    _JUNK_HOSTS = {
        "twitter.com", "x.com", "facebook.com", "instagram.com",
        "youtube.com", "xing.com", "glassdoor.com", "kununu.com",
    }
    if new_host in _JUNK_HOSTS:
        return True

    # LinkedIn-specific: navigated away from the jobs section
    if "linkedin.com" in new_host:
        old_path = (old_p.path or "/").lower()
        was_on_job = "/jobs/" in old_path or "/jobs" == old_path.rstrip("/")
        is_on_job  = "/jobs/" in new_path or "/jobs" == new_path.rstrip("/")
        if was_on_job and not is_on_job:
            _linkedin_dead = ("/company/", "/feed", "/in/", "/messaging",
                              "/notifications", "/mynetwork")
            if any(new_path.startswith(d) for d in _linkedin_dead) or new_path in ("/", ""):
                return True

    # Root / pure homepage
    if new_path in ("/", ""):
        return True

    # Common non-application subpaths — only flag when no apply-hint follows
    _DEAD_STARTS = (
        "/about", "/about-us", "/company/about",
        "/news", "/blog", "/press", "/media",
        "/investors", "/contact", "/impressum",
        "/datenschutz", "/privacy", "/legal",
    )
    _APPLY_HINTS = ("apply", "job", "career", "stelle", "bewerbung",
                    "application", "form", "hiring", "talent")
    for dead in _DEAD_STARTS:
        if new_path.startswith(dead):
            remainder = new_path[len(dead):]
            if not any(hint in remainder for hint in _APPLY_HINTS):
                return True

    return False


def _detect_loop(history: list[tuple]) -> tuple[bool, str]:
    """
    Detect repetitive / cycling patterns in (action, element, value) history.
    Scroll actions are excluded so legitimate repeated scrolling isn't flagged.
    Returns (is_loop, human-readable description).
    """
    significant = [(a, e, v) for a, e, v in history if a != "scroll"]
    if len(significant) < 4:
        return False, ""

    recent = significant[-12:]
    keys = [(a, e) for a, e, v in recent]

    # Same (action, element) 4+ times in last 12
    counts = Counter(keys)
    for (a, e), cnt in counts.items():
        if cnt >= 4:
            return True, f"'{a} → {e}' repeated {cnt}×"

    # 2-step cycle: A B A B in last 4
    if len(keys) >= 4:
        k = keys[-4:]
        if k[0] == k[2] and k[1] == k[3] and k[0] != k[1]:
            return True, (
                f"cycling: {k[0][0]}({k[0][1]}) ↔ {k[1][0]}({k[1][1]})"
            )

    # 3-step cycle: A B C A B C in last 6
    if len(keys) >= 6:
        k = keys[-6:]
        if k[:3] == k[3:]:
            cycle = " → ".join(f"{a}({e})" for a, e in k[:3])
            return True, f"3-step cycle: {cycle}"

    return False, ""


async def _ask_gemini_loop_break(
    page: Page,
    api_key: str,
    model: str,
    loop_desc: str,
    thought: str,
    job_title: str,
    company: str,
    profile: dict,
) -> str:
    """Ask Gemini for a concrete instruction to break out of a detected loop."""
    import logging as _log
    from io import BytesIO
    import PIL.Image
    from agent import llm
    from job_applier.form_filler import _profile_summary

    _logger = _log.getLogger("linkedin")
    screenshot_bytes = await page.screenshot(type="png")
    img = PIL.Image.open(BytesIO(screenshot_bytes))
    img.thumbnail((1280, 800))
    buf = BytesIO()
    img.save(buf, format="PNG")

    prompt = (
        f"You are an AI agent completing a job application for '{job_title}' at '{company}'.\n\n"
        f"CANDIDATE PROFILE:\n{_profile_summary(profile)}\n\n"
        f"PROBLEM: You are stuck in a loop. Pattern detected: {loop_desc}\n"
        f"Your last reasoning: {thought}\n\n"
        "Study the current screenshot carefully. Provide ONE specific instruction that "
        "will break out of this loop and make progress on the application. For example:\n"
        "  • 'Scroll down — the submit button is not yet visible'\n"
        "  • 'The nationality dropdown is still empty — select the confirmed nationality from the profile'\n"
        "  • 'Click the Next button visible at the bottom of the form'\n"
        "  • 'The phone number field needs a value — fill it with the candidate phone'\n"
        "  • 'A required field has a red border near the top — fill it before submitting'\n\n"
        "Reply with ONLY the instruction text — no JSON, no preamble, no explanation."
    )

    try:
        suggestion = await asyncio.get_running_loop().run_in_executor(
            None, lambda: llm.call_vision(prompt, buf.getvalue(), api_key, model)
        )
        suggestion = suggestion.strip()
        _logger.info("AI loop-break suggestion: %s", suggestion)
        return suggestion
    except Exception as exc:
        _logger.warning("AI loop-break call failed: %s", exc)
        return ""


@dataclass
class JobListing:
    title: str = ""
    company: str = ""
    location: str = ""
    url: str = ""
    description: str = ""
    is_easy_apply: bool = False
    platform: str = "LinkedIn"
    job_id: str = ""
    posted: str = ""


class LinkedInScraper(BaseScraper):
    profile_name = "linkedin_profile"
    BASE = "https://www.linkedin.com"
    LOGIN_URL = "https://www.linkedin.com/login"
    JOBS_URL = "https://www.linkedin.com/jobs/search/"
    search_only = True

    async def is_logged_in(self, page: Page) -> bool:
        await page.goto(self.BASE, wait_until="domcontentloaded")
        await asyncio.sleep(2)
        return "feed" in page.url or "mynetwork" in page.url

    async def login(self, page: Page, notify_fn=None, ask_user_fn=None) -> bool:
        if await self.is_logged_in(page):
            return True

        email = self.config.LINKEDIN_EMAIL
        password = self.config.LINKEDIN_PASSWORD
        if not email or not password:
            from integrations.accounts_log import get_account_for_hostname
            saved = get_account_for_hostname(self.LOGIN_URL)
            if saved:
                email, password = saved
                logger.info("Using saved LinkedIn account credentials; values hidden.")
        if not email or not password:
            logger.warning("LinkedIn sign-in requires saved credentials.")
            return False

        await page.goto(self.LOGIN_URL, wait_until="domcontentloaded")
        await self.human_delay()

        async def fill_first_visible(selectors: tuple[str, ...], value: str) -> bool:
            for selector in selectors:
                try:
                    locator = page.locator(selector)
                    for index in range(await locator.count()):
                        field = locator.nth(index)
                        if not await field.is_visible() or not await field.is_enabled():
                            continue
                        await field.fill(value, timeout=4000)
                        if await field.input_value() == value:
                            return True
                except Exception:
                    continue
            return False

        username_filled = await fill_first_visible((
            'input[name="session_key"]',
            "input#session_key",
            "input#username",
            'input[autocomplete="username"]',
            'input[type="email"]',
            'input[name="email"]',
            'input[type="text"]',
        ), email)
        await self.human_delay()
        password_filled = await fill_first_visible((
            'input[name="session_password"]',
            "input#session_password",
            "input#password",
            'input[autocomplete="current-password"]',
            'input[type="password"]',
        ), password)
        if not username_filled or not password_filled:
            logger.warning("Could not fill LinkedIn's username/password fields; values hidden.")
            return False
        await self.human_delay()
        submitted = False
        for locator in (
            page.get_by_role("button", name=re.compile(r"einloggen|anmelden|sign in", re.I)),
            page.locator('button[type="submit"]'),
            page.locator('input[type="submit"]'),
        ):
            try:
                candidate = locator.first
                if await candidate.is_visible() and await candidate.is_enabled():
                    await candidate.click(timeout=5000)
                    submitted = True
                    break
            except Exception:
                continue
        if not submitted:
            logger.warning("LinkedIn sign-in button was not available; credentials were not submitted.")
            return False
        logger.info("Submitted the LinkedIn sign-in form; checking the resulting page.")
        await asyncio.sleep(7)

        # Handle any verification / captcha challenge
        if notify_fn and ask_user_fn:
            resolved = await self.handle_obstacle(
                page, notify_fn, ask_user_fn, context="LinkedIn login"
            )
            if not resolved:
                return False

        await self.save_session()
        path = (urlparse(page.url).path or "").casefold()
        logged_in = any(part in path for part in ("/feed", "/mynetwork")) and "/login" not in path
        if not logged_in:
            logger.warning("LinkedIn stayed outside an authenticated feed after sign-in; no application was submitted.")
        return logged_in

    async def search_jobs(
        self, keyword: str, location: str, max_pages: int = 5
    ) -> AsyncGenerator[JobListing, None]:
        import logging
        logger = logging.getLogger("linkedin")

        seen: set[str] = set()

        for page_num in range(max_pages):
            url = (
                "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?"
                + urlencode({
                    "keywords": keyword,
                    "location": location,
                    "start": page_num * 10,
                })
            )
            try:
                soup = BeautifulSoup(await fetch_html(url), "html.parser")
            except Exception as exc:
                logger.warning("LinkedIn guest search failed for %r: %s", keyword, exc)
                return
            cards = soup.select(".base-card")
            logger.info("Guest API page %d — found %d cards for %r", page_num + 1, len(cards), keyword)
            if not cards:
                break

            for card in cards:
                link_el = card.select_one("a.base-card__full-link[href], a[href*='/jobs/view/']")
                title_el = card.select_one(".base-search-card__title")
                title = title_el.get_text(" ", strip=True) if title_el else ""
                href = link_el.get("href", "") if link_el else ""
                if not title or not href:
                    continue
                job_url = href.split("?")[0]
                if job_url in seen:
                    continue
                seen.add(job_url)
                company_el = card.select_one(".base-search-card__subtitle")
                location_el = card.select_one(".job-search-card__location")
                desc_el = card.select_one(".job-search-card__snippet")
                yield JobListing(
                    title=title,
                    company=company_el.get_text(" ", strip=True) if company_el else "",
                    location=location_el.get_text(" ", strip=True) if location_el else "",
                    url=job_url,
                    description=desc_el.get_text(" ", strip=True) if desc_el else "",
                    platform="LinkedIn",
                )

            await self.human_delay()

    async def get_job_details(self, page: Page, listing: JobListing) -> JobListing:
        if page is None:
            return listing
        await page.goto(listing.url, wait_until="load")
        await asyncio.sleep(3)

        try:
            desc_el = await page.query_selector(
                ".jobs-description__content,"
                ".jobs-box__html-content,"
                "[class*='description__content']"
            )
            if desc_el:
                listing.description = (await desc_el.inner_text()).strip()
        except Exception:
            pass

        try:
            posted_el = await page.query_selector(
                ".jobs-unified-top-card__posted-date,"
                "[class*='posted-date'],"
                "[class*='time-posted'],"
                "span[class*='listed-date'],"
                "time"
            )
            if posted_el:
                listing.posted = (await posted_el.inner_text()).strip()
        except Exception:
            pass

        listing.is_easy_apply = await page.evaluate(
            "() => [...document.querySelectorAll('button, a[href]')]"
            ".some(el => (el.innerText || '').trim().toLowerCase() === 'easy apply')"
        )
        return listing

    async def is_listing_active(self, page: Page) -> bool:
        """Return false only for clear page-level signals that a role has closed."""
        closed_signals = (
            "this job is no longer available",
            "this job posting is no longer available",
            "job is closed",
            "position has been filled",
            "no longer accepting applications",
            "job posting has expired",
            "the job has expired",
            "stelle ist nicht mehr verfügbar",
            "bewerbung ist nicht mehr möglich",
            "bewerbungsfrist ist abgelaufen",
            "position wurde bereits besetzt",
        )
        try:
            content = (await page.locator("body").inner_text()).casefold()[:5000]
            page_title = (await page.title()).casefold()
            combined = f"{page_title}\n{content}"
            return not any(signal in combined for signal in closed_signals)
        except Exception:
            # A transient text-read failure is inconclusive; leave it for normal handling.
            return True

    async def apply_external(
        self,
        page: Page,
        listing: JobListing,
        profile: dict,
        cv_pdf_path: str,
        notify_fn,
        ask_user_fn,
        api_key: str,
        model: str,
        get_instruction_fn=None,
        documents_dir: str = "",
        diligent: bool = False,
        set_afk_fn=None,
        on_account_required_fn=None,
        on_user_action_required_fn=None,
    ) -> bool:
        """
        Apply to a job that redirects to a company career page (Greenhouse, Lever,
        Workday, Personio, etc.). Uses Gemini vision to classify each page state
        and decide the right action rather than relying on keyword matching.
        """
        import logging
        from job_applier.form_filler import (
            gemini_plan, execute_action, smart_scroll,
            is_submit_action, verify_submission, diligent_review,
        )
        from integrations.accounts_log import log_account, get_account_for_hostname

        logger = logging.getLogger("linkedin")

        acct_ctx = ""
        _credential_host = ""

        # Track credentials if an account is created during this application
        tracked_email: str = ""
        tracked_password: str = ""
        _account_explicitly_saved: bool = False

        def _save_account(site_url: str, email: str, password: str) -> None:
            nonlocal tracked_email, tracked_password, _account_explicitly_saved
            tracked_email = email
            tracked_password = password
            _account_explicitly_saved = True
            try:
                log_account(
                    self.config.ACCOUNTS_LOG_FILE,
                    listing.company, listing.title, site_url, email, password,
                )
            except Exception as _exc:
                logger.warning("_save_account: log_account failed: %s", _exc)

        from job_applier.ats_adapter import open_application_page

        # Greenhouse and Lever pages are opened using the direct-form navigation
        # hooks from the integrated ATS adapter. All other sites keep the existing
        # Apply-button and vision-driven flow.
        ats_form_ready = await open_application_page(page, listing.url)
        await asyncio.sleep(3)
        await self.dismiss_cookie_banner(page)
        if not await self.is_listing_active(page):
            listing.is_closed = True
            logger.info("Skipping closed listing: %s", listing.url)
            return False

        # ── Find and click the Apply / Apply on company site button ─────────────
        # Match a wide range of apply-button text variants (excluding Easy Apply).
        all_btns = await page.evaluate(
            "() => [...document.querySelectorAll('button, a[href]')]"
            ".map(b => b.innerText.trim()).filter(t => t)"
        )
        logger.info("Clickables on page: %s", all_btns)
        _APPLY_BTN_JS = """() => {
            const norm = s => (s || '').trim().toLowerCase();
            const isApply = t => (
                t === 'apply' || t === 'apply now' || t === 'apply online' ||
                t.startsWith('apply on') || t.startsWith('apply for') ||
                t.startsWith('apply to') || t.startsWith('apply with') ||
                t.startsWith('jetzt bewerben') || t === 'bewerben' ||
                t === 'apply here' || t === 'apply today'
            );
            const isEasy = t => t.includes('easy') || t.includes('easy apply');
            for (const el of document.querySelectorAll('button, a[href], a[role="button"]')) {
                const t = norm(el.innerText || el.textContent || '');
                const lbl = norm(el.getAttribute('aria-label') || '');
                if ((isApply(t) || isApply(lbl)) && !isEasy(t) && !isEasy(lbl))
                    return el;
            }
            return null;
        }"""
        if ats_form_ready:
            # The ATS adapter already opened the actual application form. An
            # "Apply" button on this page is likely its submit control, so let
            # the existing form agent inspect it instead of clicking it here.
            apply_btn = None
        else:
            apply_btn = await page.evaluate_handle(_APPLY_BTN_JS)
            apply_btn = apply_btn.as_element() if apply_btn else None

        if not apply_btn and not ats_form_ready:
            # Fallback: maybe the listing was mis-classified and Easy Apply is present
            has_easy = await page.evaluate(
                "() => [...document.querySelectorAll('button, a[href]')]"
                ".some(el => (el.innerText || '').trim().toLowerCase() === 'easy apply')"
            )
            if has_easy:
                if listing.platform.casefold() == "linkedin":
                    logger.info("No external Apply button found; switching to LinkedIn Easy Apply for %s", listing.url)
                    listing.is_easy_apply = True
                    return await self.apply_easy_apply(
                        page, listing, profile, cv_pdf_path,
                        notify_fn, ask_user_fn, api_key, model,
                        get_instruction_fn=get_instruction_fn,
                        documents_dir=documents_dir,
                        set_afk_fn=set_afk_fn,
                        on_account_required_fn=on_account_required_fn,
                    )
                easy_btn = await page.evaluate_handle(
                    """() => [...document.querySelectorAll('button, a[href], a[role="button"]')]
                        .find(el => /^(easy apply|quick apply|schnellbewerbung|bewerbung starten)$/i
                            .test((el.innerText || el.textContent || '').trim())) || null"""
                )
                apply_btn = easy_btn.as_element() if easy_btn else None

            if not apply_btn:
                screenshot = await self.take_screenshot(page, "apply_btn_missing")
                await notify_fn(
                    f"⚠️ Could not find Apply button for **{listing.title}** @ **{listing.company}**\n"
                    f"Buttons found: {all_btns}",
                    screenshot,
                )
                return False

        if apply_btn:
            await apply_btn.scroll_into_view_if_needed()
            await asyncio.sleep(0.5)
            try:
                await apply_btn.click(force=True)
            except Exception:
                await page.evaluate("el => el.click()", apply_btn)

            await asyncio.sleep(4)

        # Switch to new tab if the career page opened in one
        if len(page.context.pages) > 1:
            page = page.context.pages[-1]

        # ── Ensure we've left LinkedIn before entering the form-filling loop ──
        # If the click didn't navigate us away, retry: first with a broader DOM
        # search, then (if that also finds nothing) with a targeted Gemini vision
        # call so unusual button labels are never missed.
        _bypass_attempts = 0
        while "linkedin.com" in page.url.lower() and _bypass_attempts < 4:
            _bypass_attempts += 1
            logger.info(
                "Still on LinkedIn after apply click (attempt %d) — "
                "looking for external apply link",
                _bypass_attempts,
            )
            # Scroll to reveal buttons that may be below the fold
            await page.mouse.wheel(0, 400)
            await asyncio.sleep(1.2)

            # DOM search: any visible link/button whose text contains "apply"
            _ext_btn = await page.evaluate_handle("""() => {
                const norm = s => (s || '').trim().toLowerCase();
                const skip = ['easy apply', 'easy-apply', 'save', 'share', 'follow',
                              'report', 'dismiss', 'skip', 'learn more'];
                for (const el of document.querySelectorAll('button, a[href], a[role="button"]')) {
                    const t = norm(el.innerText || el.textContent || '');
                    const lbl = norm(el.getAttribute('aria-label') || '');
                    const text = t || lbl;
                    if (!text.includes('apply')) continue;
                    if (skip.some(s => text.includes(s))) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0 && r.top >= 0 && r.bottom <= window.innerHeight)
                        return el;
                }
                return null;
            }""")
            _ext_btn = _ext_btn.as_element() if _ext_btn else None

            if _ext_btn:
                logger.info("DOM: found apply link on LinkedIn page — clicking")
                try:
                    await _ext_btn.scroll_into_view_if_needed()
                    await asyncio.sleep(0.3)
                    await _ext_btn.click(force=True)
                except Exception:
                    await page.evaluate("el => el.click()", _ext_btn)
                await asyncio.sleep(4)
                if len(page.context.pages) > 1 and page.context.pages[-1] is not page:
                    page = page.context.pages[-1]
                    await asyncio.sleep(2)
            else:
                # DOM found nothing — use Gemini vision to locate the apply button
                logger.info("DOM search found nothing — asking Gemini to locate apply button")
                _bypass_ctx = (
                    "[BYPASS MODE] You are on a LinkedIn job listing page. "
                    "Your ONLY task is to click the button or link that opens the "
                    "company's EXTERNAL application page. Typical labels: 'Apply', "
                    "'Apply Now', 'Apply Online', 'Apply on company website', "
                    "'Jetzt bewerben'. Do NOT click Easy Apply or any LinkedIn-internal "
                    "button. Return exactly ONE click action — no scroll, nothing else."
                )
                try:
                    _, _bypass_actions = await gemini_plan(
                        page, profile, api_key, model,
                        job_title=listing.title, company=listing.company,
                        extra_context=_bypass_ctx,
                    )
                    _ba = _bypass_actions[0] if _bypass_actions else {}
                    if _ba.get("action") == "click":
                        logger.info("Gemini bypass: clicking '%s'", _ba.get("element", ""))
                        await execute_action(page, _ba, cv_pdf_path)
                        await asyncio.sleep(4)
                        if len(page.context.pages) > 1 and page.context.pages[-1] is not page:
                            page = page.context.pages[-1]
                            await asyncio.sleep(2)
                    else:
                        logger.warning("Gemini bypass returned non-click action: %s", _ba)
                except Exception as _bypass_exc:
                    logger.warning("Gemini bypass error: %s", _bypass_exc)

        if "linkedin.com" in page.url.lower():
            logger.warning(
                "Could not navigate away from LinkedIn after %d attempts — "
                "entering Gemini loop with LinkedIn context",
                _bypass_attempts,
            )
            await notify_fn(
                f"⚠️ Still on LinkedIn after {_bypass_attempts} apply-click attempts — "
                "letting Gemini take over."
            )

        logger.info("Opened external application page for %s at %s", listing.url, page.url)

        # Check accounts store — reuse existing credentials if we've been here before
        _existing_acct = get_account_for_hostname(page.url)
        if _existing_acct:
            _credential_host = urlparse(page.url).hostname or ""
            logger.info("Found saved account credentials for %s", _credential_host)
            acct_ctx = _credential_context(_credential_host, _existing_acct)
        else:
            _credential_host = urlparse(page.url).hostname or ""
            acct_ctx = (
                f"[NO SAVED ACCOUNT CREDENTIALS FOR {_credential_host}. "
                "If the site requires sign-in or account registration and offers no guest path, "
                "return account_required without submitting a registration form.]"
            )

        # ── Vision-driven action loop ─────────────────────────────────────────
        # Gemini sees a fresh screenshot every step and decides the next action.
        consecutive_failures = 0
        loop_count = 0  # Gemini handles loops 1-3; Discord escalation at 4+
        _diligent_count = 0  # max 4 diligent reviews per application
        max_steps = 60
        action_history: list[tuple] = []  # (action, element, value) — full loop-detection history
        submit_attempts: dict[tuple[str, str], int] = {}
        _validation_ctx = ""   # injected into next Gemini call when form errors are detected
        _step_memory: list[dict] = []  # actions completed on the current page step
        _email_verify_count: int = 0  # consecutive email-verification failures; AFK at 3
        _consecutive_timeouts: int = 0  # if Gemini keeps timing out, give up early

        for step in range(max_steps):
            # ── Smart new-tab handling ────────────────────────────────────────
            context_pages = page.context.pages
            if context_pages and context_pages[-1] is not page:
                newest = context_pages[-1]
                new_url = newest.url
                if new_url not in ("about:blank", ""):
                    await asyncio.sleep(1.5)  # let new tab settle
                    new_url = newest.url       # re-read after load

                    _junk_patterns = [
                        "youtube.com", "youtu.be", "vimeo.com",
                        "facebook.com", "twitter.com", "instagram.com",
                        "linkedin.com/help", "google.com/search", "wikipedia.org",
                        "/privacy", "/terms", "/cookie", "/datenschutz",
                        "/impressum", "/about-us", "/contact", "/news", "/blog",
                        "/video", "/watch",
                    ]
                    url_is_junk = any(p in new_url.lower() for p in _junk_patterns)

                    if url_is_junk:
                        logger.info("Closing junk tab: %s", new_url[:80])
                        try:
                            await newest.close()
                        except Exception:
                            pass
                    else:
                        # Compare form-field counts; follow whichever tab has more
                        try:
                            _form_q = ("() => document.querySelectorAll("
                                       "'input:not([type=hidden]):not([type=submit]),"
                                       "textarea,select,[role=\"textbox\"]').length")
                            orig_fields = await page.evaluate(_form_q)
                            new_fields  = await newest.evaluate(_form_q)
                        except Exception:
                            orig_fields, new_fields = 0, 1  # assume new tab wins

                        if new_fields >= orig_fields:
                            logger.info("Following new tab (%d fields vs %d): %s",
                                        new_fields, orig_fields, new_url[:80])
                            page = newest
                        else:
                            logger.info("Staying on original tab (%d fields > %d new): %s",
                                        orig_fields, new_fields, new_url[:80])
                            try:
                                await newest.close()
                            except Exception:
                                pass

            # Handle any captcha / verification / email-verification challenge
            resolved = await self.handle_obstacle(
                page, notify_fn, ask_user_fn,
                context=f"applying to {listing.title} at {listing.company}",
                api_key=api_key, model=model,
            )
            if not resolved:
                return False

            # Absorb any free-form Discord instruction
            instruction = get_instruction_fn() if get_instruction_fn else None
            if instruction:
                logger.info("Received a live user instruction for the application form")

            current_host = urlparse(page.url).hostname or ""
            if current_host and current_host != _credential_host:
                _credential_host = current_host
                saved = get_account_for_hostname(page.url)
                acct_ctx = _credential_context(_credential_host, saved)

            full_ctx = "\n".join(filter(None, [acct_ctx, instruction or "", _validation_ctx]))
            _validation_ctx = ""  # consumed — reset for next step

            # Dismiss any cookie / consent banner before Gemini takes its screenshot
            await self.dismiss_cookie_banner(page)

            # ── One Gemini call → full batch of actions for this step ─────────
            thought, actions = await gemini_plan(
                page, profile, api_key, model,
                job_title=listing.title,
                company=listing.company,
                extra_context=full_ctx,
                email_reader=self.email_reader,
                notify_fn=notify_fn,
                documents_dir=documents_dir or None,
                step_memory=_step_memory,
            )
            logger.info("external step %d — plan (%d actions)",
                        step + 1, len(actions))

            # Guard: if Gemini is consistently timing out, give up rather than scroll forever
            _is_timeout = (
                len(actions) == 1
                and actions[0].get("action") == "scroll"
                and any(kw in thought.lower() for kw in ("timed out", "timeout", "connection", "read error"))
            )
            if _is_timeout:
                _consecutive_timeouts += 1
                if _consecutive_timeouts >= 3:
                    await notify_fn(
                        f"⚠️ Gemini API timed out {_consecutive_timeouts}× in a row on "
                        f"**{listing.title}** — skipping to avoid infinite scroll."
                    )
                    return False
            else:
                _consecutive_timeouts = 0

            navigated = False
            _url_before_nav = page.url  # updated before each navigating action
            for action in actions:
                act     = action.get("action", "scroll")
                element = action.get("element", "")
                value   = action.get("value", "")
                field_label = element.casefold()
                if act in {"type", "fill", "select"} and any(
                    marker in field_label for marker in ("how did you hear", "where did you find", "wie sind sie auf", "wo haben sie", "aufmerksam geworden")
                ):
                    source = str(profile.get("job_source", "")).strip()
                    if source:
                        value = source
                        action["value"] = source
                if act in {"type", "fill", "select"}:
                    unknown_sensitive = (
                        any(marker in field_label for marker in ("disability", "disabled", "schwerbehinderung", "ethnicity", "ethnic origin"))
                        and not profile.get("disability_status")
                        and not profile.get("ethnicity")
                        and not any(marker in str(value).casefold() for marker in ("prefer not", "keine angabe", "möchte ich nicht", "decline to answer"))
                    ) or (
                        "gender" in field_label and not profile.get("gender")
                    )
                    if unknown_sensitive:
                        reason = f"Required form field asks for unconfirmed personal information: {element}."
                        if on_user_action_required_fn:
                            await on_user_action_required_fn(reason)
                        else:
                            await notify_fn(f"🟠 {reason}\n{listing.url}")
                        return False
                    optional_broader_consent = any(marker in field_label for marker in (
                        "other positions", "other roles", "future opportunities", "other vacancies",
                        "anderen positionen", "weitere stellen", "andere stellen",
                    ))
                    if optional_broader_consent and str(value).casefold() in {"yes", "ja", "i agree", "agree", "ja - ich bin"}:
                        value = "Nein" if any(marker in field_label for marker in ("anderen", "weitere", "stellen")) else "No"
                        action["value"] = value
                sensitive_field = any(term in element.casefold() for term in (
                    "password", "passwort", "verification code", "one-time code", "otp", "passcode", "security code",
                ))
                safe_value = "[REDACTED]" if sensitive_field or value in (
                    "__SAVED_ACCOUNT_EMAIL__", "__SAVED_ACCOUNT_PASSWORD__",
                ) else value
                navigates = action.get("navigates", False)
                logger.info("  [%s] %-40s = %r  navigates=%s", act, element, safe_value, navigates)

                if is_submit_action(action):
                    submit_key = (page.url, element.casefold().strip())
                    submit_attempts[submit_key] = submit_attempts.get(submit_key, 0) + 1
                    if submit_attempts[submit_key] > 2:
                        if await verify_submission(page, api_key, model, listing.title, listing.company):
                            _ss = await self.save_applied_screenshot(page, listing.company, listing.title)
                            await notify_fn(f"🎯 **Application submitted!** {listing.title} @ {listing.company}", _ss)
                            return True
                        await notify_fn(
                            f"⚠️ The application page repeated the same submit step for **{listing.title}**. "
                            "I stopped before clicking again and left the row for manual review."
                        )
                        return False

                if act == "account_required":
                    current_host = urlparse(page.url).hostname or ""
                    saved = get_account_for_hostname(page.url)
                    if saved and current_host != _credential_host:
                        _credential_host = current_host
                        acct_ctx = _credential_context(_credential_host, saved)
                        break
                    if on_account_required_fn:
                        await on_account_required_fn(current_host or "unknown domain", element)
                    else:
                        await notify_fn(f"Account required at {current_host}: {listing.url}")
                    return False

                # ── Loop detection ────────────────────────────────────────────
                action_history.append((act, element.lower(), safe_value.lower()))
                is_loop, loop_desc = _detect_loop(action_history)
                if is_loop:
                    action_history.clear()
                    consecutive_failures = 0
                    loop_count += 1
                    if loop_count < 4:
                        # Ask Gemini to diagnose and suggest a fix before bothering the user
                        logger.info("Form loop (%d) on %s; planner will attempt an automatic repair", loop_count, listing.url)
                        suggestion = await _ask_gemini_loop_break(
                            page, api_key, model, loop_desc, thought,
                            listing.title, listing.company, profile,
                        )
                        instruction = suggestion or "scroll down and look for unfilled required fields"
                    else:
                        await notify_fn(
                            f"⚠️ Repeated application-form loop for **{listing.title}** @ **{listing.company}**. "
                            f"I stopped this attempt for manual review.\n{listing.url}"
                        )
                        return False
                    break

                # ── Terminal states ───────────────────────────────────────────
                if act == "done":
                    if not await verify_submission(page, api_key, model, listing.title, listing.company):
                        await notify_fn(f"⚠️ The site did not confirm receipt for **{listing.title}**. Leaving the application unconfirmed.")
                        return False
                    if tracked_email and tracked_password and not _account_explicitly_saved:
                        log_account(self.config.ACCOUNTS_LOG_FILE, listing.company,
                                    listing.title, listing.url, tracked_email, tracked_password)
                        await notify_fn(f"🔐 Account logged for **{listing.company}** ({tracked_email})")
                    _ss = await self.save_applied_screenshot(page, listing.company, listing.title)
                    await notify_fn(
                        f"🎯 **Application submitted!** {listing.title} @ {listing.company}",
                        _ss,
                    )
                    return True

                if act == "ask_user":
                    if "no application form available" in element.casefold():
                        # A contact email is not consent to send an application
                        # by email. Record the route for the user and keep the
                        # unattended batch moving without waiting for input.
                        await notify_fn(
                            f"🔗 No online application form is available for **{listing.title}** @ **{listing.company}**. "
                            f"The posting lists this contact route: {element[:500]}\n{listing.url}"
                        )
                        return False
                    if "email verification" in element.casefold():
                        reason = f"Email verification is required on {urlparse(page.url).hostname or 'the application site'}."
                        if on_user_action_required_fn:
                            await on_user_action_required_fn(reason)
                        else:
                            await notify_fn(f"🟠 {reason}\n{listing.url}")
                        return False
                    if on_user_action_required_fn:
                        await on_user_action_required_fn(thought or element)
                    else:
                        await notify_fn(
                            f"🟠 User input is required before continuing **{listing.title}** @ **{listing.company}**. "
                            f"The application was paused without submitting.\n{thought or element}\n{listing.url}"
                        )
                    return False

                # ── Execute ───────────────────────────────────────────────────
                if navigates:
                    _url_before_nav = page.url
                # Diligent mode: scroll to top and review all answers before submitting
                if diligent and is_submit_action(action) and _diligent_count < 4:
                    _diligent_count += 1
                    logger.info("Diligent mode review %d/4 for %s", _diligent_count, listing.url)
                    await diligent_review(
                        page, profile, api_key, model,
                        job_title=listing.title, company=listing.company,
                        cv_path=cv_pdf_path, documents_dir=documents_dir,
                        ask_user_fn=ask_user_fn, notify_fn=notify_fn,
                    )
                execution_action = dict(action)
                execution_action["value"], is_secret = _resolve_saved_credential(value, page.url)
                is_sensitive_value = is_secret or sensitive_field
                if is_secret and not execution_action["value"]:
                    await notify_fn(f"Saved credentials for {current_host or 'this site'} are unavailable. Skipping this job.")
                    return False
                ok = await execute_action(
                    page, execution_action, cv_pdf_path,
                    documents_dir=documents_dir,
                    ask_user_fn=ask_user_fn,
                    application_context=f"{listing.title} at {listing.company}",
                    redact_value=is_sensitive_value,
                )

                if ok and act in ("type", "fill") and not is_sensitive_value:
                    el_lower = element.lower()
                    if any(kw in el_lower for kw in ("password", "passwort")):
                        tracked_password = value
                    elif not tracked_email and any(kw in el_lower for kw in ("email", "e-mail", "username")):
                        tracked_email = value

                if ok:
                    consecutive_failures = 0
                    if act not in ("scroll", "done", "ask_user") and element:
                        _step_memory.append({"action": act, "element": element, "value": safe_value})
                else:
                    consecutive_failures += 1
                    logger.warning("  action FAILED element='%s' (consecutive=%d)",
                                   element, consecutive_failures)
                    if consecutive_failures >= 4:
                        await notify_fn(
                            f"⚠️ The form could not handle **{element}** for **{listing.title}**. "
                            f"I stopped this attempt for manual review.\n{listing.url}"
                        )
                        return False

                if navigates:
                    navigated = True
                    break  # re-screenshot before planning next batch

            # Quick confirmation check after each batch — keyword pre-filter then AI verify
            try:
                body = (await page.inner_text("body")).lower()
                if any(w in body for w in [
                    "thank you", "application received", "successfully submitted",
                    "we've received", "application sent", "bewerbung erfolgreich",
                ]):
                    if await verify_submission(page, api_key, model, listing.title, listing.company):
                        if tracked_email and tracked_password and not _account_explicitly_saved:
                            log_account(self.config.ACCOUNTS_LOG_FILE, listing.company,
                                        listing.title, listing.url, tracked_email, tracked_password)
                            await notify_fn(f"🔐 Account logged for **{listing.company}** ({tracked_email})")
                        _ss = await self.save_applied_screenshot(page, listing.company, listing.title)
                        await notify_fn(
                            f"🎯 **Application submitted!** {listing.title} @ {listing.company}",
                            _ss,
                        )
                        return True
                    else:
                        logger.warning("Submission page signal for %s was ambiguous; stopping to avoid a second submit", listing.url)
                        await notify_fn(
                            f"⚠️ The page looks like a submission confirmation for **{listing.title}**, "
                            "but the confirmation could not be verified. The agent stopped without marking success or retrying."
                        )
                        return False
            except Exception:
                pass

            if navigated:
                await asyncio.sleep(2)  # let the page settle after navigation
                _url_changed = page.url != _url_before_nav
                # Validation error check — form may have rejected the submit
                _had_val_errors = False
                try:
                    _val_errors = await page.evaluate("""() => {
                        const errors = new Set();
                        const sels = [
                            '[aria-invalid="true"]',
                            '[class*="field-error"]','[class*="error-message"]',
                            '[class*="validation-error"]','[class*="input-error"]',
                            '[class*="error-text"]','[class*="form-error"]',
                            '.artdeco-inline-feedback--error',
                            '[data-test="inline-error"]','[role="alert"]',
                        ];
                        for (const el of document.querySelectorAll(sels.join(','))) {
                            const t = (el.innerText || '').trim();
                            if (t && t.length > 1 && t.length < 200) errors.add(t);
                        }
                        return [...errors].slice(0, 8);
                    }""")
                    if _val_errors:
                        _had_val_errors = True
                        logger.warning("Validation errors after submit: %s", _val_errors)
                        _validation_ctx = (
                            "[VALIDATION ERRORS — form rejected the submission] "
                            "Scroll to the TOP of the form and fill every field with a red "
                            "error. Fields flagged: "
                            + "; ".join(_val_errors[:5])
                            + ". Do NOT submit again until ALL red errors are resolved."
                        )
                except Exception:
                    pass
                # Same-page detection: submit clicked but form did not advance
                if not _url_changed:
                    _scroll_y = 0
                    try:
                        _scroll_y = await page.evaluate(
                            "() => window.scrollY || document.documentElement.scrollTop || 0"
                        )
                    except Exception:
                        pass
                    _same_page_extra = (
                        "[SAME PAGE AFTER SUBMIT"
                        + (" — page auto-scrolled to top" if _scroll_y < 150 else "")
                        + "] The form did not advance. Before submitting again, "
                        "carefully inspect every visible field:\n"
                        "  • Scan top-to-bottom for empty or incomplete fields\n"
                        "  • Check whether the answer sits BELOW or BESIDE the question "
                        "(radio options, checkboxes, and dropdowns often appear under the label, "
                        "not inline with it)\n"
                        "  • Identify the correct field TYPE before acting: "
                        "text box → type/fill, ▼ arrow or 'Select…' placeholder → select, "
                        "radio group → click the correct option, checkbox → click to tick\n"
                        "  • Fields marked * or showing red borders/text are mandatory — fill these first\n"
                        "  • Only add Next/Submit as the LAST action once every required field is filled"
                    )
                    _validation_ctx = (
                        (_same_page_extra + "\n" + _validation_ctx).strip()
                        if _validation_ctx else _same_page_extra
                    )
                # Dead-end redirect check: if a click sent us to a homepage/social page, go back
                _was_dead_end = _is_dead_end_redirect(_url_before_nav, page.url)
                if _was_dead_end:
                    logger.warning("Dead-end redirect: %s → %s", _url_before_nav[:80], page.url[:80])
                    screenshot = await self.take_screenshot(page, "dead_end")
                    await notify_fn(
                        f"⚠️ Dead-end redirect detected → `{page.url[:80]}`\n"
                        "Going back to resume the application…",
                        screenshot,
                    )
                    try:
                        await page.go_back(wait_until="domcontentloaded", timeout=8000)
                        await asyncio.sleep(2)
                    except Exception:
                        pass
                # Genuine page advance — clear per-page memory only when URL actually changed
                if not _had_val_errors and not _was_dead_end and _url_changed:
                    _step_memory.clear()

        await notify_fn(
            f"⚠️ Reached the {max_steps}-step limit for **{listing.title}** @ **{listing.company}** "
            f"without confirming submission. The attempt is stopped for manual review.\n{listing.url}"
        )
        return False

    async def apply_easy_apply(
        self,
        page: Page,
        listing: JobListing,
        profile: dict,
        cv_pdf_path: str,
        notify_fn,
        ask_user_fn,
        api_key: str,
        model: str,
        get_instruction_fn=None,
        documents_dir: str = "",
        diligent: bool = False,
        set_afk_fn=None,
        on_account_required_fn=None,
    ) -> bool:
        """
        Attempt to complete the Easy Apply flow using a Gemini vision ReAct loop.
        Returns True on successful submission.
        """
        import logging
        from job_applier.form_filler import (
            gemini_plan, execute_action, smart_scroll,
            is_submit_action, verify_submission, diligent_review,
        )
        from integrations.accounts_log import get_account_for_hostname, log_account

        logger = logging.getLogger("linkedin")

        acct_ctx = ""
        _credential_host = ""
        saved = get_account_for_hostname(page.url)
        if saved:
            _credential_host = urlparse(page.url).hostname or ""
            acct_ctx = _credential_context(_credential_host, saved)

        tracked_email: str = ""
        tracked_password: str = ""

        await page.goto(listing.url, wait_until="domcontentloaded")
        await asyncio.sleep(2)

        # Click Easy Apply button — search button AND <a> tags (LinkedIn uses both)
        easy_btn = await page.evaluate_handle(
            """() => {
                for (const el of document.querySelectorAll('button, a[href]')) {
                    if ((el.innerText || '').trim().toLowerCase() === 'easy apply')
                        return el;
                }
                return null;
            }"""
        )
        easy_btn = easy_btn.as_element()
        if not easy_btn:
            return False
        await easy_btn.scroll_into_view_if_needed()
        await asyncio.sleep(0.3)
        try:
            await easy_btn.click(force=True)
        except Exception:
            await page.evaluate("el => el.click()", easy_btn)

        await asyncio.sleep(2)

        consecutive_failures = 0
        loop_count = 0  # Gemini handles loops 1-3; Discord escalation at 4+
        _diligent_count = 0  # max 4 diligent reviews per application
        max_steps = 60
        action_history: list[tuple] = []  # (action, element, value) — full loop-detection history
        _validation_ctx = ""  # injected into next Gemini call when form errors are detected
        _step_memory: list[dict] = []  # actions completed on the current modal page
        _email_verify_count: int = 0  # consecutive email-verification failures; AFK at 3

        for step in range(max_steps):
            # Close any stray tabs opened from the modal (they're always irrelevant)
            for extra in page.context.pages:
                if extra is not page:
                    try:
                        await extra.close()
                        logger.info("EasyApply: closed stray tab %s", extra.url[:60])
                    except Exception:
                        pass

            # Handle any captcha / verification challenge
            resolved = await self.handle_obstacle(
                page, notify_fn, ask_user_fn,
                context=f"applying to {listing.title} at {listing.company}",
                api_key=api_key, model=model,
            )
            if not resolved:
                return False

            # Absorb any free-form Discord instruction
            instruction = get_instruction_fn() if get_instruction_fn else None
            if instruction:
                logger.info("Received a live user instruction for the application form")

            current_host = urlparse(page.url).hostname or ""
            if current_host and current_host != _credential_host:
                _credential_host = current_host
                saved = get_account_for_hostname(page.url)
                acct_ctx = _credential_context(_credential_host, saved)

            full_ctx = "\n".join(filter(None, [acct_ctx, instruction or "", _validation_ctx]))
            _validation_ctx = ""  # consumed — reset for next step

            # ── One Gemini call → full batch of actions for this step ─────────
            thought, actions = await gemini_plan(
                page, profile, api_key, model,
                job_title=listing.title,
                company=listing.company,
                extra_context=full_ctx,
                email_reader=self.email_reader,
                notify_fn=notify_fn,
                documents_dir=documents_dir or None,
                step_memory=_step_memory,
            )
            logger.info("EasyApply step %d — plan (%d actions)",
                        step + 1, len(actions))

            navigated = False
            _url_before_nav = page.url  # updated before each navigating action
            for action in actions:
                act       = action.get("action", "scroll")
                element   = action.get("element", "")
                value     = action.get("value", "")
                sensitive_field = any(term in element.casefold() for term in (
                    "password", "passwort", "verification code", "one-time code", "otp", "passcode", "security code",
                ))
                safe_value = "[REDACTED]" if sensitive_field or value in (
                    "__SAVED_ACCOUNT_EMAIL__", "__SAVED_ACCOUNT_PASSWORD__",
                ) else value
                navigates = action.get("navigates", False)
                logger.info("  [%s] %-40s = %r  navigates=%s", act, element, safe_value, navigates)

                if act == "account_required":
                    current_host = urlparse(page.url).hostname or ""
                    saved = get_account_for_hostname(page.url)
                    if saved and current_host != _credential_host:
                        _credential_host = current_host
                        acct_ctx = _credential_context(_credential_host, saved)
                        break
                    if on_account_required_fn:
                        await on_account_required_fn(current_host or "unknown domain", element)
                    else:
                        await notify_fn(f"Account required at {current_host}: {listing.url}")
                    return False

                # Guard: ignore re-clicks of Easy Apply from within the batch
                if act == "click" and "easy apply" in element.lower():
                    logger.warning("EasyApply: suppressing re-click of Easy Apply button")
                    continue

                # ── Loop detection ────────────────────────────────────────────
                action_history.append((act, element.lower(), safe_value.lower()))
                is_loop, loop_desc = _detect_loop(action_history)
                if is_loop:
                    action_history.clear()
                    consecutive_failures = 0
                    loop_count += 1
                    if loop_count < 4:
                        # Ask Gemini to diagnose and suggest a fix before bothering the user
                        logger.info("Easy Apply loop (%d) on %s; planner will attempt an automatic repair", loop_count, listing.url)
                        suggestion = await _ask_gemini_loop_break(
                            page, api_key, model, loop_desc, thought,
                            listing.title, listing.company, profile,
                        )
                        instruction = suggestion or "scroll down and look for unfilled required fields"
                    else:
                        # 4th+ loop — escalate to Discord
                        screenshot = await self.take_screenshot(page, "easy_apply_loop")
                        answer = await ask_user_fn(
                            f"⚠️ Loop detected (×{loop_count}) on **{listing.title}** @ **{listing.company}**:\n"
                            f"{loop_desc}\n_{thought}_\n\n"
                            "Type an instruction, `continue` if submitted, or `skip`.",
                            screenshot,
                        )
                        loop_count = 0
                        if "skip" in answer.lower():
                            return False
                        if "continue" in answer.lower():
                            return await verify_submission(page, api_key, model, listing.title, listing.company)
                        instruction = answer
                    break

                # ── Terminal states ───────────────────────────────────────────
                if act == "done":
                    if not await verify_submission(page, api_key, model, listing.title, listing.company):
                        await notify_fn(f"⚠️ The site did not confirm receipt for **{listing.title}**. Leaving the application unconfirmed.")
                        return False
                    if tracked_email and tracked_password:
                        log_account(self.config.ACCOUNTS_LOG_FILE, listing.company,
                                    listing.title, listing.url, tracked_email, tracked_password)
                        await notify_fn(f"🔐 Account logged for **{listing.company}** ({tracked_email})")
                    _ss = await self.save_applied_screenshot(page, listing.company, listing.title)
                    await notify_fn(
                        f"🎯 **Application submitted!** {listing.title} @ {listing.company}",
                        _ss,
                    )
                    return True

                if act == "ask_user":
                    if "email verification" in element.lower():
                        _email_verify_count += 1
                        if _email_verify_count >= 3:
                            await notify_fn(
                                f"⏱️ Email verification unresolved after {_email_verify_count} attempts — "
                                "switching to **AFK mode** 🌙. Type `!back` once you've "
                                "verified the account manually."
                            )
                            if set_afk_fn:
                                set_afk_fn()
                        else:
                            await notify_fn(
                                f"📧 Email verification not found (attempt {_email_verify_count}/3) — "
                                "skipping this application."
                            )
                        return False
                    screenshot = await self.take_screenshot(page, "easy_apply_stuck")
                    answer = await ask_user_fn(
                        f"🤔 Agent needs help on **{listing.title}** @ **{listing.company}**:\n"
                        f"_{thought}_\n\n"
                        "Type an instruction, reply `continue` if already submitted, or `skip`.",
                        screenshot,
                    )
                    if "skip" in answer.lower():
                        return False
                    if "continue" in answer.lower():
                        if not await verify_submission(page, api_key, model, listing.title, listing.company):
                            await notify_fn(f"⚠️ Could not verify application receipt for **{listing.title}**. It will not be marked successful.")
                            return False
                        _ss = await self.save_applied_screenshot(page, listing.company, listing.title)
                        await notify_fn(
                            f"🎯 **Application submitted!** {listing.title} @ {listing.company}",
                            _ss,
                        )
                        return True
                    instruction = answer
                    break

                # ── Execute ───────────────────────────────────────────────────
                if navigates:
                    _url_before_nav = page.url
                # Diligent mode: scroll to top and review all answers before submitting
                if diligent and is_submit_action(action) and _diligent_count < 4:
                    _diligent_count += 1
                    logger.info("Diligent mode review %d/4 for %s", _diligent_count, listing.url)
                    await diligent_review(
                        page, profile, api_key, model,
                        job_title=listing.title, company=listing.company,
                        cv_path=cv_pdf_path, documents_dir=documents_dir,
                        ask_user_fn=ask_user_fn, notify_fn=notify_fn,
                    )
                execution_action = dict(action)
                execution_action["value"], is_secret = _resolve_saved_credential(value, page.url)
                is_sensitive_value = is_secret or sensitive_field
                if is_secret and not execution_action["value"]:
                    await notify_fn(f"Saved credentials for {current_host or 'this site'} are unavailable. Skipping this job.")
                    return False
                ok = await execute_action(
                    page, execution_action, cv_pdf_path,
                    documents_dir=documents_dir,
                    ask_user_fn=ask_user_fn,
                    application_context=f"{listing.title} at {listing.company}",
                    redact_value=is_sensitive_value,
                )

                if ok and act in ("type", "fill") and not is_sensitive_value:
                    el_lower = element.lower()
                    if any(kw in el_lower for kw in ("password", "passwort")):
                        tracked_password = value
                    elif not tracked_email and any(kw in el_lower for kw in ("email", "e-mail", "username")):
                        tracked_email = value

                if ok:
                    consecutive_failures = 0
                    if act not in ("scroll", "done", "ask_user") and element:
                        _step_memory.append({"action": act, "element": element, "value": safe_value})
                else:
                    consecutive_failures += 1
                    logger.warning("  action FAILED element='%s' (consecutive=%d)",
                                   element, consecutive_failures)
                    if consecutive_failures >= 4:
                        screenshot = await self.take_screenshot(page, "easy_apply_stuck")
                        answer = await ask_user_fn(
                            f"🤔 Stuck on **{listing.title}**: can't interact with "
                            f"**{element}**.\n_{thought}_\n\n"
                            "Type an instruction, `continue` if submitted, or `skip`.",
                            screenshot,
                        )
                        if "skip" in answer.lower():
                            return False
                        if "continue" in answer.lower():
                            if not await verify_submission(page, api_key, model, listing.title, listing.company):
                                await notify_fn(f"⚠️ Could not verify application receipt for **{listing.title}**. It will not be marked successful.")
                                return False
                            _ss = await self.save_applied_screenshot(page, listing.company, listing.title)
                            await notify_fn(
                                f"🎯 **Application submitted!** {listing.title} @ {listing.company}",
                                _ss,
                            )
                            return True
                        instruction = answer
                        consecutive_failures = 0
                        break

                if navigates:
                    navigated = True
                    break  # re-screenshot before planning next batch

            # Check if Easy Apply modal closed after this batch — keyword pre-filter then AI verify
            modal = await page.query_selector(".jobs-easy-apply-modal")
            if not modal:
                try:
                    body = (await page.inner_text("body")).lower()
                    if any(w in body for w in [
                        "application was sent", "you applied", "application sent",
                        "bewerbung gesendet", "applied on", "your application",
                    ]):
                        if await verify_submission(page, api_key, model, listing.title, listing.company):
                            if tracked_email and tracked_password:
                                log_account(self.config.ACCOUNTS_LOG_FILE, listing.company,
                                            listing.title, listing.url, tracked_email, tracked_password)
                                await notify_fn(f"🔐 Account logged for **{listing.company}** ({tracked_email})")
                            _ss = await self.save_applied_screenshot(page, listing.company, listing.title)
                            await notify_fn(
                                f"🎯 **Application submitted!** {listing.title} @ {listing.company}",
                                _ss,
                            )
                            return True
                        else:
                            logger.info("Modal closed but AI says INCOMPLETE — continuing")
                    return False
                except Exception:
                    return False

            if navigated:
                await asyncio.sleep(2)  # let modal transition settle
                _url_changed = page.url != _url_before_nav
                # Validation error check — modal may have rejected the submit
                _had_val_errors = False
                try:
                    _val_errors = await page.evaluate("""() => {
                        const errors = new Set();
                        const sels = [
                            '[aria-invalid="true"]',
                            '[class*="field-error"]','[class*="error-message"]',
                            '[class*="validation-error"]','[class*="input-error"]',
                            '[class*="error-text"]','[class*="form-error"]',
                            '.artdeco-inline-feedback--error',
                            '[data-test="inline-error"]','[role="alert"]',
                        ];
                        for (const el of document.querySelectorAll(sels.join(','))) {
                            const t = (el.innerText || '').trim();
                            if (t && t.length > 1 && t.length < 200) errors.add(t);
                        }
                        return [...errors].slice(0, 8);
                    }""")
                    if _val_errors:
                        _had_val_errors = True
                        logger.warning("Validation errors after submit: %s", _val_errors)
                        _validation_ctx = (
                            "[VALIDATION ERRORS — form rejected the submission] "
                            "Scroll to the TOP of the form and fill every field with a red "
                            "error. Fields flagged: "
                            + "; ".join(_val_errors[:5])
                            + ". Do NOT submit again until ALL red errors are resolved."
                        )
                except Exception:
                    pass
                # Same-page detection: submit clicked but modal did not advance
                if not _url_changed:
                    _scroll_y = 0
                    try:
                        _scroll_y = await page.evaluate(
                            "() => window.scrollY || document.documentElement.scrollTop || 0"
                        )
                    except Exception:
                        pass
                    _same_page_extra = (
                        "[SAME PAGE AFTER SUBMIT"
                        + (" — page auto-scrolled to top" if _scroll_y < 150 else "")
                        + "] The form did not advance. Before submitting again, "
                        "carefully inspect every visible field:\n"
                        "  • Scan top-to-bottom for empty or incomplete fields\n"
                        "  • Check whether the answer sits BELOW or BESIDE the question "
                        "(radio options, checkboxes, and dropdowns often appear under the label, "
                        "not inline with it)\n"
                        "  • Identify the correct field TYPE before acting: "
                        "text box → type/fill, ▼ arrow or 'Select…' placeholder → select, "
                        "radio group → click the correct option, checkbox → click to tick\n"
                        "  • Fields marked * or showing red borders/text are mandatory — fill these first\n"
                        "  • Only add Next/Submit as the LAST action once every required field is filled"
                    )
                    _validation_ctx = (
                        (_same_page_extra + "\n" + _validation_ctx).strip()
                        if _validation_ctx else _same_page_extra
                    )
                # Dead-end redirect check (e.g., Gemini clicked a LinkedIn/company logo)
                _was_dead_end = _is_dead_end_redirect(_url_before_nav, page.url)
                if _was_dead_end:
                    logger.warning("EasyApply dead-end: %s → %s", _url_before_nav[:80], page.url[:80])
                    screenshot = await self.take_screenshot(page, "dead_end")
                    await notify_fn(
                        f"⚠️ Dead-end redirect detected → `{page.url[:80]}`\n"
                        "Going back to resume the application…",
                        screenshot,
                    )
                    try:
                        await page.go_back(wait_until="domcontentloaded", timeout=8000)
                        await asyncio.sleep(2)
                    except Exception:
                        pass
                # Genuine modal page advance — clear per-page memory only when URL actually changed
                if not _had_val_errors and not _was_dead_end and _url_changed:
                    _step_memory.clear()

        # Step limit reached — ask user rather than silently giving up
        screenshot = await self.take_screenshot(page, "easy_apply_step_limit")
        answer = await ask_user_fn(
            f"⏱️ Reached {max_steps}-step limit on Easy Apply for **{listing.title}** "
            f"@ **{listing.company}** without detecting a submission.\n"
            "Reply `continue` if the application was submitted, or `skip` to move on.",
            screenshot,
        )
        if "continue" in answer.lower():
            if not await verify_submission(page, api_key, model, listing.title, listing.company):
                await notify_fn(f"⚠️ Could not verify application receipt for **{listing.title}**. It will not be marked successful.")
                return False
            _ss = await self.save_applied_screenshot(page, listing.company, listing.title)
            await notify_fn(
                f"🎯 **Application submitted!** {listing.title} @ {listing.company}",
                _ss,
            )
            return True
        return False
