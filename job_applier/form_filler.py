"""
Fills job application forms using Gemini vision API.
"""
import asyncio
import json
import logging
import re
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

import base64

import PIL.Image
import pyautogui
import openai
from playwright.async_api import Page

from agent import llm
from job_applier.documents import (
    available_documents_section,
    resolve_upload_document,
    requires_upload_confirmation,
)

logger = logging.getLogger("form_filler")

_OPTIONAL_CONSENT_SCOPE = re.compile(
    r"talent\s*pool|talentpool|recruit(?:ing|ment)\s+pool|"
    r"future (?:roles|jobs|openings|vacancies)|weitere (?:stellen|rollen)|"
    r"newsletter|marketing|job alerts|stellenangebote informieren|"
    r"recruiting[- ]?veranstaltungen|bewerberpool",
    re.I,
)
_AFFIRMATIVE_CONSENT = re.compile(
    r"^(?:yes|ja|agree|i agree|accept|ich stimme zu|zustimmen|einverstanden)$", re.I,
)


def _optional_consent_scope(context: str) -> bool:
    """Identify consent with a purpose beyond the current application."""
    return bool(_OPTIONAL_CONSENT_SCOPE.search(str(context or "")))

# Never raise the corner-of-screen failsafe exception in automated use.
pyautogui.FAILSAFE = False
# Remove the default 0.1 s inter-action pause; we manage our own delays.
pyautogui.PAUSE = 0


async def _extract_form_fields(page: Page) -> list[dict]:
    return await page.evaluate(
        """
        () => {
            const fields = [];
            const els = document.querySelectorAll(
                'input:not([type=hidden]):not([type=submit]):not([type=button]),' +
                'select, textarea'
            );
            for (const el of els) {
                const rect = el.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0) continue;
                const labelEl = el.id
                    ? document.querySelector(`label[for="${el.id}"]`)
                    : null;
                const ariaLabel = el.getAttribute('aria-label') || '';
                const placeholder = el.placeholder || '';
                fields.push({
                    tag: el.tagName.toLowerCase(),
                    type: el.type || '',
                    id: el.id || '',
                    name: el.name || '',
                    label: (labelEl ? labelEl.innerText : ariaLabel || placeholder).trim(),
                    currentValue: el.value || '',
                    options: el.tagName === 'SELECT'
                        ? Array.from(el.options).map(o => o.text.trim())
                        : [],
                });
            }
            return fields;
        }
        """
    )


def _ask_gemini_for_fills(
    fields: list[dict],
    profile: dict,
    screenshot_bytes: bytes | None,
    extra_context: str,
    api_key: str,
    model: str,
) -> dict:
    client = _make_genai_client(api_key)

    prompt = (
        "You are filling a job application form on behalf of the candidate.\n\n"
        "CANDIDATE PROFILE:\n"
        f"{json.dumps(profile, indent=2)}\n\n"
        "FORM FIELDS (DOM extracted):\n"
        f"{json.dumps(fields, indent=2)}\n\n"
        f"EXTRA CONTEXT: {extra_context}\n\n"
        "Return ONLY valid JSON (no markdown):\n"
        "{\n"
        '  "fills": [\n'
        '    {"id": "field_id_or_name", "value": "value to enter"}\n'
        "  ],\n"
        '  "missing": [\n'
        '    {"label": "field label", "reason": "why you cannot answer"}\n'
        "  ],\n"
        '  "ready_to_proceed": true\n'
        "}\n\n"
        "Skip fields that already have correct values. "
        "For selects, value must exactly match one of the options. "
        "Set ready_to_proceed to false only if required fields cannot be filled."
    )

    img_bytes: bytes | None = None
    if screenshot_bytes:
        img = PIL.Image.open(BytesIO(screenshot_bytes))
        img.thumbnail((1280, 800))
        buf = BytesIO()
        img.save(buf, format="PNG")
        img_bytes = buf.getvalue()

    raw = llm.call_vision(prompt, img_bytes, api_key, model)
    raw = re.sub(r"^```[a-z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw)
    return json.loads(raw)


async def _execute_fills(page: Page, fills: list[dict]) -> None:
    for fill in fills:
        field_id = fill.get("id", "")
        value = str(fill.get("value", ""))
        if not value:
            continue
        try:
            # Resolve locator: prefer #id, fall back to [name], then aria-label
            locator = None
            for selector in [
                f"#{field_id}" if field_id else None,
                f"[name='{field_id}']" if field_id else None,
                f"[aria-label='{field_id}']" if field_id else None,
            ]:
                if selector and await page.locator(selector).count() > 0:
                    locator = page.locator(selector).first
                    break

            if locator is None:
                continue

            tag  = await locator.evaluate("el => el.tagName.toLowerCase()")
            type_ = await locator.evaluate("el => (el.type || '').toLowerCase()")

            if tag == "select":
                try:
                    await locator.select_option(label=value)
                except Exception:
                    await locator.select_option(value=value)

            elif type_ in ("checkbox", "radio"):
                truthy = value.lower() in ("true", "yes", "1", "on")
                checked = await locator.is_checked()
                if truthy != checked:
                    await locator.click(force=True)

            else:
                # Use fill() — Playwright dispatches input/change so React state updates
                await locator.fill(value)
                # Some React apps also need a blur to commit the value
                await locator.evaluate("el => el.dispatchEvent(new Event('blur', {bubbles:true}))")

            await asyncio.sleep(0.3)
        except Exception:
            pass


async def analyze_page(
    page: Page,
    api_key: str,
    model: str,
    extra_context: str = "",
) -> dict:
    """
    Ask Gemini to classify the current page state and recommend the next action.
    Returns: {page_type, action, notes}
    """
    screenshot_bytes = await page.screenshot(type="png")
    title = await page.title()

    prompt = (
        "You are an automated job-application agent deciding what to do next.\n\n"
        f"PAGE TITLE: {title}\n"
        f"CONTEXT: {extra_context}\n\n"
        "Classify the page shown in the screenshot. Return ONLY valid JSON:\n"
        '{"page_type": "<type>", "action": "<action>", "notes": "<one sentence>"}\n\n'
        "page_type values:\n"
        "  application_form  — has job application fields to fill\n"
        "  login_required    — login form is the ONLY thing visible (no application fields)\n"
        "  account_creation  — sign-up form is the ONLY thing visible (no guest option)\n"
        "  error_page        — site unreachable, DNS error, blank page, 4xx/5xx\n"
        "  captcha           — CAPTCHA or human-verification challenge blocking the page\n"
        "  confirmation      — application submitted successfully (thank you page)\n"
        "  unknown           — none of the above\n\n"
        "action values:\n"
        "  fill_form         — fill visible application fields and advance\n"
        "  retry             — reload/refresh the page\n"
        "  ask_login         — ask the user to log in manually\n"
        "  ask_account       — ask the user whether to create an account\n"
        "  handle_captcha    — ask the user to solve the captcha\n"
        "  done              — application is complete, stop\n"
        "  skip              — cannot proceed at all\n\n"
        "Be CONSERVATIVE: classify as application_form if ANY actual form fields are visible, "
        "even if a login prompt is also present. Only use login_required / account_creation "
        "when there are literally no application fields on the page."
    )

    img = PIL.Image.open(BytesIO(screenshot_bytes))
    img.thumbnail((1280, 800))
    buf = BytesIO()
    img.save(buf, format="PNG")

    try:
        raw = llm.call_vision(prompt, buf.getvalue(), api_key, model)
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw)
        return json.loads(raw)
    except Exception as e:
        return {"page_type": "unknown", "action": "fill_form", "notes": str(e)}


def _profile_summary(profile: dict) -> str:
    keys = [
        "name", "email", "phone", "location", "nationality",
        "degree", "university", "graduation_year", "gpa",
        "skills", "languages", "work_authorization", "visa_status",
        "education_completion", "employment_types", "salary_expectation",
        "relocation_preference", "home_address", "street", "city", "zip_code",
        "country", "date_of_birth", "driver_license", "gender",
        "linkedin", "github", "experience_years",
    ]
    subset = {k: profile[k] for k in keys if k in profile and profile[k]}
    return json.dumps(subset or profile, indent=2, ensure_ascii=False)


