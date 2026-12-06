"""Generic application flow used for greenhouse/lever/ashby (rendered-DOM driven)."""
import asyncio
import html
import logging
import re
import secrets
import string
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from job_agent_vendor.forms import common
from job_agent_vendor import llm

logger = logging.getLogger("job_applier.form_engine")

INVISIBLE_CAPTCHA_ATS = {"ashby"}


def _step_screenshot_path(screenshot_path: str, step: int, phase: str) -> str:
    path = Path(screenshot_path)
    return str(path.with_name(f"{path.stem}_step_{step + 1:02d}_{phase}{path.suffix or '.png'}"))
SUBMIT_RX = re.compile(
    r"submit application|submit|apply now|send application|bewerbung\s+(?:absenden|abschicken|senden)|jetzt bewerben|^apply$",
    re.I,
)
CONTINUE_RX = re.compile(
    r"^(?:continue|next(?: step)?|weiter|fortfahren|nächster schritt|naechster schritt|"
    r"review your application|bewerbung (?:überprüfen|pruefen|prüfen|kontrollieren))$",
    re.I,
)
XING_PROFILE_CREATION_RX = re.compile(
    r"(?:xing\s+)?profile.{0,80}(?:being\s+created|created|creation).{0,100}(?:cv|resume|résumé)|"
    r"(?:consent|agree).{0,120}(?:xing\s+)?profile.{0,80}(?:being\s+created|created)",
    re.I | re.S,
)


def _xing_profile_creation_required(url: str, page_text: str) -> bool:
    hostname = (urlsplit(url or "").hostname or "").casefold()
    return bool(
        (hostname == "xing.com" or hostname.endswith(".xing.com"))
        and XING_PROFILE_CREATION_RX.search(page_text or "")
    )
CONFIRM_RX = re.compile(
    r"thank you|application (was )?(submitted|received)|we('| ha)ve received|"
    r"bewerbung.{0,40}(?:erfolgreich|eingegangen|abgeschickt|gesendet)|"
    r"vielen dank.{0,40}bewerbung",
    re.I,
)
CAPTCHA_FAILURE_RX = re.compile(
    r"(?:captcha|anti[- ]robot|anti-roboter)[^\n]{0,120}(?:error|failed|fehler|nicht bestanden)|"
    r"(?:error|failed|fehler)[^\n]{0,120}(?:captcha|anti[- ]robot|anti-roboter)",
    re.I,
)
VALIDATION_ERROR_RX = re.compile(
    r"this field is required|dieses feld ist erforderlich|pflichtfeld|"
    r"please (?:select|choose|complete|enter)|bitte (?:wählen|waehlen|auswählen|auswaehlen|ausfüllen|ausfuellen)|"
    r"is required|field is invalid|ungültig|ungueltig",
    re.I,
)
INLINE_REQUIRED_RX = re.compile(
    r"dieses feld ist erforderlich|dieses feld ist ein pflichtfeld|"
    r"this field is required|field is required|pflichtfeld",
    re.I,
)


async def _mark_inline_required_fields(fields):
    """Promote controls to required when submission reveals inline errors.

    Some German ATS forms omit native `required` attributes and asterisks,
    then mark the consent control as required only after a submit attempt.
    Match the error to the same local field container before enabling any
    consent mapping, so optional privacy/profile choices remain unchecked.
    """
    script = r"""(el, label) => {
      const norm = value => String(value || '').replace(/\s+/g, ' ').trim().toLocaleLowerCase();
      const wanted = norm(label).replace(/\s*\*\s*$/, '');
      const errorRx = /dieses feld ist erforderlich|dieses feld ist ein pflichtfeld|this field is required|field is required|pflichtfeld/i;
      if (el.getAttribute('aria-invalid') === 'true') return true;
      let node = el;
      for (let depth = 0; node && depth < 6; depth++, node = node.parentElement) {
        const text = norm(node.innerText || node.textContent);
        const fieldLabel = wanted.length > 80 ? wanted.slice(0, 80) : wanted;
        if (fieldLabel && text.includes(fieldLabel) && errorRx.test(text)) return true;
        if (depth > 1 && node.matches('form, [role="form"]')) break;
      }
      return false;
    }"""
    for field in fields:
        if getattr(field, "required", False) or getattr(field, "kind", "") != "checkbox":
            continue
        label = str(getattr(field, "label", "") or "")
        if not common.CONSENT_RX.search(label):
            continue
        try:
            if await field.handle.evaluate(script, label):
                field.required = True
        except Exception:
            continue


async def _required_field_gaps(fields):
    """Return required/starred controls that are still empty after a fill pass."""
    missing = []
    for field in fields:
        if not getattr(field, "required", False):
            continue
        try:
            if field.kind == "radio-group":
                selected = False
                for _label, option in field.options:
                    if await option.is_checked():
                        selected = True
                        break
                if not selected:
                    missing.append(field.label or "required choice")
                continue
            if field.kind == "checkbox":
                if not await field.handle.is_checked():
                    missing.append(field.label or "required checkbox")
                continue
            state = await field.handle.evaluate("""el => {
              if (!el.isConnected) return {empty: true};
              if (el.type === 'file') return {empty: !el.files || el.files.length === 0};
              if (el.tagName === 'SELECT') {
                const option = el.options[el.selectedIndex];
                const value = (el.value || '').trim();
                const label = (option && option.textContent || '').trim();
                return {empty: !value || /^(select|choose|please select|--)/i.test(label)};
              }
              const value = (el.value || el.innerText || el.getAttribute('aria-valuetext') || '').trim();
              return {empty: !value};
            }""")
            if state and state.get("empty"):
                missing.append(field.label or "required field")
        except Exception:
            # An inaccessible required control is not evidence of completeness.
            missing.append(field.label or "required field (could not verify)")
    return list(dict.fromkeys(missing))


ANNUAL_SALARY_FIELD_RX = re.compile(
    r"(?=.*(?:annual|yearly|per year|per annum|p\.?\s*a\.?|jahresgehalt|bruttojahresgehalt|"
    r"jährlich|jaehrlich|im jahr))(?=.*(?:salary|compensation|gehalt))",
    re.I,
)


async def _semantic_field_gaps(fields, profile):
    """Catch high-impact value mixups even when the browser prefilled a field.

    Native HTML `required` checks only test whether a field is nonempty. An
    autofilled phone number in a salary field therefore passes the ordinary
    required-field audit. For annual salary fields, derive the value from the
    confirmed monthly salary, restore it if needed, and block advancement if
    the numeric value still differs.
    """
    gaps = []
    for field in fields:
        label = re.sub(r"\s+", " ", str(getattr(field, "label", "") or "")).strip()
        if not ANNUAL_SALARY_FIELD_RX.search(label):
            continue
        logger.info("Annual salary semantic audit found field %r", label[:120])
        expected, source = common.map_field(field, profile)
        if source != "profile" or expected in (None, ""):
            gaps.append(f"{label or 'annual gross salary'} (confirmed salary unavailable)")
            continue
        expected_number = re.sub(r"\D", "", str(expected))
        try:
            actual = await field.handle.input_value(timeout=1200)
        except Exception:
            actual = ""
        actual_number = re.sub(r"\D", "", str(actual or ""))
        if actual_number != expected_number:
            logger.warning("Annual salary field contained a non-profile value; replacing it with the confirmed annual amount")
            try:
                await common.fill_field(field, expected)
                await field.page.wait_for_timeout(250)
                actual = await field.handle.input_value(timeout=1200)
            except Exception:
                actual = ""
            actual_number = re.sub(r"\D", "", str(actual or ""))
        if actual_number != expected_number:
            logger.error("Annual salary field failed the confirmed-profile check; blocking the form")
            gaps.append(f"{label or 'annual gross salary'} (value failed confirmed-profile check)")
    return gaps


