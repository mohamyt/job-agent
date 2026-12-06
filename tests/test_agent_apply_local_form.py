import asyncio
import re
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "job_applier" / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

from job_agent_vendor.forms.apply import (
    CONTINUE_RX,
    SUBMIT_RX,
    _find_action,
    _xing_profile_creation_required,
    fill_fields,
    goto_application,
    run,
)
from job_agent_vendor.forms.common import (
    clear_staged_additional_attachments,
    clear_unmapped_file,
    dismiss_optional_cookie_banner,
    discover,
    Field,
    fill_field,
    map_field,
    pick_combobox_option,
    retag,
)


class AgentApplyLocalFormTests(unittest.TestCase):
    def test_xing_placeholder_button_is_discovered_and_selects_zero_experience(self):
        async def exercise():
            from playwright.async_api import async_playwright

            html = """<!doctype html><html><body><form>
            <div><p>How many years of professional experience do you have in imitation or reinforcement learning on real robots?</p>
              <button id="experience" type="button" onkeydown="if(event.key==='ArrowDown') document.querySelector('#options').style.display='block'">Please select</button>
              <div id="options" role="listbox" style="display:none">
                <div role="option" onclick="document.querySelector('#experience').textContent='No professional experience'; document.querySelector('#options').style.display='none'">No professional experience</div>
                <div role="option">1 year</div>
              </div>
            </div></form></body></html>"""
            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"),
                    Path(r"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(html)
                fields = await discover(page)
                experience = next(field for field in fields if "imitation or reinforcement" in field.label)
                self.assertEqual(experience.kind, "select")
                await fill_field(experience, "No professional experience")
                self.assertEqual(await page.locator("#experience").inner_text(), "No professional experience")
                await browser.close()

        asyncio.run(exercise())

    def test_native_select_option_uses_dom_options_without_custom_popup(self):
        async def exercise():
            from playwright.async_api import async_playwright
            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"),
                    Path(r"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content('''<form><label for="status">Work authorization status</label>
                  <select id="status"><option value="">Please select</option>
                    <option value="limited">I can work here, but only for a limited time</option>
                    <option value="none">I can't work here yet</option></select></form>''')
                field = next(item for item in await discover(page) if item.label == "Work authorization status")
                chosen = await pick_combobox_option(field, re.compile(r"limited time", re.I))
                self.assertEqual(chosen, "I can work here, but only for a limited time")
                self.assertEqual(await page.locator("#status").input_value(), "limited")
                await browser.close()
        asyncio.run(exercise())

    def test_combobox_option_lookup_ignores_matching_navigation_items(self):
        async def exercise():
            from playwright.async_api import async_playwright

            html = """<!doctype html><html><body>
            <nav><ul><li id="nav-b1" onclick="window.chosen='nav'">B1</li></ul></nav>
            <form><label for="level">German level *</label>
              <input id="level" role="combobox" onclick="document.querySelector('#choices').style.display='block'">
              <ul id="choices" style="display:none">
                <li id="choice-b1" onclick="window.chosen='dropdown'">B1</li>
              </ul>
            </form>
            </body></html>"""
            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(html)
                field = Field(page.locator("#level"), "select", "German level *", True)
                field.page = page
                selected = await pick_combobox_option(field, re.compile(r"^B1$", re.I))
                self.assertEqual(selected, "B1")
                self.assertEqual(await page.evaluate("window.chosen"), "dropdown")
                await browser.close()

    def test_xing_review_action_is_intermediate_not_final_submission(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content('<button>Review your application</button>')
                action = await _find_action(page, CONTINUE_RX)
                self.assertIsNotNone(action)
                self.assertEqual((await action.inner_text()).strip(), "Review your application")
                self.assertFalse(CONTINUE_RX.search("Submit application"))
                await browser.close()

        asyncio.run(exercise())

    def test_xing_profile_creation_gate_pauses_before_apply(self):
        page_text = (
            "By submitting my application, I consent to a XING profile being created "
            "for me based on my CV data."
        )
        self.assertTrue(_xing_profile_creation_required("https://www.xing.com/jobs/apply/123", page_text))
        self.assertFalse(_xing_profile_creation_required("https://jobs.example.com/apply", page_text))
        self.assertTrue(SUBMIT_RX.search("Apply"))

    def test_german_apply_button_opens_the_application_form(self):
        async def exercise():
            from playwright.async_api import async_playwright

            html = """<!doctype html><html><body>
            <button type="button" onclick="document.body.innerHTML='<form><label for=mail>E-Mail *</label><input id=mail type=email required></form>'">Jetzt bewerben</button>
            </body></html>"""
            async with async_playwright() as playwright:
                try:
                    candidates = (
                        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                    )
                    executable = next((path for path in candidates if path.is_file()), None)
                    options = {"headless": True}
                    if executable:
                        options["executable_path"] = str(executable)
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                url = "data:text/html," + quote(html)
                await page.goto(url)
                await goto_application(page, url, "generic")
                fields = await discover(page)
                self.assertEqual([field.label for field in fields], ["E-Mail *"])
                await browser.close()

        asyncio.run(exercise())

    def test_explicit_application_form_button_opens_the_form(self):
        async def exercise():
            from playwright.async_api import async_playwright

            html = """<!doctype html><html><body>
            <button type="button" onclick="document.body.innerHTML='<form><label for=mail>E-Mail *</label><input id=mail type=email required></form>'">Bewerbungsformular ausfüllen</button>
            </body></html>"""
            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                url = "data:text/html," + quote(html)
                await page.goto(url)
                await goto_application(page, url, "generic")
                fields = await discover(page)
                self.assertEqual([field.label for field in fields], ["E-Mail *"])
                await browser.close()

        asyncio.run(exercise())

    def test_unlabeled_email_control_uses_confirmed_candidate_email(self):
        value, source = map_field(
            Field(None, "email", "", True),
            {"candidate": {"email": "candidate+ajob@example.com"}},
        )
        self.assertEqual((value, source), ("candidate+ajob@example.com", "profile"))

    def test_confirmed_monthly_salary_converts_for_annual_gross_label(self):
        profile = {"work": {"salary_monthly_amount": 3500}}
        annual = Field(None, "text", "Gehaltsvorstellung (Gesamtjahresbrutto in €)", True)
        monthly = Field(None, "text", "Gehaltsvorstellung (brutto monatlich)", True)
        self.assertEqual(map_field(annual, profile), ("42000", "profile"))
        self.assertEqual(map_field(monthly, profile), ("3500", "profile"))

    def test_country_of_residence_uses_country_from_confirmed_cv_location(self):
        value, source = map_field(
            Field(None, "select", "Which country do you live in?", True),
            {"candidate": {"location": "Example City, Bavaria, Germany"}},
        )
        self.assertEqual((value, source), ("Germany", "profile"))

    def test_jobbezeichnung_uses_the_current_sheet_job_title(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<label for="job-title">Jobbezeichnung(en) *</label>'
                    '<input id="job-title" required>'
                )
                fields = await discover(page)
                filled, unmapped, _confidence = await fill_fields(
                    page,
                    fields,
                    {"candidate": {}, "work": {}, "answers": {"custom": []},
                     "policy": {"min_confidence": 0.85}},
                    {"company": "SOMI", "title": "Robotics Engineer", "description": ""},
                )
                self.assertFalse(unmapped)
                self.assertIn(("Jobbezeichnung(en) *", "job"), filled)
                self.assertEqual(await page.locator("#job-title").input_value(), "Robotics Engineer")
                await browser.close()

        asyncio.run(exercise())

    def test_file_field_keeps_an_explicit_id_label(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<label for="identity">Upload your ID</label>'
                    '<input id="identity" type="file">'
                )
                fields = await discover(page)
                self.assertEqual(len(fields), 1)
                self.assertEqual(fields[0].label, "Upload your ID")
                self.assertFalse(fields[0].required)
                await browser.close()

        asyncio.run(exercise())

    def test_local_greenhouse_style_form_fills_and_requires_site_confirmation(self):
        async def exercise():
            from playwright.async_api import async_playwright

            html = """<!doctype html><html><body>
            <form>
              <label for="name">Full Name</label><input id="name" required>
              <label for="email">Email</label><input id="email" type="email" required>
              <button type="button" onclick="document.body.innerHTML='<h1>Thank you. Your application has been received.</h1>'">Submit Application</button>
            </form></body></html>"""
            async with async_playwright() as playwright:
                try:
                    candidates = (
                        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                    )
                    executable = next((path for path in candidates if path.is_file()), None)
                    options = {"headless": True}
                    if executable:
                        options["executable_path"] = str(executable)
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.goto("data:text/html," + quote(html))
                with TemporaryDirectory() as temporary:
                    screenshot = str(Path(temporary) / "result.png")
                    result = await run(
                        page,
                        "data:text/html," + quote(html),
                        "greenhouse",
                        {"candidate": {"full_name": "Test Candidate", "email": "test@example.com"},
                         "work": {}, "answers": {"custom": []}, "policy": {"min_confidence": 0.85}},
                        {"company": "Example", "title": "Engineer", "description": ""},
                        screenshot,
                        live=True,
                    )
                    self.assertEqual(result["status"], "submitted")
                    self.assertIn("application has been received", result["detail"].lower())
                    self.assertTrue(Path(screenshot.replace(".png", "_confirm.png")).exists())
                await browser.close()

        asyncio.run(exercise())

    def test_retag_skips_hidden_duplicate_fields_after_a_rerender(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<label for="hidden-email">E-Mail *</label>'
                    '<input id="hidden-email" type="email" style="display:none">'
                    '<label for="visible-email">E-Mail *</label>'
                    '<input id="visible-email" type="email">'
                )
                fields = await discover(page)
                field = next(item for item in fields if item.kind == "email")
                await page.locator("#visible-email").evaluate("e => e.replaceWith(e.cloneNode(true))")
                self.assertTrue(await retag(field))
                self.assertEqual(
                    await field.handle.evaluate("e => e.id + ':' + getComputedStyle(e).display"),
                    "visible-email:inline-block",
                )
                await field.handle.fill("candidate@example.com")
                self.assertEqual(await page.locator("#visible-email").input_value(), "candidate@example.com")
                await browser.close()

        asyncio.run(exercise())

    def test_retag_recovers_visible_custom_combobox(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<div style="display:none"><label>German level</label>'
                    '<div role="combobox">hidden</div></div>'
                    '<div id="visible-level" role="combobox" aria-label="German level">B1</div>'
                )
                field = type("Field", (), {
                    "page": page, "label": "German level", "kind": "select", "handle": None,
                })()
                self.assertTrue(await retag(field))
                self.assertEqual(await field.handle.evaluate("e => e.id"), "visible-level")
                await browser.close()

        asyncio.run(exercise())

    def test_confirmed_identity_values_are_restored_after_later_form_rerender(self):
        async def exercise():
            from playwright.async_api import async_playwright

            html = """<!doctype html><html><body>
            <label for="first">Vorname *</label><input id="first" required oninput="for (const id of ['email','last']) { const old=document.querySelector('#'+id); const copy=old.cloneNode(true); copy.removeAttribute('data-aa'); old.replaceWith(copy); }">
            <label for="email">E-Mail *</label><input id="email" type="email" required>
            <label for="last">Nachname *</label>
            <input id="last" required oninput="setTimeout(() => document.querySelector('#email').value='', 100)">
            </body></html>"""
            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                page.set_default_timeout(6000)
                await page.goto("data:text/html," + quote(html))
                fields = await discover(page)
                filled, unmapped, _confidence = await fill_fields(
                    page,
                    fields,
                    {"candidate": {
                        "first_name": "Test", "last_name": "Candidate", "email": "test@example.com",
                    }, "work": {}, "answers": {"custom": []}, "policy": {"min_confidence": 0.85}},
                    {"company": "Example", "title": "Engineer", "description": ""},
                )
                self.assertFalse(unmapped)
                self.assertIn(("E-Mail *", "profile"), filled)
                self.assertEqual(await page.locator("#email").input_value(), "test@example.com")
                await browser.close()

        asyncio.run(exercise())

    def test_confirmed_salary_and_start_date_are_restored_after_later_form_rerender(self):
        async def exercise():
            from playwright.async_api import async_playwright

            html = """<!doctype html><html><body>
            <label for="salary">Salary expectation *</label><input id="salary" required>
            <label for="start">Earliest start date *</label><input id="start" required>
            <label for="language">German level *</label>
            <select id="language" onchange="document.querySelector('#salary').value=''; document.querySelector('#start').value='';">
              <option value="B1">B1</option>
            </select>
            </body></html>"""
            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                page.set_default_timeout(6000)
                await page.set_content(html)
                fields = await discover(page)
                profile = {
                    "candidate": {"languages": [{"language": "German", "level": "B1"}]},
                    "work": {
                        "salary_expectation": "EUR 3500 gross monthly",
                        "notice_period": "Immediately",
                    },
                    "answers": {"custom": []},
                    "policy": {"min_confidence": 0.85},
                }
                filled, unmapped, _confidence = await fill_fields(
                    page, fields, profile, {"company": "Example", "title": "Engineer", "description": ""},
                )
                self.assertFalse(unmapped)
                self.assertIn(("Salary expectation *", "sensitive"), filled)
                self.assertIn(("Earliest start date *", "profile"), filled)
                self.assertEqual(await page.locator("#salary").input_value(), "EUR 3500 gross monthly")
                self.assertEqual(await page.locator("#start").input_value(), "Immediately")
                await browser.close()

        asyncio.run(exercise())

    def test_unmapped_additional_attachment_chip_is_removed(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<div id="attachment"><label for="extra">Weitere Anhänge (z.B. Zeugnisse oder Zertifikate)</label>'
                    '<div><input id="extra" type="file" multiple>'
                    '<span id="chip">12.jpg <button '
                    'onclick="document.querySelector(\'#chip\').remove()"></button></span></div></div>'
                    '<label for="first">Vorname *</label><input id="first">'
                )
                await page.locator("#first").evaluate("""el => el.addEventListener('input', () => {
                  setTimeout(() => {
                    if (!document.querySelector('#chip')) {
                      const span = document.createElement('span');
                      span.id = 'chip';
                      span.append(document.createTextNode('12.jpg '));
                      const button = document.createElement('button');
                      button.className = 'fileinput-remove';
                      button.onclick = () => span.remove();
                      span.append(button);
                      document.querySelector('#attachment div').append(span);
                    }
                  }, 100);
                })""")
                fields = await discover(page)
                filled, unmapped, _confidence = await fill_fields(
                    page,
                    fields,
                    {"candidate": {"first_name": "Test"}, "work": {}, "answers": {"custom": []},
                     "policy": {"min_confidence": 0.85}},
                    {"company": "Example", "title": "Engineer", "description": ""},
                )
                self.assertFalse(unmapped)
                self.assertEqual(await page.locator("#extra").evaluate("e => e.files.length"), 0)
                self.assertEqual(await page.locator("#chip").count(), 0)
                self.assertIn(("Vorname *", "profile"), filled)
                await browser.close()

        asyncio.run(exercise())

    def test_unmapped_attachment_that_cannot_be_removed_blocks_submission(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<div><label for="extra">Weitere Anhänge (z.B. Zeugnisse oder Zertifikate)</label>'
                    '<div><input id="extra" type="file" multiple><span>12.jpg</span></div></div>'
                )
                field = (await discover(page))[0]
                self.assertFalse(await clear_unmapped_file(field))
                await browser.close()

        asyncio.run(exercise())

    def test_staged_extra_attachment_without_file_input_is_removed(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<div><label>Weitere Anhänge (z.B. Zeugnisse oder Zertifikate)</label>'
                    '<style>.attachment__rm-lnk::after{content:"×"}</style>'
                    '<div class="upload-item" id="chip" style="display:flex;width:700px">'
                    '<a class="download-item">12.jpg</a><a href="#" '
                    'class="attachment__rm-lnk js-rm-lnk" style="display:inline-block;width:0;height:19px" '
                    'onclick="event.preventDefault();setTimeout(()=>document.querySelector(\'#chip\').remove(),600)"></a></div></div>'
                    '<div style="position:fixed;inset:0;z-index:99;background:transparent"></div>'
                )
                self.assertTrue(await clear_staged_additional_attachments(page))
                self.assertEqual(await page.locator("#chip").count(), 0)
                await browser.close()

        asyncio.run(exercise())

    def test_zero_width_attachment_remove_uses_pointer_events_when_click_event_is_ignored(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<div><label>Weitere Anhänge (z.B. Zeugnisse oder Zertifikate)</label>'
                    '<style>.upload-item{position:relative;width:700px;height:32px}'
                    '.attachment__rm-lnk{position:absolute;right:8px;top:0;width:0;height:19px}'
                    '.attachment__rm-lnk::after{content:"×";position:absolute;right:0;top:0;width:16px;height:19px}</style>'
                    '<div class="upload-item" id="chip"><a class="download-item">12.jpg</a>'
                    '<a href="#" class="attachment__rm-lnk js-rm-lnk"></a></div></div>'
                    '<script>document.querySelector(".attachment__rm-lnk").addEventListener("pointerup",e=>{'
                    'e.preventDefault();setTimeout(()=>document.querySelector("#chip")?.remove(),600)})</script>'
                )
                self.assertTrue(await clear_staged_additional_attachments(page))
                self.assertEqual(await page.locator("#chip").count(), 0)
                await browser.close()

        asyncio.run(exercise())

    def test_all_staged_additional_attachment_chips_are_removed(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content("""<!doctype html><html><body>
                  <fieldset><legend>Additional attachments</legend>
                    <style>.upload-item{display:flex;width:700px;position:relative;height:30px}
                    .attachment__rm-lnk::after{content:'×'}</style>
                    <div class="upload-item"><span>old_cv.pdf</span><a class="attachment__rm-lnk" onclick="this.parentElement.remove()"></a></div>
                    <div class="upload-item"><span>old_letter.docx</span><a class="attachment__rm-lnk" onclick="this.parentElement.remove()"></a></div>
                    <div class="upload-item"><span>old_certificate.pdf</span><a class="attachment__rm-lnk" onclick="this.parentElement.remove()"></a></div>
                  </fieldset>
                </body></html>""")

                self.assertTrue(await clear_staged_additional_attachments(page))
                self.assertEqual(await page.locator(".upload-item").count(), 0)
                await browser.close()

        asyncio.run(exercise())

    def test_approved_mapped_additional_attachment_is_preserved_and_stray_chip_removed(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content("""<!doctype html><html><body>
                  <fieldset><legend>Weitere Anhänge (z.B. Zeugnisse oder Zertifikate)</legend>
                    <input type="file" multiple>
                    <style>.upload-item{display:flex;width:700px;position:relative;height:30px}
                    .attachment__rm-lnk::after{content:'×'}</style>
                    <div class="upload-item" id="approved"><span>Academic Degree Certificate.pdf</span>
                      <button class="attachment__rm-lnk" onclick="this.parentElement.remove()"></button></div>
                    <div class="upload-item" id="stray"><span>unknown.pdf</span>
                      <button class="attachment__rm-lnk" onclick="this.parentElement.remove()"></button></div>
                  </fieldset>
                </body></html>""")

                self.assertTrue(await clear_staged_additional_attachments(
                    page, allowed_filenames=[r"C:\Job Agent\application_documents\Academic Degree Certificate.pdf"],
                ))
                self.assertEqual(await page.locator("#approved").count(), 1)
                self.assertEqual(await page.locator("#stray").count(), 0)
                await browser.close()

        asyncio.run(exercise())

    def test_empty_additional_slot_does_not_remove_approved_cv_chip(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content("""<!doctype html><html><body>
                  <form>
                    <div class="app-form__cv-status"><span>CV.pdf</span>
                      <button aria-label="Remove CV">×</button></div>
                    <section class="additional-section">
                      <label>Weitere Anhänge (z.B. Zeugnisse oder Zertifikate)</label>
                      <input type="file" style="display:none">
                      <div class="dropzone">Dateien hier ablegen</div>
                    </section>
                  </form>
                </body></html>""")

                self.assertTrue(await clear_staged_additional_attachments(page))
                self.assertEqual(await page.locator(".app-form__cv-status span").inner_text(), "CV.pdf")
                self.assertEqual(await page.locator(".app-form__cv-status button").count(), 1)
                await browser.close()

        asyncio.run(exercise())

    def test_cookie_banner_uses_necessary_only_choice_without_accepting_all(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<div id="cookie-banner">Cookie-Einstellungen: Cookies werden verwendet.</div>'
                    '<button onclick="document.body.dataset.choice=\'necessary\'">Nur notwendige Cookies</button>'
                    '<button onclick="document.body.dataset.choice=\'all\'">Alle Cookies akzeptieren</button>'
                )
                self.assertTrue(await dismiss_optional_cookie_banner(page))
                self.assertEqual(await page.locator("body").get_attribute("data-choice"), "necessary")
                await browser.close()

        asyncio.run(exercise())

    def test_cookie_settings_saves_selection_when_optional_cookies_are_off(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<div id="cookie-banner">Cookie-Einstellungen</div>'
                    '<div id="preferences" hidden>'
                    '<div>Notwendige Cookies <button>Ja</button></div>'
                    '<div><h3>Funktionale Cookies</h3><p>'
                    'Diese Cookies sorgen für eine bessere Kundenerfahrung auf dieser Site. '
                    'Sie ermöglichen das Speichern von Anmeldedetails und die Optimierung der Videoleistung. '
                    'Sie liefern Informationen darüber, wie unsere Site verwendet wird. '
                    'Sie können diese Cookies jederzeit akzeptieren oder ablehnen. '
                    'Bitte beachten Sie, dass bestimmte Funktionen beeinträchtigt werden können. '
                    'Wenn Sie diese Cookies nicht akzeptieren, sind optionale Funktionen eingeschränkt.'
                    '</p><button>Nein</button></div>'
                    '</div>'
                    '<button onclick="document.querySelector(\'#preferences\').hidden=false">'
                    'Cookie-Einstellungen ändern</button>'
                    '<button onclick="document.body.dataset.choice=\'saved\'">'
                    'Meine Auswahl bestätigen</button>'
                    '<button onclick="document.body.dataset.choice=\'all\'">Alle Cookies akzeptieren</button>'
                )
                self.assertTrue(await dismiss_optional_cookie_banner(page))
                self.assertEqual(await page.locator("body").get_attribute("data-choice"), "saved")
                await page.set_content(
                    '<div id="cookie-banner">Manager für Cookie-Einwilligungen</div>'
                    '<div><h3>Funktionale Cookies</h3><p>'
                    'Diese Cookies sorgen für eine bessere Kundenerfahrung auf dieser Site. '
                    'Sie ermöglichen das Speichern von Anmeldedetails und die Optimierung der Videoleistung. '
                    'Sie liefern Informationen darüber, wie unsere Site verwendet wird. '
                    'Sie können diese Cookies jederzeit akzeptieren oder ablehnen. '
                    'Bitte beachten Sie, dass bestimmte Funktionen beeinträchtigt werden können. '
                    'Wenn Sie diese Cookies nicht akzeptieren, sind optionale Funktionen eingeschränkt.'
                    '</p><button>Nein</button></div>'
                    '<button onclick="document.body.dataset.choice=\'saved\'">Meine Auswahl bestätigen</button>'
                    '<button onclick="document.body.dataset.choice=\'all\'">Alle Cookies akzeptieren</button>'
                )
                self.assertTrue(await dismiss_optional_cookie_banner(page))
                self.assertEqual(await page.locator("body").get_attribute("data-choice"), "saved")
                await browser.close()

        asyncio.run(exercise())

    def test_cookie_banner_confirms_explicit_necessary_only_selection(self):
        async def exercise():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                candidates = (
                    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                )
                executable = next((path for path in candidates if path.is_file()), None)
                options = {"headless": True}
                if executable:
                    options["executable_path"] = str(executable)
                try:
                    browser = await playwright.chromium.launch(**options)
                except Exception as exc:
                    self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
                page = await browser.new_page()
                await page.set_content(
                    '<div id="cookie-banner"><h3>Notwendige Cookies</h3>'
                    '<p>Diese Cookies sind für die Verwendung dieser Website erforderlich und können nicht deaktiviert werden.</p></div>'
                    '<a href="#" onclick="event.preventDefault(); document.body.dataset.choice=\'necessary\'">Meine Auswahl bestätigen</a>'
                    '<button onclick="document.body.dataset.choice=\'all\'">Alle Cookies akzeptieren</button>'
                )
                self.assertTrue(await dismiss_optional_cookie_banner(page))
                self.assertEqual(await page.locator("body").get_attribute("data-choice"), "necessary")

                await page.set_content(
                    '<div id="cookie-banner">Cookie-Einstellungen. Funktionale Optionen anzeigen.</div>'
                    '<button onclick="document.body.dataset.choice=\'confirmed\'">Meine Auswahl bestätigen</button>'
                )
                self.assertFalse(await dismiss_optional_cookie_banner(page))
                self.assertIsNone(await page.locator("body").get_attribute("data-choice"))
                await browser.close()

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