async def gemini_act(
    page: Page,
    profile: dict,
    api_key: str,
    model: str,
    job_title: str = "",
    company: str = "",
    extra_context: str = "",
) -> dict:
    """
    Look at the current page screenshot and return the single best next action
    to advance a job application.

    Returns: {thought, action, element, value}
      action ∈ {click, type, select, scroll, upload_cv, done, ask_user}
    """
    screenshot_bytes = await page.screenshot(type="png")
    page_title = await page.title()

    prompt = (
        "You are an AI agent completing a job application inside a web browser.\n\n"
        f"CANDIDATE PROFILE:\n{_profile_summary(profile)}\n\n"
        f"GOAL: Apply for '{job_title}' at '{company}'\n"
        f"PAGE TITLE: {page_title}\n"
        + (f"USER INSTRUCTION: {extra_context}\n" if extra_context else "")
        + "\n"
        "Study the screenshot carefully. Choose the ONE best next action to move the "
        "application forward.\n\n"
        "Reply with ONLY valid JSON — no markdown, no text outside the JSON object:\n"
        "{\n"
        '  "thought": "what I see and why I choose this action",\n'
        '  "action": "click|type|select|scroll|upload_cv|done|ask_user",\n'
        '  "element": "exact visible text, label, or placeholder of the target element",\n'
        '  "value": "text to type or option to select (leave empty for click/scroll)"\n'
        "}\n\n"
        "Action guide:\n"
        "  click      — press a button, link, checkbox, or radio option identified by its visible text\n"
        "  type       — enter text into an input/textarea (identify by its label or placeholder)\n"
        "  select     — pick an option from a <select> dropdown (identify by label)\n"
        "  scroll     — scroll the page down to reveal more content\n"
        "  upload_cv  — a file-upload input for a CV/resume is visible\n"
        "  done       — a success/confirmation message is on screen\n"
        "  ask_user   — you have tried everything and truly cannot proceed\n\n"
        "Rules:\n"
        "- If you see ANY 'Apply', 'Apply Now', 'Submit', 'Next', 'Continue', 'Review' button → click it\n"
        "- Fill required fields one at a time before advancing\n"
        "- Prefer action 'scroll' when content may be cut off at the bottom\n"
        "- Never choose 'ask_user' unless at least 3 prior actions failed to change anything\n"
        "- YES/NO radio-style buttons: handle ONE question per step. For the element field,\n"
        "  write the ANSWER TEXT ONLY, e.g. element='Yes' and value='' — do NOT include the question.\n"
        "  Pick the FIRST unanswered question's Yes or No button.\n"
        "- INFER answers from the candidate profile whenever possible; never ask for info that can be deduced:\n"
        "  • Language levels (CEFR): A1/A2→'Basic'/'Elementary', B1→'Conversational'/'Intermediate',\n"
        "    B2→'Upper Intermediate'/'Advanced', C1→'Professional'/'Full Professional', C2/Native→'Native'/'Bilingual'\n"
        "  • If the form asks about a language NOT listed in the profile → pick 'None'/'Not applicable'/'No'\n"
        "  • Work authorization: use only the confirmed profile's status, country, and conditions. Answer Yes only when the job location and work pattern fit; otherwise treat the answer as unknown.\n"
        "  • Education level: map degree names to the closest option (Bachelor→\"Bachelor's\", Master→\"Master's\")\n"
        "  • Notice period / start date: do not assume; ask the user or leave unanswered.\n"
        "  • Years of experience: calculate from profile work history; pick the closest range option\n"
        "  • Yes/No skill questions: 'Yes' if the skill IS in the profile, 'No' if it is NOT\n"
        "  • Salary/compensation: use only the confirmed profile's stated amount, currency, gross/net basis, and period. Do not invent amounts or convert between gross, net, monthly, annual, or hourly values.\n"
        "  • Dropdown options: choose only an answer supported by the profile. If required information is missing, return ask_user.\n"
        "\n"
        "FORM FOCUS — you are completing a job application; stay on task:\n"
        "- NEVER click links, navigation menus, videos, images, banners, social-media buttons, "
        "or company logos. Company logos (typically top-left of the page) redirect to the home "
        "page and will abandon the application — treat every logo/image as unclickable.\n"
        "- ONLY interact with: form inputs, checkboxes, dropdowns, file-upload buttons, and\n"
        "  form navigation buttons (Next / Continue / Review / Submit / Send application).\n"
        "- Answer only from the CV, confirmed profile, or explicit user instructions. Leave optional unknown questions blank. If an unknown field is required, return ask_user.\n"
        "  • 'How did you hear about us?' / 'Where did you find this role?' → use USER PROFILE job_source; never default to LinkedIn.\n"
        "  • 'Why do you want to work here?' / 'Cover letter' / 'Motivation letter' / 'Why us?' →\n"
        "    use the pre-written cover letter if available; if cover-letter writing is disabled or no compliant letter exists, return ask_user and do not improvise a cover letter\n"
        "  • 'Tell us about yourself' / 'Brief introduction' / 'About you' →\n"
        "    2–3 factual sentences from the candidate profile\n"
        "  • 'Earliest start date?' / 'Available from?' / 'Notice period?' → ask the user; do not assume a date or period\n"
        "  • Consent for this application only → proceed when required to submit. Optional consent for other roles, marketing, or broader data use → decline. If a talent-pool choice is required, choose its explicit No/decline option. Never select ‘I agree’ to future-role contact, a recruiting pool, or marketing. If a control accepts terms of service, a contract, waiver, or legal declaration, return ask_user and do not accept it.\n"
        "  • Gender: use only an explicit confirmed-profile value. Ethnicity/disability: leave optional fields unanswered; if mandatory, choose 'Prefer not to say' when offered, otherwise return ask_user. Never guess a yes/no answer.\n"
        "  • Do not invent a personal fact or guess a required answer. Ask the user only when a required field needs missing information.\n"
        "\n"
        "ACCOUNT ACCESS — if a sign-in or registration gate blocks the application:\n"
        "- Use saved credentials provided in USER INSTRUCTION under [SAVED ACCOUNT CREDENTIALS].\n"
        "- If credentials are present, sign in or register with them and the profile name.\n"
        "- If no saved credentials are present, return one account_required action. Do not submit registration.\n"
        "- Do not generate a password or guess an email address.\n"
        "- After submitting, if a 'check your email' / 'verify your email' / 'verify your email address' page appears →\n"
        "  action='ask_user' with thought explaining that email verification is required and you are waiting.\n"
        "  Do NOT keep scrolling on a verification page — use ask_user exactly once so the system can handle it.\n"
    )

    img = PIL.Image.open(BytesIO(screenshot_bytes))
    img.thumbnail((1280, 800))
    buf = BytesIO()
    img.save(buf, format="PNG")

    try:
        raw = llm.call_vision(prompt, buf.getvalue(), api_key, model)
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw)
        return json.loads(raw)
    except Exception as e:
        return {"thought": str(e), "action": "scroll", "element": "", "value": ""}