def _profile_for_form_page(profile: dict, url: str, page_text: str) -> dict:
    """Adapt a confirmed German phone to XING's separate +49 country picker."""
    parsed = urlsplit(url or "")
    host = (parsed.hostname or "").casefold()
    if (host != "xing.com" and not host.endswith(".xing.com")) or not re.search(
        r"(?:Germany|Deutschland)\s*\(\+49\)", page_text or "", re.I,
    ):
        return profile
    candidate = profile.get("candidate") or {}
    phone = str(candidate.get("phone") or "").strip()
    if not re.match(r"^\+49(?:\s|[-(])", phone):
        return profile
    local = re.sub(r"\D", "", re.sub(r"^\s*\+49", "", phone, flags=re.I))
    if local.startswith("0"):
        local = local[1:]
    if not local:
        return profile
    adapted = dict(profile)
    adapted_candidate = dict(candidate)
    adapted_candidate["phone"] = local
    adapted["candidate"] = adapted_candidate
    return adapted

async def goto_application(page, url, ats):
    if ats == "ashby" and "ashbyhq.com" in url and not url.rstrip("/").endswith("/application"):
        url = url.rstrip("/") + "/application"
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(2500)
    await common.dismiss_optional_cookie_banner(page)
    # Job boards and employer portals often expose the application form only
    # after an explicit Apply/Bewerben action. Follow one visible handoff and
    # keep the existing page if the control does not navigate anywhere.
    apply_selectors = (
        'a:has-text("Apply for this job")', 'a:has-text("Apply")',
        'button:has-text("Apply")', '[data-qa="btn-apply"]',
        'a:has-text("Jetzt bewerben")', 'button:has-text("Jetzt bewerben")',
        'a:has-text("Bewerbungsformular")',
        'button:has-text("Bewerbungsformular")',
        'a:has-text("Bewerben")', 'button:has-text("Bewerben")',
        'a:has-text("Zur Bewerbung")', 'button:has-text("Zur Bewerbung")',
        'a:has-text("Bewerbung starten")', 'button:has-text("Bewerbung starten")',
    )
    for sel in apply_selectors:
        loc = page.locator(sel).first
        try:
            if await loc.count() and await loc.is_visible():
                before_url = page.url
                before_pages = set(page.context.pages)
                await loc.click(timeout=5000)
                for _ in range(12):
                    if page.url != before_url or any(p not in before_pages for p in page.context.pages):
                        break
                    await page.wait_for_timeout(250)
                new_pages = [p for p in page.context.pages if p not in before_pages]
                if new_pages:
                    popup = new_pages[-1]
                    target = str(popup.url or "")
                    if target and target != "about:blank":
                        await page.goto(target, wait_until="domcontentloaded", timeout=20000)
                    try:
                        await popup.close()
                    except Exception:
                        pass
                else:
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=3000)
                    except Exception:
                        pass
                await page.wait_for_timeout(1200)
                break
        except Exception:
            pass
    await common.dismiss_optional_cookie_banner(page)

async def detect_blockers(page):
    try:
        text = (await page.locator("body").inner_text(timeout=1000)).casefold()
        if re.search(
            r"friendlycaptcha|anti-roboter-verifizierung|anti-robot verification|"
            r"captcha|verify (?:that )?you are human|human verification|"
            r"i am not a robot|unusual traffic|automated requests|nur für menschen|nur fuer menschen",
            text,
        ):
            return "captcha-challenge"
    except Exception:
        pass
    cap = page.locator(
        'iframe[src*="recaptcha"]:visible, iframe[src*="hcaptcha"]:visible, '
        'iframe[src*="friendlycaptcha"]:visible, iframe[src*="challenges.cloudflare.com"]:visible, '
        '.h-captcha:visible, .g-recaptcha:visible, .cf-turnstile:visible, '
        '.frc-captcha:visible, input[name="frc-captcha-solution"]'
    )
    for i in range(await cap.count()):
        box = await cap.nth(i).bounding_box()
        if box and box["width"] > 10 and box["height"] > 10:
            return "captcha-challenge"
    # Some ATS portals use an unlabeled image CAPTCHA followed by a required
    # input such as “Enter the number”. Detect the pattern without reading the
    # image or answering it. Those tasks require the user's human verification.
    try:
        image_number_challenge = await page.evaluate(r"""() => {
          const visible = el => {
            const r = el.getBoundingClientRect(), s = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
          };
          const labelRx = /^(?:enter|type|input)\s+(?:the\s+)?(?:number|code)|(?:zahl|code)\s+eingeben/i;
          for (const input of Array.from(document.querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=radio])'))) {
            if (!visible(input)) continue;
            const label = [
              input.getAttribute('aria-label'), input.getAttribute('placeholder'),
              input.labels ? Array.from(input.labels).map(x => x.innerText).join(' ') : '',
              input.parentElement ? input.parentElement.innerText : ''
            ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
            if (!labelRx.test(label)) continue;
            let node = input;
            for (let depth = 0; node && depth < 4; depth++, node = node.parentElement) {
              const graphics = Array.from(node.querySelectorAll('img,canvas,[role=img]')).filter(visible);
              if (graphics.some(img => {
                const r = img.getBoundingClientRect();
                const meta = [img.getAttribute('alt'), img.getAttribute('title'), img.getAttribute('src'), img.className, img.id].join(' ');
                return /captcha|verification|security.?code/i.test(meta) || (r.width >= 35 && r.width <= 520 && r.height >= 12 && r.height <= 180);
              })) return true;
            }
          }
          return false;
        }""")
        if image_number_challenge:
            return "captcha-challenge"
    except Exception:
        pass
    if re.search(r"sign in|log in to apply|create.*account", (await page.title()).lower()):
        return "login-wall"
    return None

def _is_arithmetic_verification_label(label: str) -> bool:
    """Recognize short arithmetic prompts used as human-verification gates."""
    return bool(re.fullmatch(
        r"\s*\d{1,3}\s*(?:[×x*+\-]|plus\b|minus\b)\s*\d{1,3}\s*=\s*(?:\?\s*)?\*?\s*",
        str(label or ""),
        re.I,
    ))

