"""
Base scraper: shared Playwright browser + human-pacing utilities.
"""
import asyncio
import logging
import random
from datetime import datetime
from pathlib import Path

from playwright.async_api import Browser, BrowserContext, Page, async_playwright

logger = logging.getLogger("base_scraper")

# Absolute path to the project .env so set_key() can find it from any cwd.
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

# Phrases that reliably indicate a blocking challenge (kept specific to avoid
# false positives on robotics job descriptions or normal ATS form copy).
_OBSTACLE_SIGNALS = [
    "captcha",
    "verify you're human",
    "verification code",
    "security check",
    "confirm your identity",
    "enter the code",
    "we sent a code",
    "check your email for a code",
    "unusual sign-in activity",
    "i'm not a robot",
    "i am not a robot",
    "two-step verification",
    "2-step verification",
    "confirm it's you",
    "we need to verify your identity",
    "one-time code",
    "one-time pin",
    "one-time password",
    "sms verification",
]

# Phrases that indicate an email-verification gate (checked separately so they
# are caught even when no captcha-style obstacle is present on the page).
_EMAIL_VERIFY_SIGNALS = [
    "verify your email address",
    "verify your email",
    "please verify your email",
    "check your email",
    "verification link",
    "we sent you an email",
    "we've sent a one-time",
    "we sent a one-time",
    "one-time password",
    "passcode",
    "click the link in your email",
    "please check your inbox",
    "email verification",
    "verification email",
    "resend verification",
    "bestätigungs-e-mail",
    "bestätigungslink",
]