async def gemini_plan(
    page: Page,
    profile: dict,
    api_key: str,
    model: str,
    job_title: str = "",
    company: str = "",
    extra_context: str = "",
    email_reader=None,
    notify_fn=None,
    documents_dir=None,
    step_memory: "list[dict] | None" = None,
) -> tuple[str, list[dict]]:
    """
    One screenshot → one Gemini call → a full batch of actions covering every
    visible field on the current step plus the navigation button.

    Returns (thought, actions) where each action is:
      {action, element, value, navigates}
      navigates=True  → execute this action, then stop and re-screenshot.

    When email_reader is provided, Gemini can invoke read_email_for_code() as a
    tool call; the agent polls the inbox and feeds the result back in a second turn.
    """
    screenshot_bytes = await page.screenshot(type="png")
    page_title = await page.title()

    # Extract dropdown options from the DOM to give Gemini exact option text
    _dropdown_opts: dict = {}
    try:
        _dropdown_opts = await page.evaluate(_DROPDOWN_OPTIONS_JS)
    except Exception:
        pass

    # Build optional sections injected into the prompt
    _cover_letter_section = ""
    if profile.get("cover_letter"):
        _cover_letter_section = (
            "\nPRE-WRITTEN COVER LETTER — use this verbatim for any motivation / "
            "cover letter / 'why do you want to work here' text field:\n"
            + profile["cover_letter"][:2000] + "\n"
        )

    _documents_root = documents_dir or Path(__file__).resolve().parents[1] / "application_documents"
    _docs_section = available_documents_section(
        _documents_root, profile.get("cover_letter_file", "")
    )

    # Build step-memory section — actions already done on this page
    _memory_section = ""
    if step_memory:
        _lines = []
        for _m in step_memory[-25:]:
            _a, _e, _v = _m.get("action", ""), _m.get("element", ""), _m.get("value", "")
            _lines.append(f"  • {_a} '{_e}'" + (f" → {_v!r}" if _v else ""))
        _memory_section = (
            "\nACTIONS ALREADY COMPLETED ON THIS PAGE (do not repeat these):\n"
            + "\n".join(_lines) + "\n"
        )

    # Build dropdown options section — exact option text extracted from the DOM
    _dropdowns_section = ""
    if _dropdown_opts:
        _opt_lines = []
        for _lbl, _opts in list(_dropdown_opts.items())[:25]:
            _opt_lines.append(f"  • {_lbl}: {' | '.join(_opts[:40])}")
        _dropdowns_section = (
            "\nDROPDOWN OPTIONS EXTRACTED FROM THIS PAGE (use exact text when selecting):\n"
            + "\n".join(_opt_lines) + "\n"
        )

    prompt = (
        "You are an AI agent completing a job application inside a web browser.\n\n"
        f"CANDIDATE PROFILE:\n{_profile_summary(profile)}\n"
        + (
            "No compliant pre-written cover letter is available, or cover-letter alteration is off. "
            "Do not write or upload one. "
            "If the form requires one, return one ask_user action.\n"
            if profile.get("cover_letter_disabled") else ""
        )
        + _cover_letter_section
        + "\n"
        f"GOAL: Apply for '{job_title}' at '{company}'\n"
        f"PAGE TITLE: {page_title}\n"
        + (f"USER INSTRUCTION: {extra_context}\n" if extra_context else "")
        + _memory_section
        + _dropdowns_section
        + "\n"
        + _docs_section
        + "\n"
        "Study the screenshot. Return a BATCH of ALL actions needed to fill every "
        "visible field on this step and advance to the next step.\n\n"
        "Reply with ONLY valid JSON — no markdown:\n"
        "{\n"
        '  "thought": "brief description of what is on screen and your plan",\n'
        '  "actions": [\n'
        '    {"action": "type|select|click|upload_cv|upload_file|scroll|go_back|account_required|done|ask_user",\n'
        '     "element": "exact visible label, placeholder, or button text",\n'
        '     "value": "text to type, option to select, or filename to upload — empty for click/scroll",\n'
        '     "navigates": false}\n'
        "  ]\n"
        "}\n\n"
        "Batching rules:\n"
        "  • Include ALL visible unfilled fields — do not stop at the first one.\n"
        "  • End with the navigation button (Next/Continue/Submit/Send) marked "
        '"navigates": true — only if every required field above it is filled.\n'
        "  • Skip fields that already show a correct value.\n"
        "  • If only scrolling is needed → single scroll action (navigates: false).\n"
        "  • If you are clearly on the WRONG page (company homepage, job listing overview,\n"
        "    social media, unrelated content) and need to return to the application form →\n"
        "    single: go_back (navigates: true).\n"
        "  • Confirmation/success page visible → single: done.\n"
        "  • Completely stuck → single: ask_user.\n"
        "  • If account creation or sign-in is mandatory to continue and there is no saved account credential context, return one account_required action. Do not start registration or ask for credentials in free text.\n"
        "  • Maximum 15 actions.\n"
        "  • PRE-FILLED FORMS: if all required fields are filled AND no red error "
        "messages are visible, look for ANY way to advance — Next, Continue, Review, "
        "Submit, Send, Weiter, Fortfahren, Senden — even if you must scroll to find "
        "the button (navigates: true). Never get stuck on an already-complete step.\n"
        "  • VALIDATION ERRORS: if red text, red borders, or error messages appear "
        "next to fields (e.g. 'Required', 'This field is required', 'Pflichtfeld', "
        "'Bitte füllen Sie dieses Feld aus', 'Dieses Feld ist erforderlich'), "
        "the form rejected the submission. You MUST:\n"
        "    1. Scroll through the entire form from top to bottom.\n"
        "    2. Fill EVERY field that has a red error indicator — do not skip any.\n"
        "    3. Only add the submit/next button as the LAST action once all red "
        "errors are resolved. Do NOT submit while red errors are still visible.\n\n"
        "Use only facts supported by the CV, confirmed profile, or explicit user instructions.\n"
        "  • Fields marked with * (asterisk) are MANDATORY. Fill them only when the value is supported. Ask the user if a required value is unknown. Leave optional unknown fields blank.\n"
        "  • DROPDOWN FIELDS — use action 'select' (not 'type') when the field shows:\n"
        "    - a ▼ downward arrow or chevron on its right edge\n"
        "    - placeholder text containing 'Select', 'Choose', 'Please select',\n"
        "      'Select option', 'Auswählen', 'Bitte wählen', or similar\n"
        "    - role='combobox' / role='listbox', or a visible list of pre-set options\n"
        "    - any field listed in DROPDOWN OPTIONS EXTRACTED FROM THIS PAGE above\n"
        "    HOW TO SELECT: type the EXACT option text into the field and press Enter.\n"
        "    CRITICAL — copy the option text VERBATIM from DROPDOWN OPTIONS above:\n"
        "      • Phone/country-code fields list codes like '+49' or '49 Germany' — use\n"
        "        that exact string, NEVER a plain country name like 'Germany' alone.\n"
        "      • If the list shows '+49 Germany', type '+49 Germany', not 'Germany'.\n"
        "      • Preserve symbols, spaces, and parentheses exactly as shown.\n"
        "    If no available option matches a supported fact and the field is required, return ask_user.\n"
        "  • CEFR: A1/A2→Basic, B1→Conversational, B2→Advanced, C1→Professional, "
        "C2/Native→Native/Bilingual\n"
        "  • Work authorisation → use only the confirmed profile's country and conditions; otherwise treat as unknown\n"
        "  • Bachelor→\"Bachelor's\", Master→\"Master's\"\n"
        "  • Notice period → ask the user or leave unanswered\n"
        "  • Dropdown → pick the closest semantic match\n"
        "  • Yes/No booleans → answer from profile facts\n"
        "  • Salary → use only the confirmed profile's amount, currency, gross/net basis, and period; do not invent or convert values\n"
        "  • Email fields → prefer the confirmed application email; if a form rejects it, use the confirmed base email. Use a saved site-specific account email only when the site requires that existing account.\n\n"
        "FILE UPLOADS — match document type to action:\n"
        "  • CV / Resume / Lebenslauf field → upload_cv (no value needed)\n"
        "  • Transcript / degree proof / named certificate field → select only the "
        "matching file listed in AVAILABLE APPLICATION DOCUMENTS. Never substitute the combined "
        "Certificates.pdf for a specifically named document.\n"
        "  • Generic 'Other document' field → leave unused unless the form explicitly asks for "
        "supporting certificates relevant to this role. Do not attach documents just because they are available.\n"
        "  • Upload a relevant supporting document only when the form explicitly requests that document type.\n"
        "  • Upload the residence permit only when the form explicitly requests ID or residence-permit proof; do not ask for confirmation in that case.\n"
        "  • Cover letter / Anschreiben upload field → upload_file with value=cover letter filename.\n"
        "  • Do NOT upload the CV into a certificate/other-document slot.\n"
        "  • ALREADY UPLOADED: if an upload field already shows a filename, a file icon, "
        "a thumbnail, or a 'Remove' / 'Delete' / '×' button next to it, a file is already "
        "there — skip that upload action entirely, do not upload again.\n\n"
        "FORM FOCUS — stay on task:\n"
        "  • Never click links, videos, nav menus, banners, social buttons, or company logos.\n"
        "    Company logos (usually top-left of the page or form) redirect to the home page — "
        "clicking them will abandon the application. Treat any image/logo as unclickable.\n"
        "  • FOREGROUND FIRST: always interact with whatever is in the foreground — modals, "
        "dialogs, drawers, and overlays take full priority. Never click the dimmed / "
        "greyed-out background page while a modal is open, UNLESS you need to dismiss it. "
        "If dismissing the background IS necessary, make that the single action in the "
        "batch (navigates: true) so the page can settle before the next step.\n"
        "  • Open-ended questions must get a complete answer:\n"
        "    - 'How did you hear about us?' → 'LinkedIn'\n"
        "    - 'Why do you want to work here?' / cover letter / motivation → use the "
        "PRE-WRITTEN COVER LETTER above if available; if cover-letter writing is disabled or no compliant letter exists, return ask_user and do not improvise\n"
        "    - 'Tell us about yourself' → 2–3 sentences from the candidate profile\n"
        "    - Diversity/demographic questions → 'Prefer not to say'\n"
        "    - Required non-contractual privacy/data-consent checkboxes for this application → select. A required talent-pool choice is not consent to accept: choose ‘No’ or ‘I do not agree’. Decline all optional future-role contact, recruiting-pool, newsletter, and marketing consent. If a control accepts terms of service, a contract, waiver, or legal declaration, return ask_user and do not select it or submit.\n\n"
        "ACCOUNT ACCESS — if sign-in or registration blocks the application:\n"
        "  • Check USER INSTRUCTION for saved account credentials for this site.\n"
        "  • If credentials are available, use __SAVED_ACCOUNT_EMAIL__ or __SAVED_ACCOUNT_PASSWORD__ as the exact value for the matching field. Never return or expose the credential itself.\n"
        "  • If the page requires registration and offers no guest path, use the saved email/password placeholders and candidate-profile name to register.\n"
        "  • If no saved credentials are present, return a single account_required action with the page/domain in element. Do not fill or submit registration fields. The system will mark the Sheet row and notify the user with the job URL.\n"
        "  • Never generate a password or invent an email address.\n"
        + "\n"
        "INVALID SAVED CREDENTIALS — if the site rejects a saved password or email:\n"
        "  • Return one account_required action describing the login error.\n"
        "  • Do not start a password reset or change the account password. The user can update the saved credentials.\n\n"
        + (
            "EMAIL VERIFICATION / PASSWORD RESET TOOL — read_email_for_code() is available:\n"
            "  • CALL IT ONLY when the page is already WAITING for a code or confirming an email\n"
            "    was sent — i.e. a passcode/OTP input field is visible, or the page says\n"
            "    'check your email', 'reset link sent', 'we emailed you', or similar.\n"
            "  • Do NOT call it on the email-entry/request page (before submitting).\n"
            "  • Do NOT return ask_user, go_back, or scroll after calling it — the system\n"
            "    handles navigation to the link / code entry automatically.\n"
            if email_reader else
            "  • If a 'verify your email address' or 'check your email' page appears → single: ask_user.\n"
            "  • Do NOT go_back on a password-reset confirmation page — use ask_user so the\n"
            "    user can handle the verification manually.\n"
        )
    )

    img = PIL.Image.open(BytesIO(screenshot_bytes))
    img.thumbnail((1280, 800))
    buf = BytesIO()
    img.save(buf, format="PNG")
    img_bytes = buf.getvalue()

    # Build tools list (OpenAI format)
    _tools_list: list[dict] = []
    if email_reader:
        _tools_list.append({
            "type": "function",
            "function": {
                "name": "read_email_for_code",
                "description": (
                    "Reads the candidate's email inbox (including spam) to retrieve "
                    "a verification code, verification link, or password-reset link "
                    "that was just sent by the site. "
                    "Returns {code, link} — one or both may be set."
                ),
                "parameters": {"type": "object", "properties": {}},
            },
        })

    try:
        _loop = asyncio.get_running_loop()
        _b64_img = base64.b64encode(img_bytes).decode()
        _content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_b64_img}"}},
        ]
        _messages = [{"role": "user", "content": _content}]
        _call_kwargs: dict = dict(model=model, messages=_messages)
        if _tools_list:
            _call_kwargs["tools"] = _tools_list
            _call_kwargs["tool_choice"] = "auto"

        _ai_client = llm.make_client(api_key)

        try:
            response = await _loop.run_in_executor(
                None, lambda: _ai_client.chat.completions.create(**_call_kwargs)
            )
        except openai.BadRequestError:
            _text_kwargs: dict = dict(model=model, messages=[{"role": "user", "content": prompt}])
            if _tools_list:
                _text_kwargs["tools"] = _tools_list
                _text_kwargs["tool_choice"] = "auto"
            response = await _loop.run_in_executor(
                None, lambda: _ai_client.chat.completions.create(**_text_kwargs)
            )

        _resp_msg = response.choices[0].message

        # ── Handle tool calls (read_email_for_code) ──────────────────────────
        if _tools_list and _resp_msg.tool_calls:
            fc = _resp_msg.tool_calls[0]

            if fc.function.name == "read_email_for_code" and email_reader:
                logger.info("gemini_plan: AI invoked read_email_for_code — polling inbox")

                code, link = await _loop.run_in_executor(
                    None, email_reader.poll_for_code_or_link
                )
                logger.info("gemini_plan: inbox result  code_found=%s  link_found=%s", bool(code), bool(link))

                if not code and not link:
                    if notify_fn:
                        await notify_fn("⚠️ Inbox returned nothing after 5 min — asking user.")
                    return (
                        "Email verification required but inbox returned no code/link",
                        [{"action": "ask_user", "element": "email verification code",
                          "value": "", "navigates": False}],
                    )

                if link:
                    logger.info("gemini_plan: verification link retrieved; navigating locally")
                    try:
                        await page.goto(link, wait_until="domcontentloaded")
                        return ("Email verification link followed locally", [])
                    except Exception:
                        logger.exception("Could not follow the email verification link")
                        return (
                            "Email verification link could not be opened",
                            [{"action": "ask_user", "element": "email verification link", "value": "", "navigates": False}],
                        )
                if code:
                    logger.info("gemini_plan: verification code retrieved and will be entered locally")
                    return (
                        "Verification code retrieved; entering it locally",
                        [
                            {"action": "type", "element": "verification code", "value": code, "navigates": False},
                            {"action": "click", "element": "Submit", "value": "", "navigates": True},
                        ],
                    )

            # Continuation for unrecognised tool calls
            _tc_dict = {
                "id": fc.id,
                "type": "function",
                "function": {"name": fc.function.name, "arguments": fc.function.arguments},
            }
            _cont_messages = _messages + [
                {"role": "assistant", "content": None, "tool_calls": [_tc_dict]},
                {"role": "tool", "tool_call_id": fc.id, "content": "{}"},
            ]
            response = await _loop.run_in_executor(
                None,
                lambda: _ai_client.chat.completions.create(model=model, messages=_cont_messages),
            )
            _resp_msg = response.choices[0].message

        raw = (_resp_msg.content or "").strip()
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw)
        data = json.loads(raw)
        thought  = data.get("thought", "")
        actions  = data.get("actions", [])
        if not isinstance(actions, list) or not actions:
            actions = [{"action": "scroll", "element": "", "value": "", "navigates": False}]
        return thought, actions
    except Exception as exc:
        return str(exc), [{"action": "scroll", "element": "", "value": "", "navigates": False}]


