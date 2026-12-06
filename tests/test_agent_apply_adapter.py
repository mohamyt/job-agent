import asyncio
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "job_applier" / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

from job_agent_vendor.forms import apply as form_apply, common as form_common
from job_agent_vendor import llm as form_llm
from job_agent_vendor.forms.apply import (
    SUBMIT_RX, _is_arithmetic_verification_label, _profile_for_form_page,
    _register_account_locally, fill_saved_credentials,
)
from job_agent_vendor.forms.common import _page_for_field, map_field
from job_applier.agent_apply_adapter import (
    _application_form_timeout,
    _close_browser_context,
    _generic_search_page_mismatch,
    _xing_submission_confirmation,
    _retryable_form_stall,
    _xing_already_applied_notice,
    _xing_unavailable_notice,
    _xing_employer_application_url,
)


class ApplicationDeadlineTests(unittest.TestCase):
    def test_form_deadline_defaults_to_thirty_minutes_and_respects_setting(self):
        self.assertEqual(_application_form_timeout(SimpleNamespace()), 1800)
        self.assertEqual(
            _application_form_timeout(SimpleNamespace(APPLICATION_FORM_TIMEOUT_SECONDS=600)),
            600,
        )
        self.assertEqual(
            _application_form_timeout(SimpleNamespace(APPLICATION_FORM_TIMEOUT_SECONDS=1800)),
            1800,
        )

    def test_xing_single_word_job_title_is_not_misclassified_as_generic_search(self):
        class Body:
            async def inner_text(self, timeout=None):
                return "1 Stelle(n) Roboterprogrammierer (m/w/d) WEKAL Maschinenbau GmbH"

        class Page:
            def locator(self, selector):
                assert selector == "body"
                return Body()

        self.assertFalse(asyncio.run(_generic_search_page_mismatch(Page(), "Roboterprogrammierer (m/w/d)")))

    def test_xing_requires_explicit_submission_confirmation(self):
        self.assertTrue(_xing_submission_confirmation("Application submitted. You'll receive an e-mail."))
        self.assertTrue(_xing_submission_confirmation("Ihre Bewerbung erfolgreich eingereicht"))
        self.assertFalse(_xing_submission_confirmation("We've created a XING profile for you."))
        self.assertFalse(_xing_submission_confirmation("Please review your application."))

    def test_arithmetic_human_verification_labels_are_detected(self):
        for label in ("6 * 7 =", "8 × 9 = ?", "12+3=", "4 minus 2 = *"):
            with self.subTest(label=label):
                self.assertTrue(_is_arithmetic_verification_label(label))
        for label in ("Location (City)*", "How many years of experience?", "Python 3+ years"):
            with self.subTest(label=label):
                self.assertFalse(_is_arithmetic_verification_label(label))


class RequiredFieldAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_work_permit_select_uses_and_verifies_temporary_non_eu_option(self):
        class Option:
            def __init__(self, text, value): self.text, self.value = text, value
            async def inner_text(self): return self.text
            async def get_attribute(self, name): return self.value if name == "value" else None

        class OptionList:
            def __init__(self, options): self.options = options
            async def count(self): return len(self.options)
            def nth(self, index): return self.options[index]

        options = [
            Option("EU mit unbefristeter Arbeitserlaubnis", "eu-perm"),
            Option("EU mit befristeter Arbeitserlaubnis", "eu-temp"),
            Option("Nicht EU mit unbefristeter Arbeitserlaubnis", "non-eu-perm"),
            Option("Nicht EU mit befristeter Arbeitserlaubnis", "non-eu-temp"),
        ]
        selected = {"value": ""}

        class CheckedOption:
            async def inner_text(self):
                return next(option.text for option in options if option.value == selected["value"])

        class Handle:
            def locator(self, selector):
                return CheckedOption() if selector == "option:checked" else OptionList(options)
            async def select_option(self, value): selected["value"] = value

        field = SimpleNamespace(kind="select", label="Arbeitserlaubnis", handle=Handle(), options=[])
        await form_common.fill_field(field, "Nicht EU befristet")
        self.assertEqual(selected["value"], "non-eu-temp")

    async def test_native_work_permit_select_refuses_only_unbefristet_option(self):
        class Option:
            async def inner_text(self): return "Nicht EU mit unbefristeter Arbeitserlaubnis"
            async def get_attribute(self, name): return "non-eu-perm" if name == "value" else None

        class OptionList:
            async def count(self): return 1
            def nth(self, _index): return Option()

        handle = SimpleNamespace(
            locator=lambda _selector: OptionList(),
            select_option=AsyncMock(),
        )
        field = SimpleNamespace(kind="select", label="Arbeitserlaubnis", handle=handle, options=[])
        with self.assertRaisesRegex(ValueError, "not uniquely confirmed"):
            await form_common.fill_field(field, "Nicht EU befristet")
        handle.select_option.assert_not_awaited()

    async def test_required_field_audit_reports_empty_and_accepts_filled(self):
        empty = SimpleNamespace(
            required=True, kind="text", label="Email *",
            handle=SimpleNamespace(evaluate=AsyncMock(return_value={"empty": True})),
        )
        filled = SimpleNamespace(
            required=True, kind="text", label="Name *",
            handle=SimpleNamespace(evaluate=AsyncMock(return_value={"empty": False})),
        )
        optional = SimpleNamespace(required=False, kind="text", label="Optional")
        self.assertEqual(await form_apply._required_field_gaps([empty, filled, optional]), ["Email *"])

    async def test_registration_advances_next_step_saves_base_email_and_uses_local_gmail_verification(self):
        class Field:
            def __init__(self, meta): self.meta = meta; self.value = ""
            async def evaluate(self, _script): return self.meta
            async def fill(self, value): self.value = value
            async def check(self): self.meta["checked"] = True

        class Fields:
            def __init__(self, page, initial): self.page, self.initial = page, initial
            async def count(self): return 0 if self.page.step else len(self.initial)
            def nth(self, index): return self.initial[index]

        class Action:
            async def inner_text(self): return "Next"
            async def get_attribute(self, _name): return ""
            async def click(self, timeout=None): page.step = 1

        class Actions:
            async def count(self): return 0 if page.step else 1
            def nth(self, _index): return Action()

        class Body:
            async def inner_text(self, timeout=None):
                return "Check your inbox to verify your email" if page.step else "Sign up now"

        class Passwords:
            async def count(self): return 0 if page.step else 1

        class Page:
            url = "https://www.xing.com/register"
            def __init__(self):
                self.step = 0
                self.fields = [
                    Field({"type":"email", "name":"email", "required":True, "value":""}),
                    Field({"type":"password", "name":"password", "required":True, "value":""}),
                ]
                self.passwords = Passwords()
            def locator(self, selector):
                if selector == "body": return Body()
                if selector.startswith("input:visible"): return Fields(self, self.fields)
                if selector.startswith("button:visible"): return Actions()
                if selector.startswith('input[type="password"]:visible'): return self.passwords
                raise AssertionError(selector)
            async def wait_for_load_state(self, *args, **kwargs): return None
            async def wait_for_timeout(self, _milliseconds): return None

        page = Page()
        registration = {
            "profile":{"email":"candidate@example.com", "first_name":"Alex", "last_name":"Example"},
            "log_path":Path("accounts.csv"), "company":"XING", "job_title":"Engineer",
            "url":"https://www.xing.com/jobs/123",
        }
        with patch("integrations.accounts_log.log_account") as save_account, \
             patch.object(form_apply, "_complete_gmail_verification", new=AsyncMock(return_value=False)) as verify:
            created, outcome = await _register_account_locally(page, registration, page.passwords)

        self.assertTrue(created)
        self.assertEqual(outcome, "email-verification-required")
        self.assertEqual(page.fields[0].value, "candidate@example.com")
        save_account.assert_called_once()
        self.assertEqual(save_account.call_args.args[4], "candidate@example.com")
        verify.assert_awaited_once()

    async def test_registration_stops_on_friendlycaptcha_without_saving_credentials(self):
        class Body:
            async def inner_text(self, timeout=None): return "Anti-Robot Verification. FriendlyCaptcha."

        class Page:
            url = "https://www.xing.com/register"
            def locator(self, selector):
                if selector == "body": return Body()
                raise AssertionError("registration controls must not be used past a CAPTCHA")

        class Passwords:
            async def count(self): return 1

        registration = {
            "profile":{"email":"candidate@example.com", "first_name":"Alex", "last_name":"Example"},
            "log_path":Path("accounts.csv"), "company":"XING", "job_title":"Engineer",
            "url":"https://www.xing.com/jobs/123",
        }
        with patch("integrations.accounts_log.log_account") as save_account:
            created, outcome = await _register_account_locally(Page(), registration, Passwords())

        self.assertFalse(created)
        self.assertEqual(outcome, "captcha-needs-human")
        save_account.assert_not_called()

    async def test_gmail_verification_code_is_entered_locally(self):
        class Body:
            async def inner_text(self, timeout=None):
                return "Welcome. Email verified." if page.verified else "Enter your verification code"

        class CodeField:
            def __init__(self): self.value = ""
            async def fill(self, value): self.value = value

        class CodeFields:
            def __init__(self): self.field = CodeField()
            async def count(self): return 1
            @property
            def first(self): return self.field

        class VerifyAction:
            async def inner_text(self): return "Verify"
            async def get_attribute(self, _name): return ""
            async def click(self, timeout=None): page.verified = True

        class Actions:
            async def count(self): return 1
            def nth(self, _index): return VerifyAction()

        class Page:
            url = "https://www.xing.com/register/verify"
            def __init__(self): self.verified = False; self.codes = CodeFields()
            def locator(self, selector):
                if selector == "body": return Body()
                if selector.startswith("input["): return self.codes
                if selector.startswith("button:"): return Actions()
                raise AssertionError(selector)
            async def wait_for_timeout(self, _milliseconds): return None

        page = Page()
        message = {"internal_date": 2000, "subject": "Your security code", "body": "Your security code is: AbC123"}
        with patch("integrations.gmail_api.search_messages", return_value=[message]) as search:
            verified = await form_apply._complete_gmail_verification(page, 1000)

        self.assertTrue(verified)
        self.assertEqual(page.codes.field.value, "AbC123")
        search.assert_called_once()

    async def test_gmail_verification_link_only_follows_same_site_host(self):
        class Body:
            async def inner_text(self, timeout=None):
                return "Email confirmed" if page.confirmed else "Check your inbox to verify your email"

        class Page:
            url = "https://www.xing.com/register/verify"
            def __init__(self): self.confirmed = False
            def locator(self, selector):
                if selector == "body": return Body()
                raise AssertionError(selector)
            async def goto(self, url, **kwargs):
                self.confirmed = url == "https://account.xing.com/verify?token=abc"
            async def wait_for_timeout(self, _milliseconds): return None

        page = Page()
        message = {
            "internal_date": 2000, "subject": "Confirm your email",
            "body": '<a href="https://account.xing.com/verify?token=abc">Verify email</a>',
        }
        with patch("integrations.gmail_api.search_messages", return_value=[message]) as search:
            verified = await form_apply._complete_gmail_verification(page, 1000)

        self.assertTrue(verified)
        self.assertTrue(page.confirmed)
        search.assert_called_once()

    async def test_inline_required_privacy_error_promotes_only_its_checkbox(self):
        required_consent = SimpleNamespace(
            required=False, kind="checkbox",
            label="Ich willige der Erhebung, Verarbeitung und Nutzung meiner personenbezogenen Daten ein.",
            options=[],
            handle=SimpleNamespace(evaluate=AsyncMock(return_value=True)),
        )
        optional_consent = SimpleNamespace(
            required=False, kind="checkbox", label="Newsletter and profile updates",
            handle=SimpleNamespace(evaluate=AsyncMock(return_value=False)),
        )

        await form_apply._mark_inline_required_fields([required_consent, optional_consent])

        self.assertTrue(required_consent.required)
        self.assertFalse(optional_consent.required)
        self.assertEqual(form_common.map_field(required_consent, {}), ("Yes", "profile"))

    async def test_annual_salary_guard_replaces_a_prefilled_monthly_amount(self):
        state = {"value": "3,500"}

        async def fill(value):
            state["value"] = str(value)

        field = SimpleNamespace(
            kind="text", label="Wie hoch ist Ihr erwartetes Bruttojahresgehalt in EUR?",
            required=True, options=[],
            handle=SimpleNamespace(
                input_value=AsyncMock(side_effect=lambda **_kwargs: state["value"]),
                fill=AsyncMock(side_effect=fill),
                evaluate=AsyncMock(return_value=False),
            ),
            page=SimpleNamespace(wait_for_timeout=AsyncMock()),
        )
        profile = {"work": {"salary_monthly_amount": "3500"}}

        gaps = await form_apply._semantic_field_gaps([field], profile)

        self.assertEqual(gaps, [])
        field.handle.fill.assert_awaited_once_with("42000")
        self.assertEqual(state["value"], "42000")

    async def test_annual_salary_guard_recognizes_p_a_label(self):
        state = {"value": "3500"}

        async def fill(value):
            state["value"] = str(value)

        field = SimpleNamespace(
            kind="text", label="Gehaltswunsch p.a. (nur Zahl)", required=True, options=[],
            handle=SimpleNamespace(
                input_value=AsyncMock(side_effect=lambda **_kwargs: state["value"]),
                fill=AsyncMock(side_effect=fill),
                evaluate=AsyncMock(return_value=False),
            ),
            page=SimpleNamespace(wait_for_timeout=AsyncMock()),
        )

        gaps = await form_apply._semantic_field_gaps(
            [field], {"work": {"salary_monthly_amount": "3500"}},
        )

        self.assertEqual(gaps, [])
        field.handle.fill.assert_awaited_once_with("42000")
        self.assertEqual(state["value"], "42000")


class IdempotentUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_file_already_staged_in_field_is_not_uploaded_again(self):
        handle = SimpleNamespace(
            evaluate=AsyncMock(return_value=True),
            set_input_files=AsyncMock(),
        )
        field = SimpleNamespace(kind="file", handle=handle)

        await form_common.fill_field(field, r"C:\Job Agent\application_documents\CV.pdf")

        handle.set_input_files.assert_not_awaited()

    async def test_file_is_uploaded_when_no_matching_staged_file_exists(self):
        handle = SimpleNamespace(
            evaluate=AsyncMock(return_value=False),
            set_input_files=AsyncMock(),
        )
        field = SimpleNamespace(kind="file", handle=handle)
        path = r"C:\Job Agent\application_documents\CV.pdf"

        await form_common.fill_field(field, path)

        handle.set_input_files.assert_awaited_once_with(path)

    async def test_staged_file_in_deep_upload_widget_is_not_uploaded_again(self):
        from playwright.async_api import Error as PlaywrightError, async_playwright

        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "CV.pdf"
            path.write_bytes(b"test")
            nested = "<div>" * 14 + '<input id="resume" type="file">' + "</div>" * 14
            html = (
                '<form><section id="upload">' + nested
                + '<div class="uploaded-file">CV.pdf</div></section></form>'
            )
            async with async_playwright() as playwright:
                launch = {"headless": True}
                import config
                if config.Config.BROWSER_EXECUTABLE_PATH:
                    launch["executable_path"] = config.Config.BROWSER_EXECUTABLE_PATH
                try:
                    browser = await playwright.chromium.launch(**launch)
                except PlaywrightError as exc:
                    self.skipTest(f"A local Chromium/Chrome executable is unavailable: {type(exc).__name__}")
                try:
                    page = await browser.new_page()
                    await page.set_content(html)
                    locator = page.locator("#resume")

                    async def evaluate(*args):
                        return await locator.evaluate(*args)

                    async def set_input_files(*args, **kwargs):
                        return await locator.set_input_files(*args, **kwargs)

                    handle = SimpleNamespace(
                        evaluate=AsyncMock(side_effect=evaluate),
                        set_input_files=AsyncMock(side_effect=set_input_files),
                    )
                    await locator.set_input_files(str(path))
                    await locator.evaluate("el => { el.value = ''; }")
                    field = SimpleNamespace(kind="file", handle=handle)

                    await form_common.fill_field(field, str(path))

                    handle.set_input_files.assert_not_awaited()
                finally:
                    await browser.close()

    async def test_additional_attachment_input_is_not_mislabeled_from_neighboring_cv_preview(self):
        from playwright.async_api import Error as PlaywrightError, async_playwright

        html = (
            '<section><div>Dein Lebenslauf ist angehängt (CV.pdf)</div>'
            '<div class="upload-group"><label for="extra">'
            'Weitere Anhänge (z.B. Zeugnisse oder Zertifikate)</label>'
            '<input id="extra" type="file"></div></section>'
        )
        async with async_playwright() as playwright:
            launch = {"headless": True}
            import config
            if config.Config.BROWSER_EXECUTABLE_PATH:
                launch["executable_path"] = config.Config.BROWSER_EXECUTABLE_PATH
            try:
                browser = await playwright.chromium.launch(**launch)
            except PlaywrightError as exc:
                self.skipTest(f"A local Chromium/Chrome executable is unavailable: {type(exc).__name__}")
            try:
                page = await browser.new_page()
                await page.set_content(html)
                fields = await form_common.discover(page)
                upload = next(field for field in fields if field.kind == "file")
                self.assertRegex(upload.label, r"Weitere Anhänge")
                with TemporaryDirectory() as temporary:
                    certificate = Path(temporary) / "Academic Degree Certificate.pdf"
                    certificate.write_bytes(b"test")
                    self.assertEqual(
                        form_common.map_field(upload, {"candidate": {
                            "resume_path": r"C:\\docs\\CV.pdf",
                            "certificate_path": str(certificate),
                        }}),
                        (str(certificate), "profile"),
                    )
            finally:
                await browser.close()


class FakeLocator:
    def __init__(self, page, selector, index=0):
        self.page = page
        self.selector = selector
        self.index = index

    async def count(self):
        if "password" in self.selector:
            return 0 if self.page.submitted else 1
        if "email" in self.selector or "username" in self.selector or "user" in self.selector:
            return 1
        if "button" in self.selector or "submit" in self.selector:
            return 1
        return 0

    def nth(self, index):
        return FakeLocator(self.page, self.selector, index)

    async def is_enabled(self):
        return True

    async def fill(self, value):
        self.page.local_values.append((self.selector, value))

    async def evaluate(self, _script):
        return "button" in self.selector

    async def inner_text(self, **_kwargs):
        if self.selector == "body" and self.page.login_mode:
            return "Welcome back! Not joined XING yet? Register now free of charge"
        if self.page.login_mode and ("button" in self.selector or "submit" in self.selector):
            return "Log in"
        return "Create an account with email and password"

    async def get_attribute(self, name):
        if name == "autocomplete" and "password" in self.selector:
            return "current-password" if self.page.login_mode else "new-password"
        return ""

    async def click(self):
        self.page.submitted = True


class FakePage:
    def __init__(self, *, login_mode=False):
        self.submitted = False
        self.local_values = []
        self.login_mode = login_mode

    def locator(self, selector):
        return FakeLocator(self, selector)

    async def title(self):
        return "Welcome back!" if self.login_mode else "Register and apply"

    async def wait_for_load_state(self, **_kwargs):
        return None

    async def wait_for_timeout(self, _milliseconds):
        return None


class WizardPage:
    def __init__(self):
        self.url = "https://jobs.example.com/apply"
        self.step = 0
        self.submitted = False
        self.captcha_failure = False
        self.validation_on_first_submit = False
        self.validation_error = False
        self.submit_attempts = 0
        self.frames = [self]
        self.clicks = []

    async def content(self):
        return "application form"

    def locator(self, selector):
        return WizardBody(self) if selector == "body" else FakeLocator(self, selector)

    async def screenshot(self, **_kwargs):
        return None

    async def wait_for_timeout(self, _milliseconds):
        return None


class WizardBody:
    def __init__(self, page):
        self.page = page

    async def inner_text(self, **_kwargs):
        if self.page.captcha_failure and self.page.submitted:
            return "Es gab einen Fehler bei der Captcha-Überprüfung. Bitte versuchen Sie es erneut."
        if self.page.submitted:
            return "Your application was submitted successfully."
        if self.page.validation_error:
            return "Dieses Feld ist erforderlich"
        return f"Step {self.page.step + 1} application form"


class WizardAction:
    def __init__(self, page, label):
        self.page = page
        self.label = label

    async def is_enabled(self):
        return True

    async def click(self):
        self.page.clicks.append(self.label)
        if self.label == "Continue":
            self.page.step += 1
        else:
            self.page.submit_attempts += 1
            if self.page.validation_on_first_submit and self.page.submit_attempts == 1:
                self.page.validation_error = True
            else:
                self.page.submitted = True

    async def is_visible(self):
        return not self.page.submitted


class AgentApplyCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_xing_prior_application_notice_is_detected(self):
        self.assertTrue(_xing_already_applied_notice("You applied for this job on Nov 14, 2026."))
        self.assertTrue(_xing_already_applied_notice("Du hast dich auf diese Stelle beworben."))
        self.assertFalse(_xing_already_applied_notice("Apply for this job now."))

    def test_xing_closed_listing_needs_explicit_unavailable_message(self):
        self.assertTrue(_xing_unavailable_notice("This job ad isn't available. Run a search to find other jobs."))
        self.assertTrue(_xing_unavailable_notice("Diese Stellenanzeige ist nicht mehr verfügbar."))
        self.assertFalse(_xing_unavailable_notice("Search jobs now. Apply for this job."))
        self.assertFalse(_xing_unavailable_notice("An application form could not be loaded."))

    async def test_missing_saved_credentials_stop_at_account_gate(self):
        page = FakePage()
        self.assertEqual(await fill_saved_credentials(page, None), (False, "registration-required"))
        self.assertEqual(page.local_values, [])

    async def test_saved_credentials_are_not_used_to_create_an_account(self):
        page = FakePage()
        self.assertEqual(
            await fill_saved_credentials(page, ("candidate@example.com", "local-secret")),
            (False, "registration-required"),
        )
        self.assertEqual(page.local_values, [])
        self.assertFalse(page.submitted)

    async def test_saved_credentials_are_used_on_login_page_with_register_promo_link(self):
        page = FakePage(login_mode=True)
        result = await fill_saved_credentials(
            page, ("candidate@example.com", "local-secret"),
        )
        self.assertEqual(result, (False, None))
        self.assertTrue(page.submitted)
        self.assertTrue(any("email" in selector for selector, _ in page.local_values))
        self.assertTrue(any("password" in selector for selector, _ in page.local_values))

    async def test_xing_employer_button_navigation_reaches_external_apply_gate(self):
        class LinkList:
            async def count(self): return 0

        class Action:
            def __init__(self, page): self.page = page
            async def count(self): return 1
            def nth(self, _index): return self
            async def is_visible(self): return True
            async def get_attribute(self, _name): return ""
            async def click(self, **_kwargs):
                self.page.url = "https://www.xing.com/jobs/external-apply/example-job"

        class Page:
            def __init__(self):
                self.url = "https://www.xing.com/jobs/example-job"
                self.frames = []
                self.action = Action(self)
            def get_by_role(self, role, **_kwargs):
                return LinkList() if role == "link" else self.action
            async def wait_for_timeout(self, _milliseconds): return None

        page = Page()
        target = await _xing_employer_application_url(page, page.url)
        self.assertEqual(target, "https://www.xing.com/jobs/external-apply/example-job")

    async def test_xing_internal_employer_apply_link_is_followed_for_matching_listing(self):
        class Link:
            async def get_attribute(self, name):
                return "https://www.xing.com/jobs/external-apply/vgh-example" if name == "href" else None
            async def evaluate(self, _script):
                return [{
                    "text": "Data Scientist Machine Learning Engineer VGH Versicherungen",
                    "targets": ["https://www.xing.com/jobs/external-apply/vgh-example"],
                }]

        class LinkList:
            async def count(self): return 1
            def nth(self, _index): return Link()

        class EmptyList:
            async def count(self): return 0

        class Page:
            url = "https://www.xing.com/jobs/hannover-data-scientist-machine-learning-engineer"
            frames = []
            def get_by_role(self, role, **_kwargs):
                return LinkList() if role == "link" else EmptyList()

        target = await _xing_employer_application_url(
            Page(),
            "https://www.xing.com/jobs/hannover-data-scientist-machine-learning-engineer",
            "Data Scientist/Machine Learning Engineer (m/w/d)",
            "VGH Versicherungen",
        )
        self.assertEqual(target, "https://www.xing.com/jobs/external-apply/vgh-example")

    async def test_xing_employer_button_without_href_is_followed_for_matching_listing(self):
        class Action:
            def __init__(self, page): self.page = page
            async def get_attribute(self, name): return None
            async def evaluate(self, _script):
                return [{
                    "text": "Data Scientist Machine Learning Engineer VGH Versicherungen",
                    "targets": [], "ctaCount": 2,
                }]
            async def is_visible(self): return True
            async def click(self, **_kwargs): self.page.url = "https://careers.vgh.de/data-scientist"

        class ActionList:
            def __init__(self, page): self.page = page
            async def count(self): return 1
            def nth(self, _index): return Action(self.page)

        class Page:
            url = "https://www.xing.com/jobs/hannover-data-scientist-machine-learning-engineer"
            frames = []
            def get_by_role(self, _role, **_kwargs): return ActionList(self)
            async def wait_for_timeout(self, _milliseconds): pass

        page = Page()
        target = await _xing_employer_application_url(
            page,
            page.url,
            "Data Scientist/Machine Learning Engineer (m/w/d)",
            "VGH Versicherungen",
        )
        self.assertEqual(target, "https://careers.vgh.de/data-scientist")

    async def test_xing_employer_handoff_ignores_unrelated_recommendation_card(self):
        class Link:
            async def get_attribute(self, _name):
                return "https://jobs.hensoldt.net/job/123"
            async def evaluate(self, _script):
                return [{
                    "text": "Softwareingenieur für Embedded Software HENSOLDT",
                    "targets": ["https://jobs.hensoldt.net/job/123"],
                }]

        class LinkList:
            async def count(self): return 1
            def nth(self, _index): return Link()

        class EmptyList:
            async def count(self): return 0

        class Page:
            url = "https://www.xing.com/jobs/gilching-software-engineer-robotics-159160293"
            frames = []
            def get_by_role(self, role, **_kwargs):
                return LinkList() if role == "link" else EmptyList()

        page = Page()
        target = await _xing_employer_application_url(
            page,
            page.url,
            "Software Engineer (m/w/d)",
            "Akkodis Germany Tech Experts GmbH",
        )
        self.assertEqual(target, page.url)

    def test_residence_permit_is_selected_only_for_explicit_identity_requests(self):
        with TemporaryDirectory() as temporary:
            permit = Path(temporary) / "permit.pdf"
            permit.write_bytes(b"test")
            profile = {"candidate": {"residence_permit_path": str(permit)}}
            identity_field = type("Field", (), {"kind": "file", "label": "Proof of identity"})()
            work_permit_field = type("Field", (), {"kind": "file", "label": "Upload work permit"})()

            self.assertEqual(map_field(identity_field, profile), (str(permit), "profile"))
            self.assertEqual(map_field(work_permit_field, profile), (None, None))

    def test_additional_attachments_upload_a_requested_example_certificate(self):
        field = type("Field", (), {
            "kind": "file", "label": "Weitere Anhänge (z.B. Zeugnisse oder Zertifikate)", "options": [],
        })()
        with TemporaryDirectory() as temporary:
            certificate = Path(temporary) / "Academic Degree Certificate.pdf"
            certificate.write_bytes(b"test")
            profile = {"candidate": {
                "resume_path": r"C:\docs\CV.pdf",
                "certificate_path": str(certificate),
            }}
            self.assertEqual(map_field(field, profile), (str(certificate), "profile"))

    def test_work_reference_slot_does_not_receive_degree_certificate(self):
        field = type("Field", (), {
            "kind": "file", "label": "Arbeitszeugnis (Optional)", "options": [],
        })()
        with TemporaryDirectory() as temporary:
            certificate = Path(temporary) / "Academic Degree Certificate.pdf"
            certificate.write_bytes(b"test")
            profile = {"candidate": {"certificate_path": str(certificate)}}
            self.assertEqual(map_field(field, profile), (None, None))

    def test_school_certificate_slot_does_not_receive_university_degree_certificate(self):
        field = type("Field", (), {"kind": "file", "label": "Schulzeugnis", "options": []})()
        with TemporaryDirectory() as temporary:
            certificate = Path(temporary) / "Academic Degree Certificate.pdf"
            certificate.write_bytes(b"test")
            profile = {"candidate": {"certificate_path": str(certificate)}}
            self.assertEqual(map_field(field, profile), (None, None))

    def test_anschreiben_field_with_staged_cv_filename_maps_to_cover_letter(self):
        field = type("Field", (), {
            "kind": "file", "label": "Anschreiben / Komplette Unterlagen CV.pdf Datei entfernen",
            "options": [],
        })()
        with TemporaryDirectory() as temporary:
            cover = Path(temporary) / "Cover letter.docx"
            cover.write_bytes(b"test")
            profile = {"candidate": {
                "resume_path": str(Path(temporary) / "CV.pdf"),
                "cover_letter_path": str(cover),
            }}
            self.assertEqual(map_field(field, profile), (str(cover), "profile"))

    def test_german_application_documents_field_uploads_the_cv(self):
        field = type("Field", (), {
            "kind": "file", "label": "Bewerbungsdokumente*", "options": [],
        })()
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "CV.pdf"
            path.write_bytes(b"test")
            self.assertEqual(
                map_field(field, {"candidate": {"resume_path": str(path)}}),
                (str(path), "profile"),
            )

    def test_german_cover_letter_field_uses_the_approved_template_text(self):
        field = type("Field", (), {"kind": "textarea", "label": "Anschreiben", "options": []})()
        profile = {"answers": {"custom": [{
            "match": r"cover.?letter|motivation letter|anschreiben|motivationsschreiben",
            "answer": "Approved tailored letter text",
        }]}}

        self.assertEqual(
            map_field(field, profile),
            ("Approved tailored letter text", "profile"),
        )

    def test_german_application_labels_and_submit_control_are_supported(self):
        field = type("Field", (), {"kind": "text", "label": "Vorname", "options": []})()
        self.assertEqual(
            map_field(field, {"candidate": {"first_name": "Alex"}}),
            ("Alex", "profile"),
        )
        self.assertRegex("Bewerbung absenden", SUBMIT_RX)

        language_field = type("Field", (), {
            "kind": "select", "label": "Welches Sprachniveau in Deutsch bringst du mit?", "options": [],
        })()
        self.assertEqual(
            map_field(language_field, {"candidate": {"languages": [
                {"language": "German", "level": "B1 (continuing lessons)"},
            ]}}),
            ("B1", "profile"),
        )
        self.assertEqual(
            map_field(
                type("Field", (), {"kind": "select", "label": "Wie gut ist dein Deutsch?", "options": []})(),
                {"candidate": {"languages": [{"language": "German", "level": "B1 CEFR Level"}]}},
            ),
            ("B1", "profile"),
        )

    def test_salutation_requires_an_explicit_confirmed_preference(self):
        field = type("Field", (), {
            "kind": "select", "label": "Anrede *",
            "options": [("Bitte auswählen", ""), ("Herr", "mr"), ("Frau", "ms")],
        })()
        self.assertEqual(map_field(field, {"candidate": {"gender": "Female"}}), (None, "sensitive-missing"))
        self.assertEqual(map_field(field, {"candidate": {"salutation": "Frau"}}), ("Frau", "profile"))
        self.assertEqual(map_field(field, {"candidate": {}}), (None, "sensitive-missing"))

    def test_birth_date_uses_confirmed_profile_value(self):
        field = type("Field", (), {
            "kind": "text", "label": "Geburtsdatum (TT.MM.JJJJ) *", "options": [], "required": True,
        })()
        self.assertEqual(
            map_field(field, {"date_of_birth": "1990-01-01"}),
            ("01.01.1990", "profile"),
        )

    def test_salary_mapping_uses_confirmed_monthly_amount_and_annualizes_only_when_asked(self):
        profile = {"work": {"salary_monthly_amount": "3500"}}
        monthly = type("Field", (), {
            "kind": "text", "label": "Monatliche Gehaltsvorstellung brutto in EUR", "options": [],
        })()
        annual = type("Field", (), {
            "kind": "text", "label": "Wie hoch ist Ihr erwartetes Bruttojahresgehalt in EUR?", "options": [],
        })()

        self.assertEqual(map_field(monthly, profile), ("3500", "profile"))
        self.assertEqual(map_field(annual, profile), ("42000", "profile"))

        annual_pa = type("Field", (), {
            "kind": "text", "label": "Gehaltswunsch p.a. (nur Zahl)", "options": [],
        })()
        self.assertEqual(map_field(annual_pa, profile), ("42000", "profile"))

    def test_salary_mapping_does_not_put_prose_into_a_numeric_field(self):
        field = type("Field", (), {
            "kind": "text", "label": "Expected annual salary", "options": [],
        })()
        self.assertEqual(
            map_field(field, {"work": {"salary_expectation": "€3,500 gross per month minimum"}}),
            (None, "sensitive-missing"),
        )

    def test_required_german_application_consent_is_mapped_but_optional_consent_is_not(self):
        label = "Ich stimme zu, dass meine personenbezogenen Daten für diese Bewerbung verarbeitet werden."
        required = type("Field", (), {"kind": "checkbox", "label": label, "required": True, "options": []})()
        optional = type("Field", (), {"kind": "checkbox", "label": label, "required": False, "options": []})()
        german_data_use = type("Field", (), {
            "kind": "checkbox",
            "label": "Ich willige der Erhebung, Verarbeitung und Nutzung meiner personenbezogenen Daten ein.",
            "required": True, "options": [],
        })()
        self.assertEqual(map_field(required, {}), ("Yes", "profile"))
        self.assertEqual(map_field(german_data_use, {}), ("Yes", "profile"))
        self.assertEqual(map_field(optional, {}), (None, None))

    def test_required_non_privacy_attestation_is_not_assumed(self):
        field = type("Field", (), {
            "kind": "checkbox", "label": "I confirm I hold a valid driving license.",
            "required": True, "options": [],
        })()
        self.assertEqual(map_field(field, {}), (None, None))

    def test_german_how_heard_field_uses_the_known_listing_source(self):
        field = type("Field", (), {
            "kind": "select", "label": "Wie bist du auf die Stelle aufmerksam geworden? *", "options": [],
        })()
        self.assertEqual(
            map_field(field, {"work": {"how_heard": "Xing"}}),
            ("Xing", "profile"),
        )

    def test_earliest_start_date_uses_the_confirmed_availability(self):
        field = type("Field", (), {
            "kind": "text", "label": "Was ist dein frühstmöglicher Einstiegstermin? *", "options": [],
        })()
        self.assertEqual(
            map_field(field, {"work": {"notice_period": "Immediately"}}),
            ("Immediately", "profile"),
        )

    def test_immediately_maps_to_today_for_native_earliest_start_date(self):
        from datetime import date
        field = type("Field", (), {
            "kind": "date", "label": "What is your earliest possible start date? *", "options": [],
        })()
        self.assertEqual(
            map_field(field, {"work": {"notice_period": "Immediately"}}),
            (date.today().isoformat(), "profile"),
        )

    def test_frame_fields_use_the_parent_page_for_keyboard_actions(self):
        page = object()
        frame = type("Frame", (), {"page": page})()
        field = type("Field", (), {"page": frame})()
        self.assertIs(_page_for_field(field), page)

    async def test_wizard_advances_through_continue_before_single_confirmed_submit(self):
        page = WizardPage()
        continue_action = WizardAction(page, "Continue")
        submit_action = WizardAction(page, "Submit application")

        async def find_action(_page, pattern):
            if pattern is form_apply.SUBMIT_RX:
                return submit_action if page.step else None
            return continue_action if page.step == 0 else None

        with (
            patch.object(form_apply, "goto_application", new_callable=AsyncMock),
            patch.object(form_apply, "fill_saved_credentials", new_callable=AsyncMock, return_value=(False, None)),
            patch.object(form_apply.common, "discover", new_callable=AsyncMock, return_value=[object()]),
            patch.object(form_apply, "fill_fields", new_callable=AsyncMock, return_value=([], [], 1.0)),
            patch.object(form_apply, "detect_blockers", new_callable=AsyncMock, return_value=None),
            patch.object(form_apply, "_find_action", side_effect=find_action),
        ):
            result = await form_apply.run(
                page, page.url, "custom", {}, {}, "unused.png", live=True,
            )

        self.assertEqual(result["status"], "submitted", result)
        self.assertEqual(page.clicks, ["Continue", "Submit application"])

    async def test_incomplete_required_field_is_refilled_before_submit(self):
        page = WizardPage()
        submit_action = WizardAction(page, "Submit application")
        field = SimpleNamespace(
            required=True,
            kind="text",
            label="Email *",
            handle=SimpleNamespace(evaluate=AsyncMock(side_effect=[
                {"empty": True}, {"empty": False}, {"empty": False},
            ])),
        )

        async def find_action(_page, _pattern):
            return submit_action

        with (
            patch.object(form_apply, "goto_application", new_callable=AsyncMock),
            patch.object(form_apply, "fill_saved_credentials", new_callable=AsyncMock, return_value=(False, None)),
            patch.object(form_apply.common, "discover", new_callable=AsyncMock, return_value=[field]),
            patch.object(form_apply, "fill_fields", new_callable=AsyncMock, side_effect=[
                ([], [("Email *", "fill-error: value did not persist")], 1.0),
                ([("Email *", "profile")], [], 1.0),
            ]) as fill_fields,
            patch.object(form_apply, "detect_blockers", new_callable=AsyncMock, return_value=None),
            patch.object(form_apply, "_find_action", side_effect=find_action),
        ):
            result = await form_apply.run(
                page, page.url, "custom", {}, {}, "unused.png", live=True,
            )

        self.assertEqual(result["status"], "submitted")
        self.assertEqual(fill_fields.await_count, 2)
        self.assertEqual(page.clicks, ["Submit application"])

    async def test_required_field_retry_recovers_after_a_no_progress_pass(self):
        page = WizardPage()
        submit_action = WizardAction(page, "Submit application")
        field = SimpleNamespace(
            required=True,
            kind="text",
            label="Email *",
            handle=SimpleNamespace(evaluate=AsyncMock(side_effect=[
                {"empty": True}, {"empty": True}, {"empty": False}, {"empty": False},
            ])),
        )

        async def find_action(_page, _pattern):
            return submit_action

        with (
            patch.object(form_apply, "goto_application", new_callable=AsyncMock),
            patch.object(form_apply, "fill_saved_credentials", new_callable=AsyncMock, return_value=(False, None)),
            patch.object(form_apply.common, "discover", new_callable=AsyncMock, return_value=[field]),
            patch.object(form_apply, "fill_fields", new_callable=AsyncMock, side_effect=[
                ([], [("Email *", "fill-error: transient validation delay")], 1.0),
                ([], [("Email *", "fill-error: transient validation delay")], 1.0),
                ([("Email *", "profile")], [], 1.0),
            ]) as fill_fields,
            patch.object(form_apply, "detect_blockers", new_callable=AsyncMock, return_value=None),
            patch.object(form_apply, "_find_action", side_effect=find_action),
        ):
            result = await form_apply.run(
                page, page.url, "custom", {}, {}, "unused.png", live=True,
            )

        self.assertEqual(result["status"], "submitted")
        self.assertEqual(fill_fields.await_count, 3)
        self.assertEqual(page.clicks, ["Submit application"])

    async def test_unchanged_required_gap_stops_after_bounded_retry_passes(self):
        page = WizardPage()
        field = SimpleNamespace(
            required=True,
            kind="text",
            label="Earliest start date *",
            handle=SimpleNamespace(evaluate=AsyncMock(return_value={"empty": True})),
        )

        with (
            patch.object(form_apply, "goto_application", new_callable=AsyncMock),
            patch.object(form_apply, "fill_saved_credentials", new_callable=AsyncMock, return_value=(False, None)),
            patch.object(form_apply.common, "discover", new_callable=AsyncMock, return_value=[field]),
            patch.object(form_apply, "fill_fields", new_callable=AsyncMock, return_value=(
                [], [(field.label, "no confirmed answer or value did not persist")], 1.0,
            )) as fill_fields,
            patch.object(form_apply, "detect_blockers", new_callable=AsyncMock, return_value=None),
        ):
            result = await form_apply.run(
                page, page.url, "custom", {}, {}, "unused.png", live=True,
            )

        self.assertEqual(result["status"], "exception")
        self.assertEqual(result["reason"], "required-fields-unresolved")
        self.assertIn("Earliest start date", result["detail"])
        self.assertEqual(fill_fields.await_count, 5)
        self.assertEqual(page.clicks, [])

    async def test_submit_validation_errors_trigger_a_refill_and_safe_retry(self):
        page = WizardPage()
        page.validation_on_first_submit = True
        submit_action = WizardAction(page, "Submit application")
        empty_checkbox = SimpleNamespace(
            required=False,
            kind="checkbox",
            label="Ich stimme der Verarbeitung personenbezogener Daten zu",
            options=[],
            handle=SimpleNamespace(is_checked=AsyncMock(return_value=True)),
        )
        required_checkbox = SimpleNamespace(
            required=True,
            kind="checkbox",
            label="Ich stimme der Verarbeitung personenbezogener Daten zu",
            options=[],
            handle=empty_checkbox.handle,
        )
        discovery_calls = 0

        async def discover(_frame):
            nonlocal discovery_calls
            discovery_calls += 1
            return [empty_checkbox] if discovery_calls == 1 else [required_checkbox]

        async def find_action(_page, pattern):
            return submit_action if pattern is form_apply.SUBMIT_RX else None

        with (
            patch.object(form_apply, "goto_application", new_callable=AsyncMock),
            patch.object(form_apply, "fill_saved_credentials", new_callable=AsyncMock, return_value=(False, None)),
            patch.object(form_apply.common, "discover", new_callable=AsyncMock, side_effect=discover),
            patch.object(form_apply, "fill_fields", new_callable=AsyncMock, side_effect=[
                ([], [], 1.0),
                ([ (required_checkbox.label, "profile") ], [], 1.0),
                ([ (required_checkbox.label, "profile") ], [], 1.0),
            ]) as fill_fields,
            patch.object(form_apply, "detect_blockers", new_callable=AsyncMock, return_value=None),
            patch.object(form_apply, "_find_action", side_effect=find_action),
        ):
            result = await form_apply.run(
                page, page.url, "custom", {}, {}, "unused.png", live=True,
            )

        self.assertEqual(result["status"], "submitted", result)
        self.assertEqual(page.submit_attempts, 2)
        self.assertEqual(fill_fields.await_count, 3)

    async def test_required_field_retry_continues_past_three_progressing_passes(self):
        page = WizardPage()
        submit_action = WizardAction(page, "Submit application")
        field = SimpleNamespace(
            required=True,
            kind="text",
            label="Email *",
            handle=SimpleNamespace(evaluate=AsyncMock(side_effect=[
                {"empty": True}, {"empty": True}, {"empty": True},
                {"empty": False}, {"empty": False},
            ])),
        )

        async def find_action(_page, _pattern):
            return submit_action

        with (
            patch.object(form_apply, "goto_application", new_callable=AsyncMock),
            patch.object(form_apply, "fill_saved_credentials", new_callable=AsyncMock, return_value=(False, None)),
            patch.object(form_apply.common, "discover", new_callable=AsyncMock, return_value=[field]),
            patch.object(form_apply, "fill_fields", new_callable=AsyncMock, side_effect=[
                ([ ("Email *", "profile-1") ], [], 1.0),
                ([ ("Email *", "profile-2") ], [], 1.0),
                ([ ("Email *", "profile-3") ], [], 1.0),
                ([ ("Email *", "profile-4") ], [], 1.0),
            ]) as fill_fields,
            patch.object(form_apply, "detect_blockers", new_callable=AsyncMock, return_value=None),
            patch.object(form_apply, "_find_action", side_effect=find_action),
        ):
            result = await form_apply.run(
                page, page.url, "custom", {}, {}, "unused.png", live=True,
            )

        self.assertEqual(result["status"], "submitted")
        self.assertEqual(fill_fields.await_count, 4)
        self.assertEqual(page.clicks, ["Submit application"])

    async def test_captcha_failure_after_submit_is_manual_not_success(self):
        page = WizardPage()
        page.captcha_failure = True
        submit_action = WizardAction(page, "Submit application")

        async def find_action(_page, pattern):
            return submit_action if pattern is form_apply.SUBMIT_RX else None

        with (
            patch.object(form_apply, "goto_application", new_callable=AsyncMock),
            patch.object(form_apply, "fill_saved_credentials", new_callable=AsyncMock, return_value=(False, None)),
            patch.object(form_apply.common, "discover", new_callable=AsyncMock, return_value=[object()]),
            patch.object(form_apply, "fill_fields", new_callable=AsyncMock, return_value=([("name", "profile")], [], 1.0)),
            patch.object(form_apply, "detect_blockers", new_callable=AsyncMock, return_value=None),
            patch.object(form_apply, "_find_action", side_effect=find_action),
        ):
            result = await form_apply.run(
                page, page.url, "custom", {}, {}, "unused.png", live=True,
            )

        self.assertEqual(result["status"], "exception")
        self.assertEqual(result["reason"], "captcha-needs-human")
        self.assertIn("No application confirmation", result["detail"])

    async def test_visible_captcha_stops_retry_loop_after_filling_form(self):
        page = WizardPage()
        field = SimpleNamespace(required=False, kind="text", label="Name")
        submit_action = WizardAction(page, "Submit application")

        async def find_action(_page, pattern):
            return submit_action if pattern is form_apply.SUBMIT_RX else None

        with (
            patch.object(form_apply, "goto_application", new_callable=AsyncMock),
            patch.object(form_apply, "fill_saved_credentials", new_callable=AsyncMock, return_value=(False, None)),
            patch.object(form_apply.common, "discover", new_callable=AsyncMock, return_value=[field]),
            patch.object(form_apply, "fill_fields", new_callable=AsyncMock, return_value=([("Name", "profile")], [], 1.0)) as fill_fields,
            patch.object(form_apply, "detect_blockers", new_callable=AsyncMock, return_value="captcha-challenge"),
            patch.object(form_apply, "_find_action", side_effect=find_action),
        ):
            result = await form_apply.run(
                page, page.url, "custom", {}, {}, "unused.png", live=True,
            )

        self.assertEqual(result["status"], "exception")
        self.assertEqual(result["reason"], "captcha-needs-human")
        self.assertEqual(fill_fields.await_count, 1)
        self.assertEqual(page.clicks, [])

    def test_confirmed_visa_and_employment_preferences_map_without_guessing(self):
        profile = {"work": {
            "visa_status": "Job seeker visa, Temporary Permit Type A",
            "employment_types": ["full-time", "part-time"],
        }}
        visa_field = type("Field", (), {"kind": "text", "label": "Visa status", "options": []})()
        schedule_field = type("Field", (), {
            "kind": "select", "label": "Employment type",
            "options": [("Part-time", "part"), ("Full-time", "full")],
        })()

        self.assertEqual(map_field(visa_field, profile), ("Job seeker visa, Temporary Permit Type A", "sensitive"))
        self.assertEqual(map_field(schedule_field, profile), ("Full-time", "profile"))

    def test_confirmed_work_authorization_maps_to_yes_for_a_yes_no_question(self):
        field = type("Field", (), {
            "kind": "radio-group", "label": "Are you legally authorized to work in Germany?", "options": [],
        })()
        profile = {"work": {
            "visa_status": "Job seeker visa, Temporary Permit Type A",
            "work_authorization": "Synthetic profile confirms full-time and part-time work authorization in the example region.",
        }}
        self.assertEqual(map_field(field, profile), ("Yes", "sensitive"))

    def test_work_authorization_status_uses_confirmed_visa_not_unrestricted_work(self):
        profile = {"work": {
            "visa_status": "Job seeker visa, Temporary Permit Type A",
            "work_authorization": "Synthetic profile confirms full-time and part-time work authorization in the example region.",
        }}
        status = type("Field", (), {
            "kind": "select", "label": "What is your work authorization status for Germany?",
            "options": [
                ("I can work here without any restrictions", "unrestricted"),
                ("I have a Temporary Permit Type A which allows work", "temporary-work-visa"),
            ],
        })()
        misleading_only = type("Field", (), {
            "kind": "select", "label": "What is your work authorization status for Germany?",
            "options": [("I can work here without any restrictions", "unrestricted")],
        })()

        self.assertEqual(
            map_field(status, profile),
            ("I have a Temporary Permit Type A which allows work", "sensitive"),
        )
        self.assertEqual(map_field(misleading_only, profile), (None, "sensitive-missing"))

    def test_job_seeker_visa_maps_to_limited_time_status_when_that_is_the_form_choice(self):
        profile = {"work": {
            "visa_status": "Job seeker visa, Temporary Permit Type A",
            "work_authorization": "Synthetic profile confirms full-time and part-time work authorization in the example region.",
        }}
        field = type("Field", (), {
            "kind": "select", "label": "What is your work authorization status for Germany?",
            "options": [
                ("I can work here without any restrictions", "unrestricted"),
                ("I can work here, but only for a limited time", "limited"),
                ("I can work here, but only for my current employer", "current-employer"),
                ("I can't work here yet", "no-work"),
            ],
        })()
        self.assertEqual(
            map_field(field, profile),
            ("I can work here, but only for a limited time", "sensitive"),
        )

    def test_flat_confirmed_profile_values_map_for_visa_robot_years_and_german_country(self):
        profile = {
            "visa_status": "Job seeker visa, Temporary Permit Type A",
            "work_authorization": "Synthetic profile confirms full-time and part-time work authorization in the example region.",
            "robot_imitation_learning_years": 2,
            "country": "Germany",
        }
        visa = type("Field", (), {
            "kind": "select", "label": "What is your work authorization status for Germany?",
            "options": [
                ("I can work here without any restrictions", "unrestricted"),
                ("I can work here, but only for a limited time", "limited"),
                ("I can work here, but only for my current employer", "current"),
                ("I can't work here yet", "none"),
            ],
        })()
        experience = type("Field", (), {
            "kind": "select",
            "label": "How many years of professional experience do you have in imitation or reinforcement learning on real robots?",
            "options": [("No professional experience", "none"), ("1 year", "1")],
        })()
        country = type("Field", (), {
            "kind": "select", "label": "Land", "options": [("Deutschland", "DE"), ("Ägypten", "EG")],
        })()
        address = type("Field", (), {
            "kind": "text", "label": "Straße und Hausnummer *", "options": [],
        })()
        self.assertEqual(map_field(visa, profile), ("I can work here, but only for a limited time", "sensitive"))
        self.assertEqual(map_field(experience, profile), (None, "sensitive-missing"))
        self.assertEqual(map_field(country, profile), ("Deutschland", "profile"))
        self.assertEqual(map_field(address, {"candidate": {"street": "Example Street", "house_number": "14"}}),
                         ("Example Street 14", "profile"))

    def test_custom_work_permit_select_maps_to_temporary_option_from_confirmed_job_seeker_status(self):
        profile = {
            "visa_status": "Job seeker visa, Temporary Permit Type A",
            "work_authorization": "Synthetic profile confirms full-time and part-time work authorization in the example region.",
        }
        field = type("Field", (), {
            "kind": "select", "label": "Arbeitserlaubnis", "options": [
                ("EU mit unbefristeter Arbeitserlaubnis", "eu-perm"),
                ("EU mit befristeter Arbeitserlaubnis", "eu-temp"),
                ("Nicht EU mit unbefristeter Arbeitserlaubnis", "non-eu-perm"),
                ("Nicht EU mit befristeter Arbeitserlaubnis", "non-eu-temp"),
            ],
        })()
        self.assertEqual(map_field(field, profile), (None, "sensitive-missing"))

    def test_birthplace_uses_the_user_confirmed_value(self):
        field = type("Field", (), {"kind": "text", "label": "Geburtsort *", "options": []})()
        self.assertEqual(
            map_field(field, {"candidate": {"birthplace": "Example City, Example Country"}}),
            ("Example City, Example Country", "profile"),
        )

    def test_relocation_answer_is_limited_to_confirmed_full_time_listings(self):
        field = type("Field", (), {
            "kind": "radio-group", "label": "Are you willing to relocate to Munich?",
            "options": [("Yes", "yes"), ("No", "no")],
        })()
        full_time = {"work": {
            "relocation_preference": "Test profile is open to relocating for full-time work.",
            "listing_employment_type": "Full-time",
        }}
        part_time = {"work": {
            "relocation_preference": "Test profile is open to relocating for full-time work.",
            "listing_employment_type": "Part-time",
        }}
        self.assertEqual(map_field(field, full_time), ("Yes", "profile"))
        self.assertEqual(map_field(field, part_time), (None, "sensitive-missing"))

    def test_robot_imitation_experience_requires_an_explicit_confirmed_fact(self):
        field = type("Field", (), {
            "kind": "select",
            "label": "How many years of professional experience do you have in imitation or reinforcement learning on real robots?",
            "options": [("0", "0"), ("1", "1"), ("2", "2"), ("3+", "3")],
        })()
        self.assertEqual(map_field(field, {"work": {"professional_pytorch_experience_years": 7}}),
                         (None, "sensitive-missing"))
        self.assertEqual(map_field(field, {"work": {"robot_imitation_learning_years": 2}}),
                         ("2", "profile"))
        no_experience = type("Field", (), {
            "kind": "select", "label": field.label,
            "options": [("No professional experience", "none"), ("1 year", "1")],
        })()
        self.assertEqual(
            map_field(no_experience, {"work": {"robot_imitation_learning_years": 2}}),
            (None, "sensitive-missing"),
        )

    def test_llm_does_not_answer_generic_placeholders_or_infer_robot_learning_years(self):
        for label in ("Please select", "Please enter a number"):
            self.assertIsNone(form_llm.answer_question(label, "select", [], {}, {}).get("answer"))
        question = "How many years of professional experience in reinforcement learning on real robots?"
        self.assertIsNone(form_llm.answer_question(
            question, "select", [("3 years", "3")],
            {"work": {"professional_pytorch_experience_years": 7}}, {},
        ).get("answer"))

    def test_immediate_start_maps_only_to_an_immediate_option(self):
        field = type("Field", (), {
            "kind": "select", "label": "When can you start?",
            "options": [("Within one month", "month"), ("Immediately", "now")],
        })()
        no_immediate_option = type("Field", (), {
            "kind": "select", "label": "When can you start?",
            "options": [("Within one month", "month"), ("Within three months", "quarter")],
        })()
        profile = {"work": {"notice_period": "Immediately"}}

        self.assertEqual(map_field(field, profile), ("Immediately", "profile"))
        self.assertEqual(map_field(no_immediate_option, profile), (None, "sensitive-missing"))

    def test_confirmed_country_maps_to_xing_residence_country(self):
        field = type("Field", (), {
            "kind": "select", "label": "Which country do you live in?", "options": [],
        })()
        self.assertEqual(
            map_field(field, {"candidate": {"country": "Germany", "location": "Example City"}}),
            ("Germany", "profile"),
        )

    def test_german_city_labels_use_confirmed_candidate_location(self):
        profile = {"candidate": {"location": "Example City, Germany"}}
        for label in ("Ort *", "Stadt", "Wohnort"):
            field = type("Field", (), {"kind": "text", "label": label, "options": []})()
            with self.subTest(label=label):
                self.assertEqual(map_field(field, profile), ("Example City, Germany", "profile"))

    def test_optional_talent_pool_consent_is_declined(self):
        field = type("Field", (), {
            "kind": "radio-group",
            "label": "I want to join the talent pool for recommendations for other suitable jobs",
            "required": False,
            "options": [("Yes, I want to join", "yes"), ("No, I do not want to join", "no")],
        })()
        self.assertEqual(map_field(field, {}), ("No, I do not want to join", "profile"))

    def test_xing_next_step_stall_is_retryable_not_candidate_input(self):
        self.assertTrue(_retryable_form_stall(
            "required-fields-unresolved",
            "The application form did not advance after the next-step control was clicked.",
        ))
        self.assertFalse(_retryable_form_stall(
            "required-fields-unresolved", "Which country do you live in?",
        ))

    def test_xing_german_phone_drops_prefix_when_country_code_is_separate(self):
        profile = {"candidate": {"phone": "+49 152 2239656", "country": "Germany"}}
        adapted = _profile_for_form_page(
            profile,
            "https://www.xing.com/jobs/custom-apply/example",
            "Country code Germany (+49) Phone number",
        )
        self.assertEqual(adapted["candidate"]["phone"], "1522239656")
        self.assertEqual(profile["candidate"]["phone"], "+49 152 2239656")

    def test_phone_prefix_is_preserved_outside_xing_with_separate_country_code(self):
        profile = {"candidate": {"phone": "+49 152 2239656"}}
        adapted = _profile_for_form_page(
            profile,
            "https://jobs.example.com/apply",
            "Germany (+49)",
        )
        self.assertIs(adapted, profile)