async def fill_fields(page, fields, profile, job):
    await _mark_inline_required_fields(fields)
    filled, unmapped, min_conf, seen, verify_after_fill = [], [], 1.0, set(), []
    unmapped_file_fields = []
    approved_additional_filenames = set()
    for f in fields:
        if (f.label, f.kind) in seen: continue
        seen.add((f.label, f.kind))
        # Some ATS adapters build a select Field from a placeholder control
        # before the browser has exposed the native <select>'s options. Hydrate
        # from the DOM so profile answers can be matched to the real choices.
        if f.kind == "select" and not f.options:
            try:
                if str(await f.handle.evaluate("e => e.tagName")).upper() == "SELECT":
                    options = []
                    for index in range(await f.handle.locator("option").count()):
                        option = f.handle.locator("option").nth(index)
                        text = (await option.inner_text()).strip()
                        value = await option.get_attribute("value")
                        if text and not re.match(r"^(?:--|please select|select an option)$", text, re.I):
                            options.append((text, value))
                    f.options = options
            except Exception:
                pass
        value, source = common.map_field(f, profile)
        if (
            value is None
            and f.kind in {"text", "textarea"}
            and re.fullmatch(
                r"(?:jobbezeichnung(?:en)?|(?:job|position|role)\s+applied for)"
                r"(?:\s*\([^)]*\))?\s*\*?",
                f.label.strip(),
                re.I,
            )
            and isinstance(job, dict)
            and job.get("title")
        ):
            value, source = str(job["title"]), "job"
        if f.kind == "email" or re.search(r"first\s*name|last\s*name|surname|family name|vorname|nachname", f.label, re.I):
            print(
                f"    identity map {f.label[:80]!r}: kind={f.kind}, source={source or 'none'}, "
                f"value_present={value is not None and str(value) != ''}",
                file=sys.stderr,
            )
        async def with_retry(op, fld):
            try:
                return await op(fld), fld
            except Exception:
                if not await common.retag(fld): raise
                return await op(fld), fld
        if source == "file-missing":
            if f.kind == "file":
                unmapped_file_fields.append(f)
                if not await common.clear_unmapped_file(f):
                    unmapped.append((f.label, "needs human: an unapproved attachment remains in this upload field"))
            if f.required:
                if not any(label == f.label for label, _ in unmapped):
                    unmapped.append((f.label, "needs human: required file (résumé/cover letter) is unavailable"))
            continue
        if source == "sensitive-missing":
            # Optional demographic fields are left blank when the profile does
            # not state a value. Do not open a combobox just to search for a
            # decline option when the form does not require an answer.
            # A work-authorization status is always treated as required when
            # displayed: leaving a preselected or ambiguous status untouched
            # could contradict the confirmed visa profile.
            visa_status_question = bool(re.search(
                r"work authorization.{0,50}\bstatus\b|\bstatus\b.{0,50}work authorization",
                f.label, re.I,
            ))
            needs_resolution = f.required or visa_status_question
            if not needs_resolution:
                continue
            chosen, f = (await with_retry(lambda g: common.pick_combobox_option(g, common.DECLINE_RX), f)) if f.kind in ("text","select") else (None, f)
            if chosen:
                filled.append((f.label, f"decline:{chosen[:40]}")); continue
            if needs_resolution:
                unmapped.append((f.label, "needs human: demographic/legal field with no decline option or profile value"))
            continue
        if f.kind == "checkbox" and value is None:
            continue  # option-style checkboxes (e.g. 'how did you hear') are never individually required
        if f.kind == "file" and value is None:
            # Never ask a language model to guess an upload path. Clear any
            # preselected or session-restored file from an unclassified slot.
            unmapped_file_fields.append(f)
            cleared = await common.clear_unmapped_file(f)
            if not cleared:
                print(f"    file clear failed for unmapped field {f.label[:100]!r}", file=sys.stderr)
                unmapped.append((f.label, "needs human: an unapproved attachment remains in this upload field"))
            else:
                print(f"    unmapped file field cleared: {f.label[:100]!r}", file=sys.stderr)
            if f.required:
                if not any(label == f.label for label, _ in unmapped):
                    unmapped.append((f.label, "needs human: required document is not explicitly mapped"))
            continue
        if value is None and source is None and f.required:
            # The SDK call is synchronous. Run it off the browser event loop so
            # network stalls cannot block Playwright or defeat the per-job
            # asyncio timeout in the adapter.
            r = await asyncio.to_thread(
                llm.answer_question, f.label, f.kind, f.options, profile, job,
            )
            if r.get("answer") and r.get("confidence", 0) >= profile["policy"]["min_confidence"]:
                value, source, min_conf = r["answer"], "llm", min(min_conf, r["confidence"])
            else:
                unmapped.append((f.label, r.get("reason", "no mapping")))
                continue
        if value is None:
            continue
        try:
            if source in ("sensitive", "llm") and f.kind == "text":
                vals = value if isinstance(value, list) else [value]
                got = []
                for v in vals:
                    rx = common.sensitive_rx(v) if source == "sensitive" else common.value_rx(v)
                    chosen, f = await with_retry(lambda g: common.pick_combobox_option(g, rx), f)
                    if chosen: got.append(chosen)
                if got:
                    filled.append((f.label, f"{source}:{','.join(t[:25] for t in got)}")); continue
            _, f = await with_retry(lambda g: common.fill_field(g, value), f)
            filled.append((f.label, source))
            if (
                f.kind == "file"
                and isinstance(value, (str, bytes))
                and re.search(r"additional attachments|other attachments|weitere anhänge|sonstige anhänge", f.label, re.I)
            ):
                approved_additional_filenames.add(common.Path(value).name)
            if f.kind in {"email", "text", "textarea"}:
                verify_after_fill.append((f, str(value), source))
        except Exception as e:
            if f.required:
                unmapped.append((f.label, f"fill-error: {repr(e)[:120]}"))

    # Some ATS forms rerender a whole section after a file upload or field
    # update. Verify critical identity/contact fields after all writes and
    # restore confirmed values after the page has settled. Some portals start
    # asynchronous CV parsing after upload and clear inputs after the upload
    # event returns.
    await page.wait_for_timeout(700)
    verified = False
    for _attempt in range(3):
        for f, expected, source in verify_after_fill:
            try:
                actual = await f.handle.input_value(timeout=1000)
            except Exception:
                actual = None
            if actual is None or actual.strip() != expected.strip():
                try:
                    rebound = await common.retag(f)
                except Exception:
                    rebound = False
                if not rebound:
                    continue
                try:
                    await common.fill_field(f, expected)
                except Exception:
                    continue
        await page.wait_for_timeout(300)
        verified = True
        for f, expected, _source in verify_after_fill:
            try:
                actual = await f.handle.input_value(timeout=1000)
            except Exception:
                actual = None
            if actual is None or actual.strip() != expected.strip():
                try:
                    if not await common.retag(f):
                        verified = False
                        break
                    actual = await f.handle.input_value(timeout=1000)
                except Exception:
                    verified = False
                    break
            if actual.strip() != expected.strip():
                verified = False
                break
        if verified:
            break
        await page.wait_for_timeout(200)

    # One field update can reset an earlier control on portals with staged
    # React forms. Recheck every critical value together after the final pass.
    for f, expected, source in verify_after_fill:
        try:
            actual = await f.handle.input_value()
            if actual.strip() != expected.strip() and await common.retag(f):
                actual = await f.handle.input_value()
            if actual.strip() != expected.strip():
                if (f.label, source) in filled:
                    filled.remove((f.label, source))
                if f.required and not any(label == f.label for label, _ in unmapped):
                    unmapped.append((f.label, "fill-error: confirmed value did not persist"))
        except Exception:
            if (f.label, source) in filled:
                filled.remove((f.label, source))
            if f.required and not any(label == f.label for label, _ in unmapped):
                unmapped.append((f.label, "fill-error: confirmed value could not be verified"))

    # A later select or text update can restore an attachment chip from the
    # ATS's staged form state. Clear unmapped upload slots again immediately
    # before the submit gate, and block the form if the file remains.
    for f in unmapped_file_fields:
        if not await common.clear_unmapped_file(f):
            if not any(
                label == f.label and "unapproved attachment" in reason
                for label, reason in unmapped
            ):
                unmapped.append((f.label, "needs human: an unapproved attachment remains in this upload field"))

    scopes = getattr(page, "frames", None) or [page]
    for scope in scopes:
        if not await common.clear_staged_additional_attachments(
            scope, allowed_filenames=approved_additional_filenames,
        ):
            print("    staged additional attachment remains; pausing before submit", file=sys.stderr)
            label = "Additional attachments"
            if not any("unapproved attachment" in reason for _field, reason in unmapped):
                unmapped.append((label, "needs human: a staged additional attachment could not be removed"))
    return filled, unmapped, min_conf