def _norm(s: str) -> str:
    """Normalize a label string for fuzzy matching (Python side)."""
    import re as _re
    return _re.sub(r"[\s*†‡•:()\[\]]+", " ", s).strip().lower()


_SET_VALUE_JS = """
([selector, val]) => {
    // Normalize: collapse whitespace, strip required-field markers (*†‡•:) from both sides
    const norm = s => s.replace(/[\\s*†‡•:()\\[\\]]+/g, ' ').trim().toLowerCase();
    const lc = norm(selector);

    let el = null;

    // 1. Match by <label> text
    for (const labelEl of document.querySelectorAll('label')) {
        const labelText = norm(labelEl.innerText || '');
        if (labelText.includes(lc) || lc.includes(labelText.substring(0, lc.length))) {
            el = document.getElementById(labelEl.htmlFor)
                || labelEl.querySelector('input,textarea,select')
                || labelEl.closest('.form-group,.field,.form-item,.input-group,.form-row')
                   ?.querySelector('input:not([type=hidden]),textarea,select');
            if (el && el.type !== 'hidden') break;
            el = null;
        }
    }

    // 2. Fallback: aria-label / placeholder / name / id
    if (!el) {
        for (const inp of document.querySelectorAll(
                'input:not([type=hidden]),textarea,select')) {
            const aria = norm(inp.getAttribute('aria-label') || '');
            const ph   = norm(inp.placeholder || '');
            const nm   = norm(inp.name  || '');
            const id   = norm(inp.id    || '');
            if (aria.includes(lc) || ph.includes(lc) ||
                nm.includes(lc)   || id.includes(lc)) {
                el = inp; break;
            }
        }
    }

    if (!el) return false;

    if (el.tagName === 'SELECT') {
        const lv = val.toLowerCase();
        for (const opt of el.options) {
            if (opt.text.toLowerCase().includes(lv)) {
                el.value = opt.value;
                el.dispatchEvent(new Event('change', {bubbles:true}));
                return true;
            }
        }
        return false;
    }

    // React-compatible value setter
    const proto = Object.getPrototypeOf(el);
    const desc  = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(el, val); else el.value = val;
    el.dispatchEvent(new Event('input',  {bubbles:true}));
    el.dispatchEvent(new Event('change', {bubbles:true}));
    el.dispatchEvent(new Event('blur',   {bubbles:true}));
    return true;
}
"""

_CLICK_JS = """
(desc) => {
    const norm = s => s.toLowerCase().replace(/\\s+/g, ' ').trim();
    const t = norm(desc);

    // Cast a wide net: standard clickables + custom dropdown options (li, [role=option], etc.)
    const selectors = [
        'button', 'a',
        'input[type="submit"]', 'input[type="button"]',
        '[role="button"]', '[role="option"]', '[role="menuitem"]', '[role="listitem"]',
        'li', 'div[data-test-text-selectable-option__selectable]',
        '[class*="dropdown__item"]', '[class*="select__option"]',
        '[class*="option"]', '[class*="item"]',
        'label', 'span[tabindex]',
    ];
    const candidates = [...document.querySelectorAll(selectors.join(','))];

    // Exact match first
    for (const el of candidates) {
        const text = norm(el.innerText || el.value || el.getAttribute('aria-label') || '');
        if (text === t) { el.click(); return true; }
    }
    // Starts-with match (handles "English (Fluent)" matching "english")
    for (const el of candidates) {
        const text = norm(el.innerText || el.value || el.getAttribute('aria-label') || '');
        if (text.startsWith(t) || t.startsWith(text.substring(0, Math.max(t.length - 3, 4)))) {
            el.click(); return true;
        }
    }
    // Contains match as last resort
    for (const el of candidates) {
        const text = norm(el.innerText || el.value || el.getAttribute('aria-label') || '');
        if (text.includes(t) && text.length < t.length * 3) {
            el.click(); return true;
        }
    }
    return false;
}
"""


# Finds any visible element by its label/text and returns its viewport bounding box.
# Searches clickable elements (buttons, links, options) AND form fields (by label/aria/placeholder).
_FIND_ELEMENT_JS = """
(desc) => {
    const norm  = s => s.toLowerCase().replace(/\\s+/g, ' ').trim();
    const normF = s => s.replace(/[\\s*†‡•:()\\[\\]]+/g, ' ').trim().toLowerCase();
    const t  = norm(desc);
    const tf = normF(desc);

    const bbox = (el) => {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < window.innerHeight
                && r.right > 0 && r.left < window.innerWidth)
            return {x: r.left, y: r.top, w: r.width, h: r.height};
        return null;
    };

    // Get bbox of element OR its nearest visible ancestor (handles hidden radio/checkbox inputs)
    const bboxOrParent = (el) => {
        let b = bbox(el);
        if (b) return b;
        if (el.id) {
            const lbl = document.querySelector('label[for="' + el.id + '"]');
            if (lbl) { b = bbox(lbl); if (b) return b; }
        }
        let p = el.parentElement;
        for (let i = 0; i < 5 && p; i++, p = p.parentElement) {
            b = bbox(p);
            if (b && p.getBoundingClientRect().width < 500) return b;
        }
        return null;
    };

    // 1. Form fields — by <label> text
    for (const lbl of document.querySelectorAll('label')) {
        if (normF(lbl.innerText || '').includes(tf)) {
            const el = document.getElementById(lbl.htmlFor)
                || lbl.querySelector('input,textarea,select');
            if (el) { const b = bboxOrParent(el); if (b) return b; }
        }
    }

    // 2. Clickable elements — exact → starts-with → contains
    const sels = 'button,a,[role="button"],[role="option"],[role="menuitem"],[role="listitem"],' +
        '[role="radio"],[role="checkbox"],li,input[type="submit"],input[type="button"],' +
        '[class*="dropdown__item"],[class*="select__option"],[class*="option"],[class*="item"],' +
        'label,span[tabindex],div[data-test-text-selectable-option__selectable]';
    const cands = [...document.querySelectorAll(sels)];

    for (const pass of [
        el => norm(el.innerText||el.value||el.getAttribute('aria-label')||'') === t,
        el => { const tx = norm(el.innerText||el.value||el.getAttribute('aria-label')||'');
                return tx.startsWith(t) || t.startsWith(tx.substring(0, Math.max(t.length-3, 4))); },
        el => { const tx = norm(el.innerText||el.value||el.getAttribute('aria-label')||'');
                return tx.includes(t) && tx.length < t.length * 3; },
    ]) {
        for (const el of cands) { if (pass(el)) { const b = bboxOrParent(el); if (b) return b; } }
    }

    // 3. Form fields — by aria-label / placeholder / name / id
    for (const inp of document.querySelectorAll('input:not([type=hidden]),textarea,select')) {
        const aria = normF(inp.getAttribute('aria-label')||'');
        const ph   = normF(inp.placeholder||'');
        const nm   = normF(inp.name||'');
        const id   = normF(inp.id||'');
        if (aria.includes(tf)||ph.includes(tf)||nm.includes(tf)||id.includes(tf)) {
            const b = bboxOrParent(inp); if (b) return b;
        }
    }
    return null;
}
"""

# Extracts all dropdown/select options visible or linked in the DOM.
# Returns {label: [option, ...]} for native <select> elements and ARIA comboboxes.
_DROPDOWN_OPTIONS_JS = """
() => {
    const norm = s => s.replace(/[\\s*†‡•:()\\[\\]]+/g, ' ').trim();
    const result = {};

    // 1. Native <select> elements
    for (const sel of document.querySelectorAll('select')) {
        const r = sel.getBoundingClientRect();
        if (!r.width && !r.height) continue;
        const labelEl = sel.id ? document.querySelector('label[for="' + sel.id + '"]') : null;
        const label = norm(labelEl ? (labelEl.innerText || '') :
            (sel.getAttribute('aria-label') || sel.name || sel.id || ''));
        if (!label) continue;
        const opts = Array.from(sel.options)
            .map(o => o.text.trim()).filter(t => t && t.toLowerCase() !== 'select' &&
                t.toLowerCase() !== 'please select' && t !== '-');
        if (opts.length) result[label] = opts;
    }

    // 2. Custom comboboxes — options via aria-controls / aria-owns, or nearby listbox
    for (const cb of document.querySelectorAll('[role="combobox"]')) {
        const r = cb.getBoundingClientRect();
        if (!r.width || !r.height) continue;
        const labelledById = cb.getAttribute('aria-labelledby');
        const labelledByEl = labelledById ? document.getElementById(labelledById) : null;
        const forLabelEl = cb.id ? document.querySelector('label[for="' + cb.id + '"]') : null;
        const label = norm(labelledByEl ? (labelledByEl.innerText || '') :
            (forLabelEl ? (forLabelEl.innerText || '') :
            (cb.getAttribute('aria-label') || cb.placeholder || '')));
        if (!label) continue;
        const listboxId = cb.getAttribute('aria-controls') || cb.getAttribute('aria-owns');
        const listbox = listboxId ? document.getElementById(listboxId)
            : cb.closest('[role="group"],[class*="field"],[class*="form"]')
              ?.querySelector('[role="listbox"]');
        if (!listbox) continue;
        const opts = [...listbox.querySelectorAll('[role="option"]')]
            .map(o => (o.innerText || o.textContent || '').trim()).filter(Boolean);
        if (opts.length) result[label] = opts;
    }

    // 3. Any currently-open listbox (catches dynamically rendered dropdowns)
    for (const lb of document.querySelectorAll('[role="listbox"]')) {
        const r = lb.getBoundingClientRect();
        if (r.width < 20 || r.height < 10 || r.top < 0 || r.bottom > window.innerHeight + 100)
            continue;
        const labelledById = lb.getAttribute('aria-labelledby');
        const labelEl = labelledById ? document.getElementById(labelledById) : null;
        const label = norm(labelEl ? (labelEl.innerText || '') :
            (lb.getAttribute('aria-label') || lb.id || 'open dropdown'));
        const opts = [...lb.querySelectorAll('[role="option"]')]
            .map(o => (o.innerText || o.textContent || '').trim()).filter(Boolean);
        if (opts.length && !result[label]) result[label] = opts;
    }

    return result;
}
"""