class BaseScraper:
    def __init__(self, config):
        self.config = config
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self.email_reader = None  # assigned externally when email is configured

    # Override in subclasses to give each scraper its own Chrome profile dir,
    # which is required when multiple scrapers run in parallel.
    profile_name: str = "chrome_profile"

    async def start(self, profile_name: str | None = None) -> None:
        self._playwright = await async_playwright().start()

        # Use a persistent Chrome profile so Google (and other services) treat
        # this as a real signed-in browser, not an automated session.
        _name = profile_name or self.profile_name
        profile_dir = self.config.SESSIONS_DIR / _name
        profile_dir.mkdir(parents=True, exist_ok=True)

        browser_path = getattr(self.config, "BROWSER_EXECUTABLE_PATH", "")
        launch_options = {"user_data_dir": str(profile_dir)}
        if browser_path and Path(browser_path).is_file():
            launch_options["executable_path"] = browser_path
        self._context = await self._playwright.chromium.launch_persistent_context(
            **launch_options,
            headless=self.config.HEADLESS,
            args=[
                "--start-maximized",
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-gpu-compositing",
            ],
            viewport={"width": 1440, "height": 900},
        )
        # Hide the navigator.webdriver flag that Google checks
        await self._context.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
        )
        self._browser = None  # not used with persistent context

    async def save_session(self) -> None:
        pass  # persistent profile saves to disk automatically

    async def stop(self) -> None:
        if self._context:
            await self._context.close()
        if self._playwright:
            await self._playwright.stop()

    async def new_page(self) -> Page:
        return await self._context.new_page()

    async def human_delay(self) -> None:
        delay = random.uniform(
            self.config.ACTION_DELAY_MIN, self.config.ACTION_DELAY_MAX
        )
        await asyncio.sleep(delay)

    async def save_applied_screenshot(self, page: Page, company: str, title: str) -> Path:
        """Save a screenshot to the applied/ folder and return its path."""
        import re as _re
        applied_dir = self.config.APPLIED_DIR
        applied_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe = _re.sub(r"[^\w\-]", "_", f"{company}_{title}")[:60]
        path = applied_dir / f"{ts}_{safe}.png"
        try:
            await page.screenshot(path=str(path), full_page=False)
        except Exception:
            pass
        return path

    async def take_screenshot(self, page: Page, label: str = "") -> Path:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"{ts}_{label}.png" if label else f"{ts}.png"
        path = self.config.SCREENSHOTS_DIR / name
        await page.screenshot(path=str(path), full_page=False)
        return path

    async def dismiss_cookie_banner(self, page: Page) -> bool:
        """
        Click the most prominent cookie-consent button if a banner is visible.
        Prefers Reject-All for privacy; falls back to Accept variants.
        Returns True if a button was clicked.
        """
        candidates = [
            # Reject-first
            'button:has-text("Reject All")', 'button:has-text("Reject all")',
            'button:has-text("Decline All")', 'button:has-text("Decline all")',
            'button:has-text("Refuse all")', 'button:has-text("Refuse All")',
            'button:has-text("Alle Cookies ablehnen")',
            'button:has-text("Alle ablehnen")',
            # Accept variants
            'button:has-text("Accept All Cookies")', 'button:has-text("Accept all cookies")',
            'button:has-text("Accept All")', 'button:has-text("Accept all")',
            'button:has-text("Allow All")', 'button:has-text("Allow all")',
            'button:has-text("Accept Cookies")', 'button:has-text("Accept cookies")',
            'button:has-text("Alle akzeptieren")', 'button:has-text("Zustimmen")',
            # Generic close / accept
            '[aria-label="Accept cookies"]', '[aria-label="Close cookie banner"]',
            '#onetrust-accept-btn-handler', '.js-accept-cookies',
        ]
        for sel in candidates:
            try:
                btn = await page.query_selector(sel)
                if btn and await btn.is_visible():
                    await btn.click()
                    await asyncio.sleep(1)
                    logger.debug("dismiss_cookie_banner: clicked '%s'", sel)
                    return True
            except Exception:
                pass
        return False

    async def safe_click(self, page: Page, selector: str, timeout: int = 5000) -> bool:
        try:
            el = await page.wait_for_selector(selector, timeout=timeout, state="visible")
            if not el:
                return False
            await el.scroll_into_view_if_needed()
            await asyncio.sleep(0.3)
            try:
                await el.click()
            except Exception:
                await page.evaluate("el => el.click()", el)
            return True
        except Exception:
            return False

    async def safe_fill(self, page: Page, selector: str, value: str) -> bool:
        try:
            await page.wait_for_selector(selector, timeout=5000)
            await page.fill(selector, "")
            await page.type(selector, value, delay=60)
            return True
        except Exception:
            return False

    def _page_has_obstacle(self, page_text: str) -> bool:
        t = page_text if page_text == page_text.lower() else page_text.lower()
        # Brand-name CAPTCHA widgets that appear as footer/legal text or passive
        # "I am human" widgets — NOT active blocking challenges.  Neutralise them
        # so the "captcha" substring no longer fires a false positive.
        for brand in ("recaptcha", "friendlycaptcha", "hcaptcha", "turnstile"):
            t = t.replace(brand, brand[:3] + "cptch")
        return any(signal in t for signal in _OBSTACLE_SIGNALS)

    async def _gemini_confirm_obstacle(self, page: Page, api_key: str, model: str) -> bool:
        """
        Ask Gemini whether the current page has an ACTIVE blocking challenge.
        Returns True  → real obstacle, should interrupt the user.
        Returns False → false positive (passive widget, sign-in form, normal page).
        """
        try:
            from io import BytesIO
            import PIL.Image
            from agent import llm

            screenshot_bytes = await page.screenshot(type="png")
            img = PIL.Image.open(BytesIO(screenshot_bytes))
            img.thumbnail((1280, 800))
            buf = BytesIO()
            img.save(buf, format="PNG")

            prompt = (
                "You are checking whether a web page is ACTIVELY blocking an automated agent.\n\n"
                "Look at the screenshot. Reply with exactly one word:\n"
                "  BLOCKED  — if there is an active security challenge that MUST be solved before\n"
                "             the page content is usable, such as:\n"
                "             • A CAPTCHA puzzle to solve (image selection, slider, etc.)\n"
                "             • An OTP / verification-code input field waiting for a code\n"
                "             • A two-step / multi-factor authentication form\n"
                "             • A 'prove you are human' interactive challenge\n"
                "  PROCEED  — if the page is accessible and the agent can continue, such as:\n"
                "             • A passive 'I am human' widget that is ALREADY checked/verified\n"
                "             • A normal application form, login form, or any other page\n"
                "               where form fields and/or submit buttons are reachable\n"
                "             • A sign-in form that is OPTIONAL or sits alongside a usable form\n"
                "             • A page that only shows a 'FriendlyCaptcha', 'hCaptcha', or\n"
                "               similar widget that has ALREADY passed verification\n\n"
                "Reply with ONLY the single word BLOCKED or PROCEED — nothing else."
            )
            loop = asyncio.get_running_loop()
            verdict = await loop.run_in_executor(
                None, lambda: llm.call_vision(prompt, buf.getvalue(), api_key, model)
            )
            verdict = verdict.strip().upper()
            logger.info("_gemini_confirm_obstacle verdict: %r", verdict)
            return verdict.startswith("BLOCKED")
        except Exception as exc:
            logger.warning("_gemini_confirm_obstacle failed: %s — defaulting to BLOCKED", exc)
            return True

    async def handle_obstacle(
        self,
        page: Page,
        notify_fn,
        ask_user_fn,
        context: str = "",
        api_key: str = "",
        model: str = "",
    ) -> bool:
        """
        Detect any captcha / verification challenge on the current page,
        screenshot it, send it to Discord, and handle the user's reply.

        The user can either:
          - Type a numeric/alphanumeric code → agent types it into the first
            visible text input and submits.
          - Type 'continue' → agent assumes the user solved it manually in
            the browser and proceeds.
          - Type 'skip' → agent abandons the current task.

        Returns True if the obstacle was resolved (or the user said continue),
        False if the user said skip or timed out.
        """
        page_text = await page.inner_text("body")
        page_lower = page_text.lower()
        for _brand in ("recaptcha", "friendlycaptcha", "hcaptcha", "turnstile"):
            page_lower = page_lower.replace(_brand, _brand[:3] + "cptch")

        # ── Email-verification gate (checked independently — fires even when no
        #    captcha-style obstacle is present, e.g. "Verify your email address") ──
        auto_verify_on = getattr(self.config, "EMAIL_AUTO_VERIFY", False)
        is_email_gate = any(sig in page_lower for sig in _EMAIL_VERIFY_SIGNALS)

        # Guard: only treat as a real email gate if there's a visible code input or
        # "Resend" button. This prevents false positives where a job description or
        # confirmation page merely mentions email verification in passing.
        if is_email_gate:
            try:
                _has_verify_ui = await page.evaluate("""() => {
                    for (const inp of document.querySelectorAll(
                        'input[autocomplete="one-time-code"],' +
                        'input[type="number"][maxlength],' +
                        'input[name*="code"],input[name*="pin"],input[name*="otp"],' +
                        'input[id*="code"],input[id*="pin"],input[id*="otp"],' +
                        'input[id*="verif"],input[name*="verif"]'
                    )) {
                        const r = inp.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) return true;
                    }
                    for (const el of document.querySelectorAll('button,a,[role="button"]')) {
                        const t = (el.innerText || '').toLowerCase().trim();
                        if (t === 'resend' || t.includes('resend code') ||
                            t.includes('send again') || t.includes('send new code')) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0) return true;
                        }
                    }
                    return false;
                }""")
                if not _has_verify_ui:
                    logger.info(
                        "Email-verify signal matched but no code input or resend button "
                        "visible — treating as false positive, skipping auto-verify."
                    )
                    is_email_gate = False
            except Exception:
                pass  # evaluation failed; keep is_email_gate as-is

        if auto_verify_on and self.email_reader and is_email_gate:
            screenshot = await self.take_screenshot(page, "email_verify")
            await notify_fn("📧 Email verification detected — checking inbox (up to 90 s)…", screenshot)
            loop = asyncio.get_event_loop()
            code, link = await loop.run_in_executor(
                None, lambda: self.email_reader.poll_for_code_or_link(90)
            )

            if link:
                await notify_fn("✉️ Verification link found — navigating to it…")
                await page.goto(link, wait_until="domcontentloaded")
                await asyncio.sleep(3)
                await notify_fn("✅ Email verification complete.")
                return True

            if code:
                await notify_fn(f"✉️ Verification code `{code}` found — typing it in…")
                filled = False
                for selector in [
                    'input[autocomplete="one-time-code"]',
                    'input[name*="passcode"]', 'input[id*="passcode"]',
                    'input[name*="pin"]', 'input[id*="pin"]',
                    'input[id*="verification"]', 'input[id*="code"]',
                    'input[type="number"]', 'input[type="password"]',
                    'input[type="text"]',
                ]:
                    if await self.safe_fill(page, selector, code):
                        filled = True
                        break
                if filled:
                    await self.human_delay()
                    for submit_sel in [
                        'button[type="submit"]', 'button:has-text("Verify")',
                        'button:has-text("Submit")', 'button:has-text("Continue")',
                        'button:has-text("Confirm")',
                    ]:
                        if await self.safe_click(page, submit_sel, timeout=3000):
                            break
                    await asyncio.sleep(3)
                    await notify_fn("✅ Verification code entered successfully.")
                    return True

            # Reader found nothing — fall through to ask user
            await notify_fn(
                "⚠️ Auto-verify: inbox checked but no code or link arrived within 90 s.\n"
                "Falling back to manual verification."
            )

        # ── Normal obstacle gate — return early if page looks clean ──────────
        if not self._page_has_obstacle(page_lower):
            return True

        # ── Gemini sanity-check: confirm the page is actually blocked ────────
        # Keyword matching fires on incidental text (brand names, descriptions).
        # Ask Gemini to look at the screenshot before interrupting the user.
        if api_key and model:
            _confirmed_blocked = await self._gemini_confirm_obstacle(page, api_key, model)
            if not _confirmed_blocked:
                logger.info(
                    "handle_obstacle: keyword signal fired but Gemini says page is "
                    "not blocked — skipping user prompt."
                )
                return True

        screenshot = await self.take_screenshot(page, "obstacle")
        await notify_fn(
            f"🚧 **Obstacle detected**{' — ' + context if context else ''}.\n"
            "Reply with:\n"
            "• The **verification code** from your email/SMS to have me type it in\n"
            "• `continue` if you solved it manually in the browser\n"
            "• `skip` to abandon this page",
            screenshot,
        )

        reply = (await ask_user_fn("Your response: ")).strip()

        if reply.lower() == "skip":
            return False

        if reply.lower() == "continue":
            return True

        # Treat reply as a code — find a visible text/number input and type it
        code = reply
        filled = False
        for selector in [
            'input[autocomplete="one-time-code"]',
            'input[name*="passcode"]', 'input[id*="passcode"]',
            'input[name="pin"]',
            'input[id*="pin"]',
            'input[id*="verification"]',
            'input[id*="code"]',
            'input[type="number"]',
            'input[type="password"]',
            'input[type="text"]:visible',
        ]:
            if await self.safe_fill(page, selector, code):
                filled = True
                break

        if filled:
            await self.human_delay()
            for submit_selector in [
                'button[type="submit"]',
                'button:has-text("Verify")',
                'button:has-text("Submit")',
                'button:has-text("Continue")',
                'button:has-text("Confirm")',
            ]:
                if await self.safe_click(page, submit_selector, timeout=3000):
                    break
            await asyncio.sleep(3)
            await notify_fn("✅ Code entered. Continuing…")
        else:
            await notify_fn(
                "⚠️ Couldn't find an input field to type the code into. "
                "Please solve it manually in the browser and type `continue`."
            )
            reply2 = (await ask_user_fn("Type `continue` when done: ")).strip()
            if reply2.lower() != "continue":
                return False

        return True


class LightBrowserScraper(BaseScraper):
    """
    Lighter base for search-only scrapers that don't need persistent login state.

    Uses the configured browser executable when available, otherwise Playwright's bundled Chromium, with a fresh ephemeral
    context per run — no profile directory, no lock files, safe to run many in
    parallel.  Inherits all helpers (cookie banner, safe_click, etc.) from
    BaseScraper.
    """

    async def start(self, profile_name: str | None = None) -> None:
        self._playwright = await async_playwright().start()
        browser_path = getattr(self.config, "BROWSER_EXECUTABLE_PATH", "")
        launch_options = {"headless": self.config.HEADLESS}
        if browser_path and Path(browser_path).is_file():
            launch_options["executable_path"] = browser_path
        self._browser = await self._playwright.chromium.launch(
            **launch_options,
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._context = await self._browser.new_context(
            viewport={"width": 1440, "height": 900},
        )
        await self._context.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
        )

    async def stop(self) -> None:
        if self._context:
            try:
                await self._context.close()
            except Exception:
                pass
        if self._browser:
            try:
                await self._browser.close()
            except Exception:
                pass
        if self._playwright:
            try:
                await self._playwright.stop()
            except Exception:
                pass