async def run(page, url, ats, profile, job, screenshot_path, live=False, pause_for_human=None, review_pause=None, allow_flagged=False, credentials=None, registration=None):
    """Returns dict(status='submitted'|'dry-run-ok'|'exception', reason, detail, filled, unmapped)."""
    # Playwright's 30-second default made missing/detached controls stall an
    # entire application cycle. Navigation and explicit waits below keep
    # their own longer limits; locator lookups should fail promptly so the
    # agent can record the field and move on safely.
    set_default_timeout = getattr(page, "set_default_timeout", None)
    if callable(set_default_timeout):
        set_default_timeout(6000)
    await goto_application(page, url, ats)
    body = await page.content()
    # Site credentials are injected locally. They are never added to the profile
    # passed to the language model. Without a matching saved credential, stop.
    registered, login_error = await fill_saved_credentials(page, credentials, registration)
    page._job_agent_registration_detected = registered
    if login_error:
        reason = str(login_error).split(":", 1)[0]
        return {"status": "exception", "reason": reason, "detail": str(login_error)}
    # Some employer pages inject their cookie panel after navigation or after
    # the saved-account step. Apply the user's necessary-only choice again
    # before discovering/filling controls so a late modal cannot cover them.
    await common.dismiss_optional_cookie_banner(page)
    body = await page.content()
    hostname = (urlsplit(page.url or "").hostname or "").casefold()
    if hostname == "xing.com" or hostname.endswith(".xing.com"):
        try:
            page_text = await page.locator("body").inner_text(timeout=1500)
        except Exception:
            page_text = ""
        if _xing_profile_creation_required(page.url, page_text):
            page._job_agent_registration_detected = True
            return {
                "status": "exception",
                "reason": "required-fields-unresolved",
                "detail": "XING needs your consent to create its profile from CV data before submission. The agent paused without creating the profile or submitting the application.",
            }
    if re.search(r"job (posting )?(has )?(been )?(closed|filled)|no longer accepting applications|position is no longer available|vacancy has been filled", body[:12000], re.I):
        return {"status": "exception", "reason": "posting-closed", "detail": page.url}
    if re.search(r"(?:sign in|log in).{0,50}(?:apply|continue)|create an? account.{0,50}(?:apply|continue)", body[:8000], re.I):
        return {"status": "exception", "reason": "login-wall", "detail": page.url}
    if re.search(r"candidates.{0,4}AI usage|policy for using AI in (our|the) application|do not use AI assist|without (the use of|using) AI (assistants|tools)", body, re.I):
        return {"status": "exception", "reason": "ai-policy-human-required",
                "detail": "posting declares an AI-usage policy for applications; complete by hand"}
    all_filled = []
    min_conf = 1.0
    for step in range(12):
        fields = []
        for frame in list(page.frames):
            try:
                fields.extend(await common.discover(frame))
            except Exception:
                continue
        if not fields:
            # Custom-domain sites often embed the real form in a Greenhouse/Ashby iframe.
            src = await page.evaluate("""()=>{const f=document.querySelector('iframe[src*="greenhouse"],iframe[src*="ashbyhq"],#grnhse_iframe');return f?f.src:null}""")
            if src:
                await page.goto(src, wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(2500)
                fields = await common.discover(page)
            if not fields:
                # CAPTCHA and sign-in walls often replace the application form
                # entirely. Classify them before returning a generic form-load
                # failure so the user receives an actionable notification.
                for frame in list(page.frames):
                    try:
                        blocker = await detect_blockers(frame)
                    except Exception:
                        continue
                    if blocker:
                        detail = (
                            "A human verification challenge blocks this form. No application was submitted."
                            if blocker == "captcha-challenge"
                            else "The site requires sign-in or registration before an application form is available."
                        )
                        return {
                            "status": "exception",
                            "reason": "captcha-needs-human" if blocker == "captcha-challenge" else "login-wall",
                            "detail": detail,
                            "filled": all_filled,
                        }
                return {"status": "exception", "reason": "no-application-form", "detail": "no visible form fields found"}

        # Some sites present a CAPTCHA as a short arithmetic form label rather
        # than using the word "captcha" or embedding a challenge widget. Do not
        # send it to the answer model or try to solve it. Pause for the user.
        if any(_is_arithmetic_verification_label(getattr(field, "label", "")) for field in fields):
            return {
                "status": "exception",
                "reason": "captcha-needs-human",
                "detail": "A human verification question blocks this form. No application was submitted.",
                "filled": all_filled,
            }

        page_text = ""
        if (urlsplit(page.url or "").hostname or "").casefold().endswith("xing.com"):
            try:
                page_text = await page.locator("body").inner_text(timeout=1000)
            except Exception:
                pass
        step_profile = _profile_for_form_page(profile, page.url, page_text)
        filled, unmapped, confidence = [], [], 1.0
        # Forms sometimes rerender fields after uploads, selects, or identity
        # entry. Re-discover after every pass, then audit the live required and
        # starred controls. Keep retrying while the pass fills something new;
        # the per-form 20-minute watchdog bounds the overall attempt.
        previous_signature = None
        previous_filled_count = -1
        fill_pass = 0
        stalled_retries = 0
        while True:
            fill_pass += 1
            if fill_pass > 1:
                await page.wait_for_timeout(350)
            pass_filled, pass_unmapped, pass_confidence = await fill_fields(
                page, fields, step_profile, job,
            )
            for item in pass_filled:
                if item not in all_filled:
                    all_filled.append(item)
            filled = pass_filled
            unmapped = pass_unmapped
            confidence = min(confidence, pass_confidence)
            min_conf = min(min_conf, confidence)

            # A fill can reveal new controls or replace the controls we just
            # handled. Audit a fresh snapshot so a stale field cannot make the
            # form appear complete.
            refreshed = []
            for frame in list(page.frames):
                try:
                    refreshed.extend(await common.discover(frame))
                except Exception:
                    continue
            if refreshed:
                fields = refreshed
            required_gaps = await _required_field_gaps(fields)
            required_gaps.extend(await _semantic_field_gaps(fields, step_profile))
            required_gaps = list(dict.fromkeys(required_gaps))
            signature = tuple(sorted(set(required_gaps + [label for label, _reason in unmapped])))
            # Finish populating fields first, then stop retrying when a human
            # verification challenge is already visible. Repeating an
            # unchanged field audit cannot clear a CAPTCHA and would hold the
            # queue until the full 20-minute deadline. The caller records this
            # as pending action and preserves the filled form screenshot.
            blocker = None
            for frame in list(page.frames):
                try:
                    blocker = await detect_blockers(frame)
                except Exception:
                    continue
                if blocker:
                    break
            if blocker == "captcha-challenge":
                return {
                    "status": "exception",
                    "reason": "captcha-needs-human",
                    "detail": "A human verification challenge blocks this form. No application was submitted.",
                    "filled": all_filled,
                    "unmapped": unmapped,
                }
            if not signature:
                break
            if signature == previous_signature and len(all_filled) <= previous_filled_count:
                # Some ATS controls appear late or reject a value while their
                # client-side validation is still settling. Do not give up on
                # the first identical audit: retry the required fields with a
                # growing pause. Stop after several unchanged retries so one
                # unknown or rejected answer cannot hold the entire queue until
                # the per-form deadline. The final audit below returns the
                # unresolved labels without submitting.
                stalled_retries += 1
                if stalled_retries > 3:
                    break
                delay_ms = min(15000, 500 * (2 ** min(stalled_retries - 1, 5)))
                await page.wait_for_timeout(delay_ms)
            else:
                stalled_retries = 0
            previous_signature = signature
            previous_filled_count = len(all_filled)
        try:
            # Preserve each filled page. The prior implementation overwrote a
            # single screenshot on every wizard step, hiding where a form
            # stalled and which required fields remained visible.
            await page.screenshot(
                path=_step_screenshot_path(screenshot_path, step, "filled"),
                full_page=True,
            )
        except Exception:
            logger.debug("Could not save filled form step screenshot", exc_info=True)
        remaining_gaps = await _required_field_gaps(fields)
        remaining_gaps.extend(await _semantic_field_gaps(fields, step_profile))
        remaining_gaps = list(dict.fromkeys(remaining_gaps))
        if unmapped or remaining_gaps:
            unresolved = list(dict.fromkeys(
                [f"{label} ({reason})" for label, reason in unmapped] + remaining_gaps
            ))
            return {"status": "exception", "reason": "required-fields-unresolved",
                    "detail": "; ".join(unresolved[:8]),
                    "filled": all_filled, "unmapped": unmapped}
        if not live:
            return {"status": "dry-run-ok", "filled": all_filled, "unmapped": [], "confidence": min_conf}

        # The Job Agent selected this row under its confirmed age and checkbox
        # rules. The user has authorized automatic submissions for eligible rows.
        if ats in INVISIBLE_CAPTCHA_ATS and not allow_flagged:
            return {"status": "exception", "reason": "recaptcha-v3-apply-by-hand", "filled": all_filled,
                    "detail": f"{ats} uses invisible reCAPTCHA v3, which scores the whole browser session; "
                              "automated submits get flagged as spam; apply by hand."}
        blocker = None
        for frame in list(page.frames):
            try:
                blocker = await detect_blockers(frame)
            except Exception:
                continue
            if blocker:
                break
        if blocker == "captcha-challenge":
            return {"status": "exception", "reason": "captcha-needs-human", "detail": page.url,
                    "filled": all_filled}

        submit = await _find_action(page, SUBMIT_RX)
        if submit is not None:
            before_submit_url = page.url
            await submit.click()
            deadline = asyncio.get_running_loop().time() + 20
            evidence_text = ""
            validation_text = ""
            while asyncio.get_running_loop().time() < deadline:
                for frame in list(page.frames):
                    try:
                        current_text = await frame.locator("body").inner_text(timeout=700)
                    except Exception:
                        continue
                    if CONFIRM_RX.search(current_text):
                        evidence_text = current_text
                        break
                    if CAPTCHA_FAILURE_RX.search(current_text):
                        return {
                            "status": "exception",
                            "reason": "captcha-needs-human",
                            "detail": "The site's CAPTCHA verification failed after the submit attempt. No application confirmation was received.",
                            "filled": all_filled,
                        }
                    if VALIDATION_ERROR_RX.search(current_text):
                        validation_text = current_text
                        break
                if evidence_text:
                    break
                if validation_text:
                    break
                await page.wait_for_timeout(500)
            if evidence_text:
                try:
                    submit_still_visible = await submit.is_visible()
                except Exception:
                    submit_still_visible = False
                if page.url == before_submit_url and submit_still_visible:
                    return {"status": "exception", "reason": "no-confirmation-after-submit",
                            "detail": "confirmation wording appeared, but the form and submit control remained visible"}
                await page.screenshot(path=screenshot_path.replace(".png", "_confirm.png"), full_page=True)
                return {"status": "submitted", "filled": all_filled, "confidence": min_conf,
                        "detail": "site confirmation detected: " + re.sub(r"\s+", " ", evidence_text)[:260]}
            if validation_text:
                # Some portals expose requiredness only after submit and show
                # inline errors without native `required`/`aria-required`
                # attributes. Re-discover those controls, refill confirmed
                # values, and retry only if the error audit is now clean.
                refreshed = []
                for frame in list(page.frames):
                    try:
                        refreshed.extend(await common.discover(frame))
                    except Exception:
                        continue
                if refreshed:
                    fields = refreshed
                retry_filled, retry_unmapped, retry_confidence = await fill_fields(
                    page, fields, step_profile, job,
                )
                for item in retry_filled:
                    if item not in all_filled:
                        all_filled.append(item)
                min_conf = min(min_conf, retry_confidence)
                gaps = await _required_field_gaps(fields)
                blocker = None
                for frame in list(page.frames):
                    try:
                        blocker = await detect_blockers(frame)
                    except Exception:
                        continue
                    if blocker:
                        break
                if blocker == "captcha-challenge":
                    return {
                        "status": "exception",
                        "reason": "captcha-needs-human",
                        "detail": "A human verification challenge blocks this form. No application was submitted.",
                        "filled": all_filled,
                        "unmapped": retry_unmapped,
                    }
                if retry_unmapped or gaps or not retry_filled:
                    try:
                        await page.screenshot(path=screenshot_path, full_page=True)
                    except Exception:
                        pass
                    unresolved = list(dict.fromkeys(
                        [f"{label} ({reason})" for label, reason in retry_unmapped] + gaps
                    ))
                    return {
                        "status": "exception",
                        "reason": "required-fields-unresolved",
                        "detail": "Inline validation remains after retry: "
                                  + ("; ".join(unresolved[:8]) or re.sub(r"\s+", " ", validation_text)[:500]),
                        "filled": all_filled,
                        "unmapped": retry_unmapped,
                    }
                # Re-enter the existing audit loop. File uploads are idempotent,
                # so this pass will not create duplicate attachment chips.
                continue
            for frame in list(page.frames):
                try:
                    current_text = await frame.locator("body").inner_text(timeout=900)
                except Exception:
                    continue
                if CAPTCHA_FAILURE_RX.search(current_text):
                    return {
                        "status": "exception",
                        "reason": "captcha-needs-human",
                        "detail": "The site's CAPTCHA verification failed after the submit attempt. No application confirmation was received.",
                        "filled": all_filled,
                    }
            return {"status": "exception", "reason": "no-confirmation-after-submit", "detail": page.url}

        next_button = await _find_action(page, CONTINUE_RX)
        if next_button is None:
            return {"status": "exception", "reason": "no-submit-button", "detail": "no submit or next-step control found",
                    "filled": all_filled}
        if not await next_button.is_enabled():
            return {"status": "exception", "reason": "required-fields-unresolved",
                    "detail": "The next-step control stayed disabled after profile fields were filled.",
                    "filled": all_filled}
        before_url = page.url
        try:
            before_text = (await page.locator("body").inner_text(timeout=1500))[:5000]
        except Exception:
            before_text = ""
        await next_button.click()
        # XING updates its multi-step form client-side. Its validation and
        # React state transition often take longer than the old fixed 1.2s
        # wait, which misclassified a slow transition as a missing user fact.
        is_xing = (urlsplit(page.url or "").hostname or "").casefold().endswith("xing.com")
        deadline = asyncio.get_running_loop().time() + (8 if is_xing else 1.2)
        after_text = before_text
        after_url = before_url
        while asyncio.get_running_loop().time() < deadline:
            await page.wait_for_timeout(400 if is_xing else 1200)
            after_url = page.url
            try:
                after_text = (await page.locator("body").inner_text(timeout=1500))[:5000]
            except Exception:
                after_text = ""
            if after_url != before_url or after_text != before_text:
                break
        try:
            await page.screenshot(
                path=_step_screenshot_path(screenshot_path, step, "advanced"),
                full_page=True,
            )
        except Exception:
            logger.debug("Could not save advanced form step screenshot", exc_info=True)
        if page.url == before_url and before_text == after_text:
            return {"status": "exception", "reason": "required-fields-unresolved",
                    "detail": "The application form did not advance after the next-step control was clicked.",
                    "filled": all_filled}

    return {"status": "exception", "reason": "required-fields-unresolved",
            "detail": "The application form exceeded the 12-step safety limit.", "filled": all_filled}


async def _register_account_locally(page, registration: dict, password_fields) -> tuple[bool, str | None]:
    """Create an account only on a detected registration form; keep credentials local."""
    if not registration:
        return False, "registration-required"
    profile = registration.get("profile") or {}
    email = str(profile.get("email") or "").strip()
    first_name = str(profile.get("first_name") or "").strip()
    last_name = str(profile.get("last_name") or "").strip()
    if not email:
        return False, "registration-required"

    alphabet = string.ascii_letters + string.digits + "!@#$%_-"
    password = "".join(secrets.choice(alphabet) for _ in range(28))
    password = secrets.choice(string.ascii_uppercase) + secrets.choice(string.ascii_lowercase) + secrets.choice(string.digits) + secrets.choice("!@#$%_-" ) + password[4:]
    register_rx = re.compile(
        r"^(?:create account|create my account|register|register and apply|sign up|"
        r"registrieren|konto erstellen|account erstellen|profil erstellen|next|continue|weiter)$", re.I,
    )
    accepted = False
    verify_needed = False
    submitted_at_ms = 0
    for _step in range(6):
        try:
            body = (await page.locator("body").inner_text(timeout=1000))[:10000]
        except Exception:
            body = ""
        if re.search(
            r"captcha|friendlycaptcha|anti[- ]robot verification|robot check|human verification|"
            r"sicherheitsprüfung|anti-roboter-verifizierung|i am not a robot",
            body, re.I,
        ):
            return False, "captcha-needs-human"
        verify_needed = bool(re.search(
            r"verify your email|check your inbox|confirmation email|confirm your email|"
            r"email verification|bestätigungs.?e-?mail|e-?mail bestätigen|postfach|"
            r"enter.{0,30}(?:verification|security|confirmation) code|bestätigungscode|sicherheitscode",
            body, re.I,
        ))
        if verify_needed:
            accepted = True
            break

        controls = page.locator('input:visible, textarea:visible, select:visible')
        missing: list[str] = []
        for index in range(await controls.count()):
            field = controls.nth(index)
            try:
                meta = await field.evaluate("""el => {
                  const labels = [...document.querySelectorAll('label')]
                    .filter(label => label.control === el || (el.id && label.htmlFor === el.id))
                    .map(label => label.innerText || '').join(' ');
                  return {type:(el.type||el.tagName||'').toLowerCase(),name:el.name||'',id:el.id||'',
                    autocomplete:el.autocomplete||'',placeholder:el.placeholder||'',
                    aria:el.getAttribute('aria-label')||'',label:labels,
                    required:!!el.required||el.getAttribute('aria-required')==='true',
                    checked:!!el.checked,value:el.value||''};
                }""")
            except Exception:
                continue
            hint = " ".join(str(meta.get(key) or "") for key in (
                "name", "id", "autocomplete", "placeholder", "aria", "label",
            )).casefold()
            kind = str(meta.get("type") or "").casefold()
            filled = False
            try:
                if kind == "password":
                    await field.fill(password)
                    filled = True
                elif kind == "email" or re.search(r"e-?mail|username|user name", hint):
                    await field.fill(email)
                    filled = True
                elif re.search(r"first.?name|given.?name|vorname", hint) and first_name:
                    await field.fill(first_name)
                    filled = True
                elif re.search(r"last.?name|family.?name|surname|nachname", hint) and last_name:
                    await field.fill(last_name)
                    filled = True
                elif kind in {"checkbox", "radio"}:
                    if meta.get("required") and re.search(r"terms|conditions|privacy|datenschutz|nutzungsbedingungen", hint):
                        await field.check()
                        filled = True
                elif kind in {"submit", "button", "file", "hidden"}:
                    continue
            except Exception:
                if meta.get("required"):
                    missing.append(str(meta.get("label") or meta.get("name") or "required field"))
                continue
            if meta.get("required") and not filled and not meta.get("value"):
                missing.append(str(meta.get("label") or meta.get("name") or "required field"))
        if missing:
            return False, "registration-required: missing confirmed fields: " + ", ".join(missing[:5])
        if not await password_fields.count():
            return False, "registration-required"

        actions = page.locator('button:visible, input[type="submit"]:visible')
        action = None
        action_label = ""
        for index in range(await actions.count()):
            candidate = actions.nth(index)
            try:
                label = (await candidate.inner_text()).strip()
                if not label:
                    label = (await candidate.get_attribute("value") or "").strip()
            except Exception:
                continue
            if register_rx.fullmatch(label):
                action, action_label = candidate, label.casefold()
                break
        if action is None:
            return False, "registration-required"

        before_url, before = str(getattr(page, "url", "")), body
        submitted_at_ms = int(time.time() * 1000)
        try:
            await action.click(timeout=8000)
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass
            await page.wait_for_timeout(900)
            after = (await page.locator("body").inner_text(timeout=1000))[:10000]
        except Exception:
            return False, "registration-required"

        if re.search(
            r"captcha|friendlycaptcha|anti[- ]robot verification|robot check|human verification|"
            r"sicherheitsprüfung|anti-roboter-verifizierung|i am not a robot",
            after, re.I,
        ):
            return False, "captcha-needs-human"
        verify_needed = bool(re.search(
            r"verify your email|check your inbox|confirmation email|confirm your email|"
            r"email verification|bestätigungs.?e-?mail|e-?mail bestätigen|postfach|"
            r"enter.{0,30}(?:verification|security|confirmation) code|bestätigungscode|sicherheitscode",
            after, re.I,
        ))
        if verify_needed:
            accepted = True
            break
        still_registration = await password_fields.count() > 0 and bool(re.search(
            r"sign up|register|create an account|create account|registrieren|konto erstellen",
            after, re.I,
        ))
        if still_registration:
            if action_label in {"next", "continue", "weiter"} and (
                str(getattr(page, "url", "")) != before_url or after != before
            ):
                continue
            return False, "registration-required"
        accepted = bool(
            not await page.locator('input[type="password"]:visible').count()
            or re.search(r"welcome|willkommen|account (?:created|registered)|konto (?:erstellt|angelegt)", after, re.I)
        )
        if accepted:
            break
        return False, "registration-required"

    if not accepted:
        return False, "registration-required: account setup did not reach a confirmed next step"

    # Save only after the site accepted the registration or entered its email
    # verification step. Passwords stay in the DPAPI vault and never enter logs
    # or an external model prompt.
    try:
        from integrations.accounts_log import log_account
        log_account(
            registration["log_path"],
            str(registration.get("company") or ""),
            str(registration.get("job_title") or ""),
            str(registration.get("url") or page.url),
            email,
            password,
        )
    except Exception:
        return False, "Account registration was accepted, but the encrypted credential vault could not save it."
    if verify_needed:
        # When OAuth is connected, complete only an explicit, recent Gmail
        # verification prompt locally. Mail contents and codes never enter an
        # LLM call. Missing OAuth simply leaves a clear user-action outcome.
        try:
            verified = await _complete_gmail_verification(page, submitted_at_ms)
        except Exception as exc:
            logger.info("Local Gmail verification did not complete (%s)", type(exc).__name__)
            verified = False
        if verified:
            return True, None
        return True, "email-verification-required"
    return True, None


async def _complete_gmail_verification(page, submitted_at_ms: int) -> bool:
    """Use a recent XING Gmail verification code locally when one is available."""
    try:
        body = (await page.locator("body").inner_text(timeout=1000))[:8000]
    except Exception:
        body = ""
    if not re.search(
        r"verification|verify|security|confirmation|bestätigungscode|sicherheitscode|"
        r"enter.{0,30}code|code.{0,30}(?:sent|email|e-mail|gesendet)",
        body, re.I,
    ):
        return False
    from integrations.gmail_api import search_messages
    messages = search_messages(
        'newer_than:1h {verification verify confirmation confirm "security code" "verification code"}',
        max_results=30,
    )
    code_pattern = re.compile(
        r"(?:verification|security|confirmation|one[- ]time|bestätigungs|sicherheits)"
        r"\s*(?:code|passcode|pin)?\s*(?:is\s*)?[:#=-]?\s*([A-Z0-9]{4,10})\b",
        re.I,
    )
    code = None
    verification_link = None
    for message in messages:
        if int(message.get("internal_date") or 0) < submitted_at_ms:
            continue
        raw_body = str(message.get("body") or "")
        for href, anchor_text in re.findall(
            r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a\s*>",
            raw_body, re.I | re.S,
        ):
            href = html.unescape(href).strip()
            label = html.unescape(re.sub(r"<[^>]+>", " ", anchor_text))
            if re.search(r"verify|confirm|activate|bestätig|verify", label + " " + href, re.I):
                parsed_link, parsed_page = urlsplit(href), urlsplit(str(getattr(page, "url", "")))
                target_host = (parsed_page.hostname or "").casefold().removeprefix("www.")
                link_host = (parsed_link.hostname or "").casefold().removeprefix("www.")
                if parsed_link.scheme == "https" and target_host and link_host and (
                    target_host == link_host or target_host.endswith("." + link_host)
                    or link_host.endswith("." + target_host)
                ):
                    verification_link = href
                    break
        if verification_link:
            break
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", raw_body)).split())
        for match in code_pattern.finditer(text):
            candidate = match.group(1)
            # Avoid treating an ordinary word following a subject's phrase
            # "verification code" as the code itself.
            if candidate.isalpha() and (
                candidate.islower() or candidate.isupper()
                or re.fullmatch(r"[A-Z][a-z]+", candidate)
            ):
                continue
            code = candidate
            break
        if code:
            break
    if verification_link:
        try:
            await page.goto(verification_link, wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_timeout(900)
            after_link = (await page.locator("body").inner_text(timeout=1000))[:8000]
            if re.search(r"captcha|robot check|human verification|sicherheitsprüfung|anti-roboter-verifizierung", after_link, re.I):
                return False
            return bool(re.search(
                r"verified|email confirmed|account activated|account created|welcome|willkommen|"
                r"e-mail bestätigt|e-mail verifiziert|konto aktiviert|konto erstellt",
                after_link, re.I,
            ))
        except Exception:
            return False
    if not code:
        return False

    code_fields = page.locator(
        'input[autocomplete="one-time-code"]:visible, input[name*="verification" i]:visible, '
        'input[name*="security" i]:visible, input[name*="code" i]:visible, '
        'input[aria-label*="code" i]:visible, input[maxlength="1"]:visible'
    )
    count = await code_fields.count()
    if not count:
        return False
    if count == 1:
        await code_fields.first.fill(code)
    elif count >= len(code):
        for index, character in enumerate(code):
            await code_fields.nth(index).fill(character)
    else:
        return False

    actions = page.locator('button:visible, input[type="submit"]:visible')
    verify_rx = re.compile(r"^(?:verify|confirm|continue|submit|bestätigen|code bestätigen|weiter)$", re.I)
    for index in range(await actions.count()):
        action = actions.nth(index)
        try:
            label = (await action.inner_text()).strip()
            if not label:
                label = (await action.get_attribute("value") or "").strip()
            if verify_rx.fullmatch(label):
                await action.click(timeout=6000)
                await page.wait_for_timeout(1000)
                after = (await page.locator("body").inner_text(timeout=1000))[:8000]
                return not bool(re.search(
                    r"incorrect code|invalid code|wrong code|falscher code|ungültiger code|"
                    r"bestätigungscode|sicherheitscode|verification code|security code",
                    after, re.I,
                ))
        except Exception:
            continue
    return False


async def _open_registration_from_login(page) -> bool:
    """Follow a clear sign-up link from a rejected-login page, once."""
    try:
        body = await page.locator("body").inner_text(timeout=1000)
    except Exception:
        body = ""
    if re.search(r"captcha|robot check|human verification|sicherheitsprüfung", body, re.I):
        return False
    link_rx = re.compile(
        r"^(?:register(?: now(?: free of charge)?| for free)?|join(?: now)?|create (?:an )?account|"
        r"sign up|registrieren|jetzt registrieren)$", re.I,
    )
    for role in ("link", "button"):
        actions = page.get_by_role(role, name=link_rx)
        for index in range(await actions.count()):
            action = actions.nth(index)
            try:
                if not await action.is_visible():
                    continue
                await action.click(timeout=5000)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                await page.wait_for_timeout(800)
                return True
            except Exception:
                continue
    return False


async def fill_saved_credentials(page, credentials, registration: dict | None = None):
    """Sign in with saved credentials or create and locally save a new account."""
    passwords = page.locator('input[type="password"]:visible')
    count = await passwords.count()
    if not count:
        if registration:
            try:
                path = urlsplit(str(getattr(page, "url", ""))).path
                body = await page.locator("body").inner_text(timeout=800)
            except Exception:
                path, body = "", ""
            if re.search(r"(?:^|/)(?:register|signup|create-account)(?:/|$)", path, re.I):
                return False, "registration-required"
        return False, None

    async def registration_form(password_fields) -> bool:
        for index in range(await password_fields.count()):
            try:
                autocomplete = (await password_fields.nth(index).get_attribute("autocomplete") or "").casefold()
                name = (await password_fields.nth(index).get_attribute("name") or "").casefold()
                if autocomplete == "new-password" or "register" in name:
                    return True
            except Exception:
                continue
        try:
            body = await page.locator("body").inner_text(timeout=800)
            title = await page.title()
            current_url = str(getattr(page, "url", ""))
        except Exception:
            body, title, current_url = "", "", ""
        return bool(re.search(
            # "Register now" is often only a promotional link on a sign-in
            # screen (XING says "Not joined yet? Register now"). Treating it
            # as a registration form prevented the agent from using saved
            # credentials. The password field's autocomplete/name and explicit
            # form/path wording above are stronger evidence of registration.
            r"register and apply|create an account(?:\s+(?:with|to apply))|account registration|/register(?:[/?#]|$)|/signup(?:[/?#]|$)",
            f"{title}\n{body}\n{current_url}", re.I,
        ))

    is_registration = await registration_form(passwords)
    if is_registration and not credentials and registration:
        return await _register_account_locally(page, registration, passwords)
    if not credentials:
        return False, "registration-required" if is_registration else "login-wall"
    email, password = credentials

    if is_registration:
        # Prefer the site's explicit existing-member link when available. Do
        # not fill or submit a registration form with the saved credentials.
        try:
            member_link = page.get_by_role(
                "link",
                name=re.compile(r"already .*member|existing (?:user|member)|sign in|log in|anmelden", re.I),
            ).first
            if await member_link.count() and await member_link.is_visible():
                href = (await member_link.get_attribute("href") or "").strip()
                if href.startswith("https://"):
                    await page.goto(href, wait_until="domcontentloaded", timeout=20000)
                else:
                    await member_link.click(timeout=5000)
                await page.wait_for_timeout(1000)
                passwords = page.locator('input[type="password"]:visible')
                count = await passwords.count()
        except Exception:
            pass
        if count and await registration_form(passwords):
            return False, "registration-required"
        if not count:
            return False, "login-wall"

    email_inputs = page.locator(
        'input[type="email"]:visible, input[autocomplete="username"]:visible, '
        'input[name*="email" i]:visible, input[name*="user" i]:visible'
    )
    for index in range(await email_inputs.count()):
        field = email_inputs.nth(index)
        if await field.is_enabled():
            await field.fill(email)
    for index in range(count):
        field = passwords.nth(index)
        if await field.is_enabled():
            await field.fill(password)
    actions = page.locator('button:visible, input[type="submit"]:visible')
    action_rx = re.compile(r"sign in|log in|login|anmelden|continue", re.I)
    for index in range(await actions.count()):
        button = actions.nth(index)
        label = (await button.inner_text()).strip() if await button.evaluate("e => e.tagName.toLowerCase() === 'button'") else (await button.get_attribute("value") or "")
        if action_rx.search(label):
            await button.click()
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass  # many account forms advance without a document navigation
            await page.wait_for_timeout(1200)
            remaining = page.locator('input[type="password"]:visible')
            if await remaining.count():
                # A rejected login may offer a distinct registration route.
                # Try it once only when the site visibly exposes a sign-up
                # control; never repurpose rejected credentials as a password.
                try:
                    after_login = await page.locator("body").inner_text(timeout=1000)
                except Exception:
                    after_login = ""
                if registration and not re.search(
                    r"captcha|robot check|human verification|sicherheitsprüfung", after_login, re.I
                ) and await _open_registration_from_login(page):
                    registration_passwords = page.locator('input[type="password"]:visible')
                    if await registration_passwords.count():
                        created, registration_error = await _register_account_locally(
                            page, registration, registration_passwords
                        )
                        if created or registration_error:
                            return created, registration_error
                # Preserve a retry opportunity if the page asks for a second
                # step, but don't assume the login/registration succeeded.
                return False, "invalid-saved-credentials"
            return False, None
    return False, "login-wall"


async def _find_action(page, pattern):
    """Find the first visible action whose label matches, including in frames."""
    for scope in page.frames:
        actions = scope.locator('button:visible, input[type="submit"]:visible')
        try:
            for index in range(await actions.count()):
                action = actions.nth(index)
                tag = await action.evaluate("e=>e.tagName.toLowerCase()")
                label = (await action.inner_text()).strip() if tag == "button" else (
                    await action.get_attribute("value") or ""
                ).strip()
                if pattern.search(label):
                    return action
        except Exception:
            continue
    return None