# Fallback dial-code alternatives for country-code dropdowns.
# Used when Gemini picks a country name but the options only show the numeric code.
_COUNTRY_DIAL_CODES: dict[str, list[str]] = {
    "germany": ["+49", "49", "de", "deutschland"],
    "egypt": ["+20", "20", "eg"],
    "united states": ["+1", "1", "us", "usa"],
    "united kingdom": ["+44", "44", "gb", "uk"],
    "france": ["+33", "33", "fr"],
    "austria": ["+43", "43", "at"],
    "switzerland": ["+41", "41", "ch"],
    "netherlands": ["+31", "31", "nl"],
    "poland": ["+48", "48", "pl"],
    "sweden": ["+46", "46", "se"],
    "norway": ["+47", "47", "no"],
    "denmark": ["+45", "45", "dk"],
    "finland": ["+358", "358", "fi"],
    "belgium": ["+32", "32", "be"],
    "italy": ["+39", "39", "it"],
    "spain": ["+34", "34", "es"],
    "portugal": ["+351", "351", "pt"],
    "czech republic": ["+420", "420", "cz"],
    "hungary": ["+36", "36", "hu"],
    "romania": ["+40", "40", "ro"],
    "turkey": ["+90", "90", "tr"],
    "india": ["+91", "91", "in"],
    "china": ["+86", "86", "cn"],
    "japan": ["+81", "81", "jp"],
    "south korea": ["+82", "82", "kr"],
    "australia": ["+61", "61", "au"],
    "canada": ["+1", "1", "ca"],
    "brazil": ["+55", "55", "br"],
    "mexico": ["+52", "52", "mx"],
    "singapore": ["+65", "65", "sg"],
    "israel": ["+972", "972", "il"],
    "uae": ["+971", "971", "ae"],
    "saudi arabia": ["+966", "966", "sa"],
    "south africa": ["+27", "27", "za"],
    "russia": ["+7", "7", "ru"],
    "ukraine": ["+380", "380", "ua"],
    "greece": ["+30", "30", "gr"],
    "bulgaria": ["+359", "359", "bg"],
}

# True when any custom dropdown/listbox is currently open on screen.
_DROPDOWN_OPEN_JS = """() => {
    for (const el of document.querySelectorAll(
        '[role="listbox"],[role="menu"],' +
        '[class*="dropdown__list"],[class*="select__menu"],' +
        '[class*="select-dropdown"],[class*="option-list"],' +
        '[class*="combobox__options"],[class*="autocomplete__list"]'
    )) {
        const r = el.getBoundingClientRect();
        if (r.width > 10 && r.height > 10 &&
            r.top >= -50 && r.bottom <= window.innerHeight + 300)
            return true;
    }
    return false;
}"""

# JS to locate the scroll target: topmost visible modal/dialog, or viewport centre.
_SCROLL_TARGET_JS = """
() => {
    const sel = '[role="dialog"],[role="alertdialog"],.modal,[class*="modal"],[class*="dialog"],' +
        '[class*="overlay"],.jobs-easy-apply-modal,[class*="popup"],[class*="drawer"]';
    for (const el of document.querySelectorAll(sel)) {
        const r = el.getBoundingClientRect();
        if (r.width > 100 && r.height > 100 && r.top >= 0 && r.bottom <= window.innerHeight)
            return {x: r.left + r.width / 2, y: r.top + r.height / 2};
    }
    return {x: window.innerWidth / 2, y: window.innerHeight / 2};
}
"""


async def _get_screen_offset(page: Page) -> tuple[int, int]:
    """
    Return (offset_x, offset_y) in OS logical pixels so that:
        screen_x = offset_x + viewport_x
        screen_y = offset_y + viewport_y
    Works on Windows/Mac/Linux with any DPI because Chrome's screenX/Y and
    PyAutoGUI both operate in logical (CSS) pixels.
    """
    info = await page.evaluate("""() => ({
        ox: window.screenX + Math.round((window.outerWidth  - window.innerWidth)  / 2),
        oy: window.screenY + (window.outerHeight - window.innerHeight)
    })""")
    return int(info["ox"]), int(info["oy"])


_SUBMIT_ELEMENT_HINTS = frozenset({
    "submit", "apply", "send application", "complete application",
    "send", "senden", "bewerben", "bewerb", "einreich", "absend",
    "jetzt bewerben", "bewerbung abschicken", "submit application",
    "submit my application", "apply now",
})


def is_submit_action(action: dict) -> bool:
    """True when the action is a navigating click on a submit-type element."""
    if not action.get("navigates"):
        return False
    if action.get("action", "").lower() != "click":
        return False
    el = action.get("element", "").lower()
    return any(h in el for h in _SUBMIT_ELEMENT_HINTS)


async def verify_submission(
    page: Page,
    api_key: str,
    model: str,
    job_title: str = "",
    company: str = "",
) -> bool:
    """
    Ask Gemini whether the current page is a confirmed submission or still a form
    in progress.  Returns True only when the AI is confident the application was sent.
    """
    try:
        screenshot_bytes = await page.screenshot(type="png")
        img = PIL.Image.open(BytesIO(screenshot_bytes))
        img.thumbnail((1280, 800))
        buf = BytesIO()
        img.save(buf, format="PNG")

        prompt = (
            f"You are verifying whether the job application for '{job_title}' at '{company}' "
            "has been successfully submitted.\n\n"
            "Study the screenshot. Respond with ONLY one of these two tokens:\n"
            "  SUBMITTED — the page clearly confirms the application was received "
            "(e.g. 'Thank you', 'Application received', 'You applied', "
            "'Bewerbung gesendet', a green success banner or checkmark, etc.)\n"
            "  INCOMPLETE — the form is still being filled out, there are remaining "
            "fields, a review step not yet confirmed, validation errors are shown, "
            "or you are not certain\n\n"
            "Reply with ONLY 'SUBMITTED' or 'INCOMPLETE' — nothing else."
        )
        verdict = await asyncio.get_running_loop().run_in_executor(
            None, lambda: llm.call_vision(prompt, buf.getvalue(), api_key, model)
        )
        return verdict.strip().upper().startswith("SUBMITTED")
    except Exception as exc:
        logger.warning("verify_submission failed: %s", exc)
        return False


async def diligent_review(
    page: Page,
    profile: dict,
    api_key: str,
    model: str,
    job_title: str = "",
    company: str = "",
    cv_path: str = "",
    documents_dir: str = "",
    ask_user_fn=None,
    notify_fn=None,
) -> None:
    """
    Diligent-mode pre-submit review: scroll every scrollable container to the top,
    then make 3 passes (TOP / MIDDLE / BOTTOM) asking Gemini to correct any answers.
    Navigation, submit, and scroll actions in review batches are skipped.
    """
    # Scroll every scrollable form/modal container to the very top
    try:
        await page.evaluate("""() => {
            const specific = [
                '.jobs-easy-apply-modal__content',
                '.artdeco-modal__content',
                '.jobs-easy-apply-content',
                '[class*="easy-apply-content"]',
                '[class*="modal-content"]',
                '[class*="dialog-content"]',
                '[class*="form-content"]',
                '[class*="application-content"]',
            ];
            let scrolled = false;
            for (const sel of specific) {
                for (const el of document.querySelectorAll(sel)) {
                    if (el.scrollHeight > el.clientHeight) {
                        el.scrollTop = 0;
                        scrolled = true;
                    }
                }
            }
            // Any dialog/alertdialog and their scrollable children
            for (const dialog of document.querySelectorAll('[role="dialog"],[role="alertdialog"]')) {
                if (dialog.scrollHeight > dialog.clientHeight) {
                    dialog.scrollTop = 0;
                    scrolled = true;
                }
                for (const child of dialog.querySelectorAll('*')) {
                    if (child.scrollHeight > child.clientHeight + 20) {
                        child.scrollTop = 0;
                        scrolled = true;
                    }
                }
            }
            if (!scrolled) window.scrollTo(0, 0);
        }""")
    except Exception:
        pass
    await asyncio.sleep(1.0)

    base_ctx = (
        "[DILIGENT MODE — PRE-SUBMIT REVIEW] "
        "A submit button was found. Scan every visible field in this section and fix any issues:\n"
        "  • Correct wrong, empty, or implausible answers\n"
        "  • Fill required fields (* or red border) that are missing values\n"
        "  • Do NOT include navigation, submit, or scroll actions — only fill/select/click "
        "corrections for individual fields\n"
        "  • If everything looks correct, return a single scroll action"
    )
    for i, pass_name in enumerate(("TOP", "MIDDLE", "BOTTOM")):
        ctx = f"[FORM SECTION: {pass_name}] " + base_ctx
        try:
            _, review_actions = await gemini_plan(
                page, profile, api_key, model,
                job_title=job_title, company=company,
                extra_context=ctx,
                documents_dir=documents_dir or None,
            )
            for act in review_actions:
                if act.get("navigates") or act.get("action") in ("done", "ask_user", "scroll"):
                    continue
                await execute_action(
                    page, act, cv_path, documents_dir=documents_dir,
                    ask_user_fn=ask_user_fn,
                    application_context=f"{job_title} at {company}".strip(" at"),
                )
                await asyncio.sleep(0.3)
        except Exception as exc:
            logger.warning("diligent_review pass %s error: %s", pass_name, exc)
        # Smooth-scroll to next section (skip after the last pass)
        if i < 2:
            await smart_scroll(page)
            await asyncio.sleep(0.6)