class AgentApplyAsyncLLMTests(unittest.IsolatedAsyncioTestCase):
    async def test_sync_llm_question_does_not_block_browser_event_loop(self):
        finished = threading.Event()
        heartbeat_ran_before_llm_finished = False

        def slow_answer(*_args):
            time.sleep(0.08)
            finished.set()
            return {"answer": None, "confidence": 0.0, "reason": "unknown"}

        async def heartbeat():
            nonlocal heartbeat_ran_before_llm_finished
            await asyncio.sleep(0.005)
            heartbeat_ran_before_llm_finished = not finished.is_set()

        field = SimpleNamespace(
            kind="text", label="Unmapped required field", required=True, options=[],
        )
        page = SimpleNamespace(frames=[object()], wait_for_timeout=AsyncMock())
        profile = {"candidate": {}, "work": {}, "answers": {}, "policy": {"min_confidence": 0.85}}
        with (
            patch.object(form_apply.llm, "answer_question", side_effect=slow_answer),
            patch.object(
                form_apply.common, "clear_staged_additional_attachments",
                new=AsyncMock(return_value=True),
            ),
        ):
            await asyncio.gather(
                form_apply.fill_fields(page, [field], profile, {}), heartbeat(),
            )

        self.assertTrue(heartbeat_ran_before_llm_finished)


class AgentApplyNoFormBlockerTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_form_captcha_is_classified_as_manual_action(self):
        page = SimpleNamespace(
            frames=[object()],
            url="https://jobs.example.test/apply",
            content=AsyncMock(return_value=""),
            evaluate=AsyncMock(return_value=None),
        )
        with (
            patch.object(form_apply, "goto_application", new=AsyncMock()),
            patch.object(form_apply, "fill_saved_credentials", new=AsyncMock(return_value=(False, None))),
            patch.object(form_apply.common, "discover", new=AsyncMock(return_value=[])),
            patch.object(form_apply, "detect_blockers", new=AsyncMock(return_value="captcha-challenge")),
        ):
            result = await form_apply.run(
                page,
                page.url,
                "generic",
                {"candidate": {}, "work": {}, "policy": {"min_confidence": 0.85}},
                {"company": "Example", "title": "Engineer"},
                "unused.png",
            )

        self.assertEqual(result["reason"], "captcha-needs-human")
        self.assertIn("No application was submitted", result["detail"])


class AgentApplyBrowserCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_browser_is_forced_closed_when_context_cleanup_hangs(self):
        class Browser:
            def __init__(self):
                self.closed = False

            async def close(self):
                self.closed = True

        class Context:
            def __init__(self):
                self.browser = Browser()

            async def close(self):
                await asyncio.Future()

        context = Context()
        await _close_browser_context(context, timeout=0.01)
        self.assertTrue(context.browser.closed)


if __name__ == "__main__":
    unittest.main()