async def smart_scroll(page: Page, amount: int = 150) -> None:
    """
    Move the OS cursor visibly into the target element (PyAutoGUI), then scroll
    the exact pixel amount via Playwright's wheel event so the right element
    scrolls regardless of what's under the cursor at the OS level.

    The scroll amount is capped to 40 % of the visible container height so that
    short modals are never overshot.
    """
    target = await page.evaluate(_SCROLL_TARGET_JS)
    vx, vy = int(target["x"]), int(target["y"])

    # Cap to 40 % of the visible scrollable container (or 40 % of viewport)
    effective = await page.evaluate("""(suggested) => {
        const sel = '[role="dialog"],[role="alertdialog"],.modal,[class*="modal"],' +
            '[class*="dialog"],[class*="overlay"],.jobs-easy-apply-modal,' +
            '[class*="popup"],[class*="drawer"]';
        for (const el of document.querySelectorAll(sel)) {
            const r = el.getBoundingClientRect();
            if (r.width > 100 && r.height > 100 && r.top >= 0 && r.bottom <= window.innerHeight)
                return Math.min(suggested, Math.max(80, Math.floor(r.height * 0.4)));
        }
        return Math.min(suggested, Math.floor(window.innerHeight * 0.4));
    }""", amount)

    ox, oy = await _get_screen_offset(page)
    # 1. Visibly move the OS cursor to the scroll target
    pyautogui.moveTo(ox + vx, oy + vy, duration=0.25)
    await asyncio.sleep(0.15)
    # 2. Tell Playwright where the mouse is, then fire a precise pixel-amount wheel event
    await page.mouse.move(vx, vy)
    await page.mouse.wheel(0, int(effective))
    await asyncio.sleep(0.8)


async def execute_action(
    page: Page,
    action: dict,
    cv_path: str = "",
    documents_dir: str = "",
    ask_user_fn=None,
    application_context: str = "",
    redact_value: bool = False,
) -> bool:
    """
    Execute one action dict produced by gemini_act.

    Strategy: Playwright locators find elements; PyAutoGUI moves the OS cursor
    visibly; Playwright CDP delivers the actual click/type at exact coordinates.
    JS synthetic events are a last resort (logged as WARNING).
    """
    act     = action.get("action", "scroll")
    element = action.get("element", "")
    value   = action.get("value", "")
    logged_value = "[REDACTED]" if redact_value else repr(value)

    logger.info("ACTION  %-10s | element=%-40s | value=%s", act, repr(element), logged_value)

    # ── helpers ───────────────────────────────────────────────────────────────
    def _clamp(x: float, lo: float, hi: float) -> float:
        return max(lo, min(x, hi))

    def _bb_center(bb) -> tuple[float, float]:
        """Works with both Playwright BoundingBox dict and our JS bbox dict."""
        if bb is None:
            return 0.0, 0.0
        w = bb.get("width", bb.get("w", 0))
        h = bb.get("height", bb.get("h", 0))
        cx = _clamp(bb["x"] + w / 2, 1.0, 1438.0)
        cy = _clamp(bb["y"] + h / 2, 1.0, 898.0)
        return cx, cy

    async def _mouse_click_at(bb, label: str = "") -> bool:
        """
        Move the real OS cursor (PyAutoGUI) then fire the CDP click (Playwright).
        Logs both the viewport coordinate and the resulting screen coordinate.
        """
        if not bb:
            logger.debug("  _mouse_click_at: null bbox%s", f" ({label})" if label else "")
            return False
        cx, cy = _bb_center(bb)
        ox, oy = await _get_screen_offset(page)
        sx, sy = ox + int(cx), oy + int(cy)
        logger.info("  MOUSE MOVE  viewport=(%.0f, %.0f)  screen=(%d, %d)%s",
                    cx, cy, sx, sy, f"  [{label}]" if label else "")
        pyautogui.moveTo(sx, sy, duration=0.3)
        await asyncio.sleep(0.15)
        logger.info("  MOUSE CLICK viewport=(%.0f, %.0f)", cx, cy)
        await page.mouse.click(cx, cy)
        return True

    async def _intercept_upload() -> None:
        _kw = {"upload", "resume", "cv", "lebenslauf", "attach",
               "choose file", "browse", "datei"}
        if any(k in element.lower() for k in _kw) and cv_path:
            await asyncio.sleep(0.5)
            fi = await page.query_selector('input[type="file"]')
            if fi:
                logger.info("  UPLOAD  cv_path=%s", cv_path)
                await fi.set_input_files(cv_path)
                await asyncio.sleep(1)

    async def _find_and_click_via_locator(locators_with_names) -> bool:
        """
        Try each (locator, name) pair. Logs which one succeeded and at what
        coordinates. Falls back to visible-ancestor bbox when input is hidden.
        """
        for loc, loc_name in locators_with_names:
            try:
                cnt = await loc.count()
                if cnt == 0:
                    logger.debug("  locator %-45s → 0 matches", loc_name)
                    continue
                logger.debug("  locator %-45s → %d match(es)", loc_name, cnt)
                el = loc.first
                await el.scroll_into_view_if_needed()
                await asyncio.sleep(0.15)
                bb = await el.bounding_box()
                if bb and bb.get("width", 0) > 2 and bb.get("height", 0) > 2:
                    logger.info("  HIT  %-45s  bbox=(%.0f,%.0f,%.0f×%.0f)",
                                loc_name, bb["x"], bb["y"],
                                bb.get("width", bb.get("w", 0)),
                                bb.get("height", bb.get("h", 0)))
                    if await _mouse_click_at(bb, loc_name):
                        return True
                else:
                    logger.debug("  locator %s found element but bbox is null/tiny — "
                                 "trying visible ancestor", loc_name)
                # Hidden input (radio/checkbox): try label[for] then parent walk
                visible_bb = await el.evaluate("""e => {
                    if (e.id) {
                        const lbl = document.querySelector('label[for="' + e.id + '"]');
                        if (lbl) {
                            const r = lbl.getBoundingClientRect();
                            if (r.width > 5 && r.height > 5)
                                return {x:r.left, y:r.top, width:r.width, height:r.height};
                        }
                    }
                    let p = e.parentElement;
                    for (let i = 0; i < 5 && p; i++, p = p.parentElement) {
                        const r = p.getBoundingClientRect();
                        if (r.width > 5 && r.height > 5 && r.width < 500
                                && r.top >= 0 && r.bottom <= window.innerHeight)
                            return {x:r.left, y:r.top, width:r.width, height:r.height};
                    }
                    return null;
                }""")
                if visible_bb:
                    logger.info("  HIT (ancestor) %-35s  bbox=(%.0f,%.0f,%.0f×%.0f)",
                                loc_name, visible_bb["x"], visible_bb["y"],
                                visible_bb.get("width", 0), visible_bb.get("height", 0))
                    if await _mouse_click_at(visible_bb, loc_name + " [ancestor]"):
                        return True
            except Exception as exc:
                logger.debug("  locator %s raised: %s", loc_name, exc)
                continue
        return False

    async def _scroll_dropdown_for_option(target_text: str) -> bool:
        """
        When an open custom dropdown/listbox is on screen but the target option
        is not yet visible, hover the mouse over the list and scroll 150 px at a
        time (up to 8×) until the option appears, then click it.
        """
        container_bb = await page.evaluate("""() => {
            const sels = [
                '[role="listbox"]', '[role="menu"]',
                '[class*="dropdown__list"]', '[class*="select__menu"]',
                '[class*="select-menu"]', '[class*="options-list"]',
                '[class*="dropdown-menu"]', '[class*="select-options"]',
                'ul[class*="option"]', 'ul[class*="list"]',
            ];
            for (const sel of sels) {
                for (const el of document.querySelectorAll(sel)) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 50 && r.height > 30 && r.top >= 0 && r.bottom <= window.innerHeight)
                        return {x: r.left + r.width / 2, y: r.top + r.height / 2};
                }
            }
            return null;
        }""")
        if not container_bb:
            return False

        norm_t = target_text.lower().strip()
        # Build list of search terms: original + country dial-code alternatives
        search_terms = [norm_t]
        for alts in (_COUNTRY_DIAL_CODES.get(norm_t, []),):
            search_terms.extend(a.lower() for a in alts)

        cx, cy = float(container_bb["x"]), float(container_bb["y"])
        ox, oy = await _get_screen_offset(page)
        pyautogui.moveTo(ox + int(cx), oy + int(cy), duration=0.2)
        await asyncio.sleep(0.1)
        await page.mouse.move(cx, cy)

        for attempt in range(8):
            opt_bb = await page.evaluate("""([terms]) => {
                const norm = s => s.toLowerCase().replace(/\\s+/g, ' ').trim();
                const sels = '[role="option"],[role="menuitem"],[class*="option"],[class*="item"],li';
                for (const el of document.querySelectorAll(sels)) {
                    const text = norm(el.innerText || el.textContent || '');
                    if (!text || text.length > 80) continue;
                    // Try each search term: direct contains, then word-level overlap
                    for (const t of terms) {
                        if (!t) continue;
                        if (text.includes(t) || t.includes(text)) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 5 && r.height > 5 && r.top >= 0 && r.bottom <= window.innerHeight)
                                return {x: r.left, y: r.top, width: r.width, height: r.height};
                        }
                        // Word-level: any meaningful word of t appears in text
                        const words = t.split(/[\\s,.()+\\-]+/).filter(w => w.length > 1);
                        if (words.length > 0 && words.some(w => text.includes(w))) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 5 && r.height > 5 && r.top >= 0 && r.bottom <= window.innerHeight)
                                return {x: r.left, y: r.top, width: r.width, height: r.height};
                        }
                    }
                }
                return null;
            }""", [search_terms])
            if opt_bb:
                logger.info("  DROPDOWN SCROLL: found '%s' after %d scroll(s)",
                            target_text, attempt)
                await _mouse_click_at(opt_bb, f"dropdown:{target_text}")
                return True
            logger.debug("  DROPDOWN SCROLL attempt %d: '%s' not visible, scrolling 150 px",
                         attempt + 1, target_text)
            await page.mouse.wheel(0, 150)
            await asyncio.sleep(0.3)
        return False

    try:
        if act == "done":
            logger.info("  → done signal")
            return True
        if act == "ask_user":
            logger.info("  → ask_user signal")
            return False

        # ── Scroll ────────────────────────────────────────────────────────────
        if act == "scroll":
            logger.info("  SCROLL (smart)")
            await smart_scroll(page)
            return True

        # ── Go back ───────────────────────────────────────────────────────────
        if act == "go_back":
            logger.info("  GO BACK")
            try:
                await page.go_back(wait_until="domcontentloaded", timeout=8000)
                await asyncio.sleep(2)
            except Exception as exc:
                logger.warning("  go_back failed: %s", exc)
            return True

        # ── Upload CV ─────────────────────────────────────────────────────────
        if act == "upload_cv":
            fi = await page.query_selector('input[type="file"]')
            if fi and cv_path:
                logger.info("  UPLOAD_CV  path=%s", cv_path)
                await fi.set_input_files(cv_path)
                await asyncio.sleep(1)
            else:
                logger.warning("  UPLOAD_CV: no file input found or no cv_path")
            return True

        # ── Upload specific file (certificate, cover letter, etc.) ────────────
        if act == "upload_file":
            target_name = value.strip()
            upload_path: str | None = None
            documents_root = documents_dir or Path(__file__).resolve().parents[1] / "application_documents"
            resolved = resolve_upload_document(documents_root, target_name)
            if resolved:
                upload_path = str(resolved)

            if not upload_path:
                logger.warning("  UPLOAD_FILE: no file matching %r found", target_name)
                return True

            if requires_upload_confirmation(documents_root, Path(upload_path)):
                if ask_user_fn is None:
                    logger.warning(
                        "  UPLOAD_FILE: user confirmation unavailable; not uploading %s",
                        target_name,
                    )
                    return True
                context = f" for {application_context}" if application_context else " for this job application"
                answer = await ask_user_fn(
                    f"The form requests '{element}'. Upload '{Path(upload_path).name}'{context}? "
                    "This sends the supporting document to the employer. Reply yes or no."
                )
                if str(answer or "").strip().casefold() not in {"yes", "y", "approve", "upload"}:
                    logger.info("  UPLOAD_FILE: user did not approve %s", target_name)
                    return True

            # Find the file input closest to the element label, or last file input
            all_fi = await page.query_selector_all('input[type="file"]')
            if not all_fi:
                logger.warning("  UPLOAD_FILE: no file input on page")
                return True

            target_fi = None
            if element and len(all_fi) > 1:
                # Try to find a file input whose label contains the element text
                label_match = await page.evaluate("""(lbl) => {
                    const norm = s => s.toLowerCase();
                    const l = norm(lbl);
                    for (const label of document.querySelectorAll('label')) {
                        if (!norm(label.innerText || '').includes(l)) continue;
                        const fi = label.htmlFor
                            ? document.getElementById(label.htmlFor)
                            : label.querySelector('input[type="file"]');
                        if (fi && fi.type === 'file') return fi.id || '__found__';
                    }
                    return null;
                }""", element.lower())
                if label_match and label_match != '__found__':
                    try:
                        target_fi = await page.query_selector(f'#{label_match}')
                    except Exception:
                        pass

            # Fall back to last file input (typically the "other docs" slot)
            if not target_fi:
                target_fi = all_fi[-1]

            logger.info("  UPLOAD_FILE  path=%s", upload_path)
            await target_fi.set_input_files(upload_path)
            await asyncio.sleep(1)
            return True

        clean = element.strip().rstrip("* :")

        # ══════════════════════════════════════════════════════════════════════
        # CLICK
        # ══════════════════════════════════════════════════════════════════════
        if act == "click":
            # If the element IS a URL, navigate directly instead of searching
            # for it as a clickable element on the page.
            _url_candidate = clean.replace("&amp;", "&")
            if _url_candidate.startswith(("http://", "https://")):
                logger.info("  NAVIGATE  url=%s", _url_candidate[:80])
                await page.goto(_url_candidate, wait_until="domcontentloaded")
                await asyncio.sleep(2)
                return True

            # Never let an LLM opt the candidate into a talent/recruiting pool,
            # future-role contact, newsletter, or marketing. If the form makes
            # a choice mandatory, select its explicit negative option instead.
            if _AFFIRMATIVE_CONSENT.fullmatch(clean):
                try:
                    negative_choice = await page.evaluate("""(labelText) => {
                      const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                      const positive = norm(labelText);
                      const optionalPurpose = /talent\\s*pool|talentpool|recruit(?:ing|ment)\\s+pool|future\\s+(?:roles|jobs|openings|vacancies)|weitere\\s+(?:stellen|rollen)|newsletter|marketing|job alerts|stellenangebote informieren|recruiting[- ]?veranstaltungen|bewerberpool/i;
                      const negative = /^(?:no|nein|decline|i do not agree|ich stimme nicht zu|nicht zustimmen|ablehnen)$/i;
                      const targets = [...document.querySelectorAll('button,[role="radio"],label,[role="button"],span,div')];
                      const source = targets.find(el => norm(el.innerText || el.getAttribute('aria-label')) === positive);
                      if (!source) return {status:'not-found'};
                      let scope = null;
                      for (let node = source, depth = 0; node && node !== document.body && depth < 10; node = node.parentElement, depth++) {
                        const text = norm(node.innerText || node.textContent || '');
                        if (text.length <= 1800 && optionalPurpose.test(text)) { scope = node; break; }
                      }
                      if (!scope) {
                        const pageText = norm(document.body ? document.body.innerText : '');
                        if (optionalPurpose.test(pageText)) scope = document.body;
                        else return {status:'not-optional-consent'};
                      }
                      const choices = [...scope.querySelectorAll('label,button,[role="radio"],[role="button"]')];
                      for (const choice of choices) {
                        const text = norm(choice.innerText || choice.getAttribute('aria-label'));
                        if (!negative.test(text)) continue;
                        const rect = choice.getBoundingClientRect(), style = getComputedStyle(choice);
                        if (rect.width > 4 && rect.height > 4 && style.visibility !== 'hidden' && style.display !== 'none')
                          return {status:'decline', bbox:{x:rect.left,y:rect.top,width:rect.width,height:rect.height}, text};
                      }
                      // Some ATS layouts render the consent heading and both
                      // radio labels in distant DOM branches. If the page
                      // explicitly contains an optional talent-pool purpose,
                      // select only the exact visible negative label.
                      const pageText = norm(document.body ? document.body.innerText : '');
                      if (optionalPurpose.test(pageText)) {
                        const exactDeclines = [...document.querySelectorAll('label,button,[role="radio"],[role="button"]')];
                        for (const choice of exactDeclines) {
                          const text = norm(choice.innerText || choice.getAttribute('aria-label'));
                          if (!/^(?:ich stimme nicht zu|i do not agree|i do not consent|decline)$/i.test(text)) continue;
                          const rect = choice.getBoundingClientRect(), style = getComputedStyle(choice);
                          if (rect.width > 4 && rect.height > 4 && style.visibility !== 'hidden' && style.display !== 'none')
                            return {status:'decline', bbox:{x:rect.left,y:rect.top,width:rect.width,height:rect.height}, text};
                        }
                      }
                      return {status:'no-negative-option'};
                    }""", clean)
                    if negative_choice and negative_choice.get("status") == "decline":
                        logger.info("  OPTIONAL CONSENT: choosing the explicit decline option (%s)",
                                    negative_choice.get("text", "decline"))
                        await _mouse_click_at(negative_choice.get("bbox"), "optional-consent:decline")
                        await asyncio.sleep(1)
                        return True
                    if negative_choice and negative_choice.get("status") == "no-negative-option":
                        logger.warning("  OPTIONAL CONSENT: no explicit decline option; blocking affirmative consent")
                        return False
                except Exception as exc:
                    logger.warning("  OPTIONAL CONSENT: could not verify scope (%s); blocking affirmative choice",
                                   type(exc).__name__)
                    return False
            # Fast path: Yes/No radio-style buttons — find first UNSELECTED match
            _yn = clean.lower() in ("yes", "no", "ja", "nein")
            if _yn:
                _yn_js = f"""
                () => {{
                    const t = {json.dumps(clean.lower())};
                    const norm = s => s.toLowerCase().replace(/\\s+/g, ' ').trim();
                    const sels = 'button,[role="radio"],[role="option"],label';
                    for (const el of document.querySelectorAll(sels)) {{
                        if (norm(el.innerText || el.getAttribute('aria-label') || '') !== t) continue;
                        const pressed = el.getAttribute('aria-pressed');
                        const checked = el.getAttribute('aria-checked');
                        const cls = (el.className || '').toLowerCase();
                        if (pressed === 'true' || checked === 'true' ||
                            cls.includes('selected') || cls.includes('active') ||
                            cls.includes('checked')) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width > 5 && r.height > 5 &&
                            r.top >= 0 && r.bottom <= window.innerHeight)
                            return {{x: r.left, y: r.top, width: r.width, height: r.height}};
                    }}
                    return null;
                }}
                """
                _yn_bb = await page.evaluate(_yn_js)
                if _yn_bb:
                    logger.info("  YES/NO fast-path: found unselected '%s' at "
                                "(%.0f,%.0f)", clean, _yn_bb["x"], _yn_bb["y"])
                    await _mouse_click_at(_yn_bb, f"yes/no:{clean}")
                    await asyncio.sleep(1.5)
                    return True
                else:
                    logger.debug("  YES/NO fast-path: no unselected '%s' button visible", clean)

            # Path 1 — Playwright semantic locators
            logger.debug("  Trying Playwright locators for click '%s' …", clean)
            clicked = await _find_and_click_via_locator([
                (page.get_by_role("button",   name=clean, exact=True),  "role:button[exact]"),
                (page.get_by_role("radio",    name=clean, exact=True),  "role:radio[exact]"),
                (page.get_by_role("radio",    name=clean, exact=False), "role:radio[fuzzy]"),
                (page.get_by_role("button",   name=clean, exact=False), "role:button[fuzzy]"),
                (page.get_by_role("link",     name=clean, exact=False), "role:link"),
                (page.get_by_role("option",   name=clean, exact=False), "role:option"),
                (page.get_by_role("menuitem", name=clean, exact=False), "role:menuitem"),
                (page.get_by_role("tab",      name=clean, exact=False), "role:tab"),
                (page.get_by_role("checkbox", name=clean, exact=False), "role:checkbox"),
                (page.get_by_label(clean,     exact=True),              "label[exact]"),
                (page.get_by_label(clean,     exact=False),             "label[fuzzy]"),
                (page.get_by_text(clean,      exact=True),              "text[exact]"),
                (page.get_by_text(clean,      exact=False),             "text[fuzzy]"),
            ])
            if clicked:
                await asyncio.sleep(1.5)
                await _intercept_upload()
                return True

            # Path 2 — JS bounding-box search
            logger.debug("  Playwright locators all missed — trying JS bbox for '%s'", element)
            bbox = await page.evaluate(_FIND_ELEMENT_JS, element)
            if bbox:
                logger.info("  HIT (JS bbox)  (%.0f,%.0f,%.0f×%.0f)",
                            bbox["x"], bbox["y"],
                            bbox.get("w", bbox.get("width", 0)),
                            bbox.get("h", bbox.get("height", 0)))
                await _mouse_click_at(bbox, "JS:bbox")
                await asyncio.sleep(1.5)
                await _intercept_upload()
                return True

            # Path 2.5 — Dropdown scroll (open listbox with option below fold)
            found_via_scroll = await _scroll_dropdown_for_option(clean)
            if found_via_scroll:
                await asyncio.sleep(1.5)
                await _intercept_upload()
                return True

            # Path 3 — JS synthetic click (last resort — no cursor movement)
            logger.warning("  FALLBACK synthetic JS click for '%s' (no bbox found)", element)
            found = await page.evaluate(_CLICK_JS, element)
            logger.info("  JS synthetic click → %s", "hit" if found else "MISS")
            await asyncio.sleep(1.5)
            await _intercept_upload()
            return bool(found)

        # ══════════════════════════════════════════════════════════════════════
        # TYPE / FILL / SELECT
        # ══════════════════════════════════════════════════════════════════════
        if act in ("type", "fill", "select"):
            # LinkedIn's login modal is a React form. The generic DOM setter can
            # report success without updating React state, leaving the email
            # field empty at submit. Use Playwright's fill event sequence for
            # saved account credentials and verify the value before proceeding.
            host = (urlparse(page.url).hostname or "").casefold()
            field_name = clean.casefold()
            if redact_value and (host == "linkedin.com" or host.endswith(".linkedin.com")):
                if any(word in field_name for word in ("password", "passwort")):
                    selectors = (
                        'input[name="session_password"]',
                        "input#password",
                        'input[autocomplete="current-password"]',
                        'input[type="password"]',
                    )
                elif any(word in field_name for word in ("email", "e-mail", "username", "telefon")):
                    selectors = (
                        'input[name="session_key"]',
                        "input#username",
                        'input[autocomplete="username"]',
                        'input[type="email"]',
                        'input[name="email"]',
                    )
                else:
                    selectors = ()

                if selectors:
                    for selector in selectors:
                        try:
                            candidate = page.locator(selector).first
                            if not await candidate.is_visible():
                                continue
                            await candidate.fill(value, timeout=4000)
                            if await candidate.input_value() == value:
                                logger.info("Filled saved LinkedIn sign-in field; value hidden.")
                                return True
                        except Exception:
                            continue
                    logger.warning("Could not fill the matching LinkedIn sign-in field; value hidden.")
                    return False

            logger.debug("  Trying field locators for '%s' …", clean)
            field_locators = [
                (page.get_by_label(clean,        exact=False), "label[fuzzy]"),
                (page.get_by_placeholder(clean,  exact=False), "placeholder"),
                (page.get_by_role("textbox",     name=clean, exact=False), "role:textbox"),
                (page.get_by_role("combobox",    name=clean, exact=False), "role:combobox"),
                (page.get_by_role("spinbutton",  name=clean, exact=False), "role:spinbutton"),
            ]
            for loc, loc_name in field_locators:
                try:
                    if await loc.count() == 0:
                        logger.debug("  field locator %-30s → 0 matches", loc_name)
                        continue
                    el = loc.first
                    await el.scroll_into_view_if_needed()
                    tag = await el.evaluate("e => e.tagName.toLowerCase()")
                    typ = await el.evaluate("e => (e.type||'').toLowerCase()")
                    bb  = await el.bounding_box()
                    logger.info("  FIELD HIT  %-28s  tag=%-8s type=%-10s  bbox=(%.0f,%.0f)",
                                loc_name, tag, typ,
                                bb["x"] if bb else -1, bb["y"] if bb else -1)

                    # Click to focus
                    if bb:
                        await _mouse_click_at(bb, f"focus:{loc_name}")
                        await asyncio.sleep(0.3)

                    if tag == "select":
                        logger.info("  SELECT OPTION  label=%s", logged_value)
                        await el.select_option(label=value)
                    elif typ in ("checkbox", "radio"):
                        truthy = value.lower() in ("true", "yes", "1", "on")
                        already = await el.is_checked()
                        logger.info("  CHECKBOX/RADIO  want=%s  current=%s", truthy, already)
                        if truthy != already:
                            if bb:
                                await _mouse_click_at(bb, "toggle")
                            else:
                                await el.click()
                    else:
                        logger.info("  FILL  field='%s'  value=%s", clean, logged_value)

                        # Detect combobox/custom-dropdown before touching the field
                        _is_combo = await el.evaluate("""e => {
                            const role = (e.getAttribute('role') || '').toLowerCase();
                            const ph   = (e.placeholder || '').toLowerCase();
                            const hp   = (e.getAttribute('aria-haspopup') || '').toLowerCase();
                            return role === 'combobox'
                                || hp === 'listbox' || hp === 'true'
                                || e.getAttribute('aria-expanded') !== null
                                || ph.startsWith('select') || ph.startsWith('choose')
                                || ph.startsWith('auswählen') || ph.startsWith('bitte wählen')
                                || ph.includes('select option') || ph.includes('please select');
                        }""")

                        # For 'select' / combobox: open the dropdown first and try to pick
                        # directly from the visible option list before falling back to fill+Enter.
                        if act == "select" or _is_combo:
                            await asyncio.sleep(0.4)
                            _dopen = await page.evaluate(_DROPDOWN_OPEN_JS)
                            if not _dopen and bb:
                                # Focus-click didn't open it — click again explicitly
                                await _mouse_click_at(bb, "open-dropdown")
                                await asyncio.sleep(0.4)
                                _dopen = await page.evaluate(_DROPDOWN_OPEN_JS)
                            if _dopen:
                                logger.info(
                                    "  SELECT: dropdown open — scanning options for %r", value
                                )
                                if await _scroll_dropdown_for_option(value):
                                    await asyncio.sleep(0.5)
                                    return True
                                logger.info(
                                    "  SELECT: %r not found in open list — trying fill+Enter",
                                    value,
                                )

                        await el.fill(value)

                        # ── Combobox / custom dropdown: confirm selection ─────────
                        await asyncio.sleep(0.35)
                        _dropdown_open = await page.evaluate(_DROPDOWN_OPEN_JS)
                        if (_is_combo or act == "select") and _dropdown_open:
                            # Scroll-and-click filtered results before accepting top match
                            if await _scroll_dropdown_for_option(value):
                                await asyncio.sleep(0.5)
                                return True
                            logger.info("  COMBOBOX: pressing Enter to accept top match")
                            await el.press("Enter")
                            await asyncio.sleep(0.3)
                            # If still open, arrow down to first item then confirm
                            _still_open = await page.evaluate("""() => {
                                for (const el of document.querySelectorAll(
                                    '[role="listbox"],[aria-expanded="true"],' +
                                    '[class*="dropdown__list"],[class*="select__menu"]'
                                )) {
                                    const r = el.getBoundingClientRect();
                                    if (r.width > 10 && r.height > 10) return true;
                                }
                                return false;
                            }""")
                            if _still_open:
                                logger.info(
                                    "  COMBOBOX: still open after Enter — pressing ArrowDown + Enter"
                                )
                                await el.press("ArrowDown")
                                await asyncio.sleep(0.15)
                                await el.press("Enter")
                                await asyncio.sleep(0.3)
                        elif act == "select" and bb:
                            # Dropdown didn't open after fill — one more click attempt
                            await _mouse_click_at(bb, "reopen-select")
                            await asyncio.sleep(0.4)
                            _dopen2 = await page.evaluate(_DROPDOWN_OPEN_JS)
                            if _dopen2:
                                if await _scroll_dropdown_for_option(value):
                                    await asyncio.sleep(0.5)
                                    return True
                                await el.press("Enter")
                                await asyncio.sleep(0.3)
                            else:
                                await el.evaluate(
                                    "e => e.dispatchEvent(new Event('blur',{bubbles:true}))"
                                )
                        else:
                            await el.evaluate(
                                "e => e.dispatchEvent(new Event('blur',{bubbles:true}))"
                            )

                        # Verify the value actually stuck; retry with JS setter if not
                        try:
                            actual = await el.input_value()
                            if actual.strip() != value.strip():
                                logger.warning(
                                    "  FILL MISMATCH: got=%r expected=%r — retrying with JS",
                                    actual, value,
                                )
                                await page.evaluate(_SET_VALUE_JS, [element, value])
                        except Exception:
                            pass
                    await asyncio.sleep(0.5)
                    return True
                except Exception as exc:
                    logger.debug("  field locator %s raised: %s", loc_name, exc)
                    continue

            # Fallback: JS bbox focus + React-safe value setter
            logger.warning("  FALLBACK JS value-setter for field '%s'  value=%s", element, logged_value)
            bbox = await page.evaluate(_FIND_ELEMENT_JS, element)
            if bbox:
                logger.info("  JS bbox focus  (%.0f,%.0f)", bbox["x"], bbox["y"])
                await _mouse_click_at(bbox, "JS:field-focus")
                await asyncio.sleep(0.3)
            else:
                logger.warning("  JS bbox also returned null for field '%s'", element)
            found = await page.evaluate(_SET_VALUE_JS, [element, value])
            logger.info("  JS SET_VALUE → %s", "ok" if found else "MISS")
            await asyncio.sleep(0.5)
            return bool(found)

    except Exception as exc:
        logger.exception("execute_action crashed: act=%s element=%r — %s", act, element, exc)

    return True


async def fill_form_step(
    page: Page,
    profile: dict,
    api_key: str,
    model: str,
    extra_context: str = "",
    capture_screenshot: bool = True,
) -> tuple[bool, list[dict]]:
    fields = await _extract_form_fields(page)
    screenshot_bytes = await page.screenshot(type="png") if capture_screenshot else None

    result = _ask_gemini_for_fills(
        fields, profile, screenshot_bytes, extra_context, api_key, model
    )

    await _execute_fills(page, result.get("fills", []))
    return result.get("ready_to_proceed", False), result.get("missing", [])
