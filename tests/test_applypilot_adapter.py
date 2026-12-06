import asyncio
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from job_applier.applypilot_adapter import (
    _explicit_employer_application_url,
    _candidate_cfg,
    _create_local_site_account,
    _install_cursor_marker,
    _load_engine,
    _local_account_login,
    _open_linkedin_email_sign_in,
    _page_stale_listing_reason,
    _xing_route_mismatch_reason,
    _xing_embedded_wizard_mismatch_reason,
    _fill_xing_confirmed_local_phone,
    _fill_xing_confirmed_employer_questions,
    _dismiss_xing_save_prompt,
    _dismiss_xing_discard_confirmation,
    _ensure_explicit_cv_upload,
    _ensure_required_cover_letter_upload,
    _set_confirmed_contact_fields,
    _first_visible_match,
    _patch_engine,
    _replace_template_cover_letter,
    _retryable_empty_form,
    _xing_employer_apply_url,
    _xing_context_matches_job,
    _indeed_login_wall,
    _xing_phone_config,
    _upload_xing_application_documents,
    _human_verification_required,
    _salary_value_for_form,
    _xing_step_has_validation_blocker,
    _is_xing_application_page,
    _saved_login_return_url,
    _stepstone_email_gate,
    _advance_stepstone_terms_page,
    _wait_for_stepstone_page_transition,
    _fill_xing_salary_fields,
    _xing_confirmed_question_choice,
    _fill_xing_residence_country,
    _kempten_labeled_control,
    _fill_bavaria_prior_employment_answer,
    _enforce_authorized_consent_choices,
    _authorized_consent_issues,
    _fill_personio_requested_documents,
    _fill_personio_confirmed_fields,
    _fill_stellenpakete_confirmed_fields,
    _save_usercentrics_essential_cookies_only,
    _stellenpakete_submit_button,
    _application_job_title_mismatch,
    _confirmed_contact_answer,
    _use_base_email_when_alias_is_rejected,
    _fill_ferchau_confirmed_fields,
    _verified_employer_route,
)
from job_applier.agent_apply_adapter import _hoerbiger_application_url
from job_applier.identity_guard import application_identity_mismatch
from job_applier.applier import _applicable_row


PROJECT = Path(__file__).resolve().parents[1]


class ApplyPilotAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile_temp = tempfile.TemporaryDirectory()
        profile_root = Path(cls.profile_temp.name)
        (profile_root / "user_confirmed_profile.json").write_text(json.dumps({
            "education_completion": [{
                "degree": "M.Sc. Example Studies", "institution": "Example University",
                "start_date": "October 2028", "completion_date": "September 2031", "status": "completed",
            }],
            "visa_status": "Temporary Permit Type A",
            "employment_types": ["full-time", "part-time"],
            "earliest_start_date": "Available within 30 days",
            "salary_expectation": {"amount": 3500, "period": "month", "currency": "EUR", "gross_or_net": "gross"},
            "work_authorization": "Synthetic profile confirms full-time and part-time work authorization in the example region.",
            "work_authorization_country": "Example Region",
            "relocation_preference": "Test profile is open to relocating for full-time work.",
            "home_address": "Example Street 14, 12345 Example City",
            "street": "Example Street", "city": "Example City", "zip_code": "12345",
            "country": "Example Country", "date_of_birth": "1990-01-01",
            "birthplace": "Example City, Example Country", "gender": "Female", "salutation": "Frau",
            "house_number": "14", "previous_bavaria_state_employment": "Yes",
            "disability_status_sgb_ix": "Yes", "linkedin_application_email": "candidate-linkedin@example.com",
            "professional_pytorch_experience_years": 7, "largest_training_job_gpu_count": 4,
            "robot_imitation_learning_years": 2,
        }), encoding="utf-8")
        (profile_root / "application_documents").mkdir()
        for filename in ("Academic Transcript.pdf", "Degree Certificate.pdf", "Academic Residence Permit.pdf"):
            (profile_root / "application_documents" / filename).write_bytes(b"%PDF-synthetic-fixture")
        profile_docs = profile_root / "application_documents"
        for filename in ("Academic Transcript.pdf", "Degree Certificate.pdf", "Academic Residence Permit.pdf"):
            (profile_docs / filename).write_bytes(b"%PDF-synthetic-fixture")
        cls.profile_root_patch = patch("job_applier.applypilot_adapter.PROJECT_ROOT", profile_root)
        cls.profile_root_patch.start()
        project_docs = PROJECT / "application_documents"
        (project_docs / "templates").mkdir(parents=True, exist_ok=True)
        cls.synthetic_project_files = []
        for path, contents in (
            (project_docs / "CV.pdf", b"%PDF-synthetic-fixture"),
            (project_docs / "templates" / "cover_letter_template_revised.docx", b"synthetic-docx-fixture"),
        ):
            if not path.exists():
                path.write_bytes(contents)
                cls.synthetic_project_files.append(path)

    @classmethod
    def tearDownClass(cls):
        cls.profile_root_patch.stop()
        cls.profile_temp.cleanup()
        for path in getattr(cls, "synthetic_project_files", []):
            try:
                path.unlink()
            except OSError:
                pass

    def test_xing_saved_login_resumes_the_selected_job_url(self):
        job_url = "https://www.xing.com/jobs/hannover-data-scientist-159336190"
        self.assertEqual(
            _saved_login_return_url("www.xing.com", job_url, "https://www.xing.com/jobs/find"),
            job_url,
        )
        self.assertEqual(
            _saved_login_return_url("careers.example.com", job_url, "https://careers.example.com/login"),
            "https://careers.example.com/login",
        )

    def test_confirmed_bavaria_prior_employment_answer_sets_exact_checkbox(self):
        class Checkbox:
            checked = True
            def evaluate(self, script):
                return "Ich war oder bin bereits beim Freistaat Bayern beschäftigt."
            def is_checked(self): return self.checked
            def set_checked(self, value, timeout=None): self.checked = value

        class Controls:
            def __init__(self, control): self.control = control
            def count(self): return 1
            def nth(self, index): return self.control

        class Page:
            def __init__(self): self.control = Checkbox()
            def locator(self, selector):
                assert selector == 'input[type="checkbox"]'
                return Controls(self.control)

        page = Page()
        page.control.checked = False
        self.assertEqual(_fill_bavaria_prior_employment_answer(page, "Yes"), 1)
        self.assertTrue(page.control.checked)

    def test_stepstone_email_code_copy_is_detected_as_verification(self):
        engine, _db = _load_engine()
        self.assertRegex("E-Mail prüfen", engine._CODE_PROMPT_RE)
        self.assertRegex("Ein temporärer Login-Code wurde an candidate@example.com gesendet", engine._CODE_PROMPT_RE)

    def test_stepstone_code_gate_is_detected_without_standard_input_widgets(self):
        engine, _db = _load_engine()

        class Body:
            def inner_text(self, timeout=None):
                return "E-Mail prüfen. Ein temporärer Login-Code wurde an candidate@example.com gesendet."

        class Page:
            url = "https://www.stepstone.de/jobs"
            def locator(self, selector):
                assert selector == "body"
                return Body()

        self.assertTrue(engine._stepstone_email_code_screen(Page()))
        Page.url = "https://example.com/jobs"
        self.assertFalse(engine._stepstone_email_code_screen(Page()))

    def test_stellenpakete_final_cta_is_recognized_only_on_its_host(self):
        class Button:
            def is_visible(self, timeout=None): return True
            def is_enabled(self, timeout=None): return True

        class Buttons:
            def count(self): return 1
            def nth(self, index): return Button()

        class Page:
            url = "https://apply.stellenpakete.de/jobs/123"
            frames = []
            main_frame = None
            def get_by_role(self, role, name=None):
                assert role == "button"
                assert name.fullmatch("JETZT BEWERBEN")
                return Buttons()

        self.assertIsNotNone(_stellenpakete_submit_button(Page()))
        Page.url = "https://example.org/jobs/123"
        self.assertIsNone(_stellenpakete_submit_button(Page()))

    def test_application_form_blocks_an_explicitly_different_job_title(self):
        class Body:
            def __init__(self, text): self.text = text
            def inner_text(self, timeout=None): return self.text

        class Page:
            def __init__(self, text): self.text = text
            def locator(self, _selector): return Body(self.text)

        expected = {"title": "Agentic AI Infrastructure Specialist for PETRA IV"}
        wrong = Page("Job advertisement\nAI Data Curation Specialist for PETRA IV")
        self.assertIn("job titles do not match", _application_job_title_mismatch(wrong, expected).lower())
        correct = Page("Job advertisement\nAgentic AI Infrastructure Specialist for PETRA IV")
        self.assertIsNone(_application_job_title_mismatch(correct, expected))
        bilingual = Page(
            "Stellenausschreibung / Job advertisement\n"
            "AI Data Curation Specialist for PETRA IV (FHMA032/2026)"
        )
        mismatch = _application_job_title_mismatch(bilingual, expected)
        self.assertIn("job titles do not match", mismatch.lower())
        legal_notice = Page(
            "Stellenausschreibung / Job advertisement\n"
            "richtet sich an alle Geschlechter. Darüber hinaus steht allen Beschäftigten "
            "der RWTH Aachen die Online-Plattform Corporate Benefits mit vielfältigen "
            "Preisnachlässen zur Verfügung."
        )
        self.assertIsNone(_application_job_title_mismatch(legal_notice, expected))
        metadata_label = Page("Stellenausschreibung / Job advertisement\nBesoldung / Entgelt")
        self.assertIsNone(_application_job_title_mismatch(metadata_label, expected))
        generic = Page("Online application\nPlease submit your application")
        self.assertIsNone(_application_job_title_mismatch(generic, expected))

    def test_xing_wizard_heading_is_not_treated_as_a_different_job_title(self):
        class Heading:
            def count(self): return 1
            def nth(self, _index): return self
            def is_visible(self, timeout=None): return True
            def inner_text(self, timeout=None): return "Questions from the employer"

        class Body:
            def inner_text(self, timeout=None):
                return "Questions from the employer\\nStep 3 of 5"

        class Page:
            url = "https://www.xing.com/jobs/garching-robot-learning-engineer-human-motion-data-158868845"
            frames = []
            main_frame = None
            def locator(self, selector):
                return Body() if selector == "body" else Heading()

        self.assertIsNone(_application_job_title_mismatch(
            Page(), {"title": "Robot Learning Engineer, Human Motion Data (m/f/d)"},
        ))

    def test_jvers_generic_job_feed_is_rejected_as_a_bad_application_handoff(self):
        class Body:
            def inner_text(self, timeout=None):
                return (
                    "AIMLYX Meine Jobs Abonnieren Kontakt "
                    "Senior-Finanzbuchhalter (m/w/d) Senior Consultant ITSM-Digitalisierung "
                    "Erhalte passende Jobs in dein Postfach"
                )

        class Page:
            url = "https://apply.j-vers.com/v3/job/opaque-id"
            def locator(self, _selector): return Body()

        mismatch = _application_job_title_mismatch(
            Page(), {"title": "Senior Data Scientist (w/m/d)"},
        )
        self.assertIn("generic job-search results", mismatch)

    def test_aimlyx_job_alert_search_feed_is_rejected_even_when_role_family_matches(self):
        class Body:
            def inner_text(self, timeout=None):
                return (
                    "Neue Jobs. Direkt in dein Postfach. Job-Alarm erstellen "
                    "Senior Data Scientist Jobs in München 25 Stellenangebote gefunden "
                    "Acuity Analytics BWI GmbH BridgingIT GmbH"
                )

        class Page:
            url = "https://apply.j-vers.com/m/v3/job/opaque-id"
            def locator(self, _selector): return Body()

        mismatch = _application_job_title_mismatch(
            Page(), {"title": "Senior Data Scientist (w/m/d)", "company": "TÜV SÜD AG"},
        )
        self.assertIn("generic job-search results feed", mismatch)

    def test_application_form_title_gate_checks_embedded_application_frames(self):
        class Body:
            def __init__(self, text): self.text = text
            def inner_text(self, timeout=None): return self.text

        class Frame:
            def locator(self, _selector):
                return Body("Job advertisement\nAI Data Curation Specialist for PETRA IV")

        class Page:
            main_frame = object()
            frames = [main_frame, Frame()]
            def locator(self, _selector): return Body("Academic Positions application")

        mismatch = _application_job_title_mismatch(
            Page(), {"title": "Agentic AI Infrastructure Specialist for PETRA IV"},
        )
        self.assertIn("job titles do not match", mismatch.lower())

    def test_mismatched_embedded_job_is_blocked_before_fill_scope_mutates_form(self):
        from unittest.mock import Mock

        class Body:
            def inner_text(self, timeout=None):
                return "Academic Positions application"

        class Frame:
            def locator(self, _selector):
                return Body()

        class AdFrame:
            def locator(self, _selector):
                return SimpleNamespace(inner_text=lambda timeout=None: (
                    "Job advertisement\\nAI Data Curation Specialist for PETRA IV (FHMA032/2026)"
                ))

        class Page:
            url = "https://ias.desy.de/pls/apex/f?p=18404:9"
            main_frame = Frame()
            frames = [main_frame, AdFrame()]

            def locator(self, _selector):
                return Body()

        original_fill = Mock(return_value=1)
        engine = SimpleNamespace(
            _job_agent_context=None,
            fill_scope=original_fill,
            ask_llm_answers=lambda *args, **kwargs: {},
        )
        state = {}
        expected = {"title": "Agentic AI Infrastructure Specialist for PETRA IV"}
        _patch_engine(engine, None, None, "", state)
        engine._job_agent_context["expected_job"] = expected
        vendor_job = {"title": "AI Data Curation Specialist for PETRA IV (FHMA032/2026)"}

        with patch("job_applier.applypilot_adapter._save_application_checkpoint"):
            self.assertEqual(engine.fill_scope(AdFrame(), {}, None, None, page=Page(), job=vendor_job), 0)

        original_fill.assert_not_called()
        self.assertIn("job titles do not match", state["listing_mismatch"].lower())

    def test_confirmed_date_of_birth_is_filled_into_native_date_input(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('<label for="dob">Date of birth</label><input id="dob" type="date">')
            engine, _db = _load_engine()
            cfg = {"profile": {"date_of_birth": "1990-01-01"}, "apply": {}}
            self.assertTrue(engine.fill_field(page.locator("#dob"), cfg))
            self.assertEqual(page.locator("#dob").input_value(), "1990-01-01")
            browser.close()

    def test_desy_date_of_birth_uses_the_portal_day_month_year_format(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('<label for="P9_GEBURTSDATUM_input">Date of birth</label><input id="P9_GEBURTSDATUM_input" type="text">')
            engine, _db = _load_engine()
            cfg = {"profile": {"date_of_birth": "1990-01-01"}, "apply": {}}
            self.assertTrue(engine.fill_field(page.locator("#P9_GEBURTSDATUM_input"), cfg))
            self.assertEqual(page.locator("#P9_GEBURTSDATUM_input").input_value(), "01.01.1990")
            browser.close()

    def test_rejected_plus_email_uses_the_confirmed_base_address(self):
        class Body:
            def inner_text(self, timeout=None):
                return "Please enter a valid e-mail address."

        class Field:
            def __init__(self): self.value = "candidate+jobs@example.com"
            def is_visible(self, timeout=None): return True
            def input_value(self, timeout=None): return self.value
            def fill(self, value, timeout=None): self.value = value
            def evaluate(self, _script): return None

        class Fields:
            def __init__(self, field): self.field = field
            def count(self): return 1
            def nth(self, index): return self.field

        class Page:
            url = "https://apply.example.org/form"
            frames = []
            main_frame = None
            def __init__(self): self.field = Field()
            def locator(self, selector):
                return Body() if selector == "body" else Fields(self.field)

        page = Page()
        self.assertEqual(
            _use_base_email_when_alias_is_rejected(
                page, {"profile": {"registration_fallback_email": "candidate@example.com"}},
            ),
            1,
        )
        self.assertEqual(page.field.value, "candidate@example.com")

    def test_native_rejection_of_plus_email_uses_base_address_without_message(self):
        class Body:
            def inner_text(self, timeout=None): return "Application details"

        class Field:
            def __init__(self): self.value = "candidate+jobs@example.com"
            def is_visible(self, timeout=None): return True
            def input_value(self, timeout=None): return self.value
            def fill(self, value, timeout=None): self.value = value
            def evaluate(self, script):
                return True if "validity.valid" in script else None

        class Fields:
            def __init__(self, field): self.field = field
            def count(self): return 1
            def nth(self, index): return self.field

        class Page:
            url = "https://apply.example.org/form"
            frames = []
            main_frame = None
            def __init__(self): self.field = Field()
            def locator(self, selector):
                return Body() if selector == "body" else Fields(self.field)

        page = Page()
        self.assertEqual(
            _use_base_email_when_alias_is_rejected(
                page, {"profile": {"registration_fallback_email": "candidate@example.com"}},
            ),
            1,
        )
        self.assertEqual(page.field.value, "candidate@example.com")

    def test_confirmed_gender_is_used_for_required_demographic_radio(self):
        from playwright.sync_api import sync_playwright

        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            )
            page = browser.new_page()
            page.set_content('''<fieldset><legend>Geschlecht / Gender</legend>
                <label><input type="radio" name="gender" value="female"> weiblich / female</label>
                <label><input type="radio" name="gender" value="male"> männlich / male</label>
                <label><input type="radio" name="gender" value="diverse"> divers / x</label>
            </fieldset>''')
            filled = engine.fill_radio_groups(page, {
                "profile": {"gender": "Female"},
                "apply": {"dropdown_answers": {"gender": "Female"}},
            })
            self.assertGreaterEqual(filled, 1)
            self.assertTrue(page.locator('input[value="female"]').is_checked())
            self.assertFalse(page.locator('input[value="male"]').is_checked())
            browser.close()

    def test_radio_groups_match_confirmed_gender_and_disability_from_group_context(self):
        from playwright.sync_api import sync_playwright

        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            )
            page = browser.new_page()
            page.set_content('''
                <div role="radiogroup" aria-labelledby="gender-question">
                  <span id="gender-question">Geschlecht / Gender *</span>
                  <label><input type="radio" name="gender" value="female"> weiblich / female</label>
                  <label><input type="radio" name="gender" value="male"> männlich / male</label>
                  <label><input type="radio" name="gender" value="diverse"> divers / x</label>
                </div>
                <div role="radiogroup" aria-labelledby="disability-question">
                  <span id="disability-question">Do you have a severe disability under SGB IX? *</span>
                  <label><input type="radio" name="disability" value="yes"> Ja / Yes</label>
                  <label><input type="radio" name="disability" value="no"> Nein / No</label>
                </div>
            ''')
            cfg = {
                "profile": {"gender": "Female"},
                "apply": {"dropdown_answers": {
                    "gender": "Female", "severe disability": "Yes",
                }},
            }
            filled = engine.fill_radio_groups(page, cfg)
            self.assertEqual(filled, 2)
            self.assertTrue(page.locator('input[name="gender"][value="female"]').is_checked())
            self.assertTrue(page.locator('input[name="disability"][value="yes"]').is_checked())
            browser.close()

    def test_confirmed_negative_bavaria_employment_unchecks_affirmative_claim(self):
        engine, _db = _load_engine()
        cfg = {"apply": {"answers": {"bavaria_state_employment": "No"}}}
        self.assertFalse(engine._confirmed_checkbox_claim_state(
            "Ich war oder bin bereits beim Freistaat Bayern beschäftigt.", cfg,
        ))
        self.assertTrue(engine._confirmed_checkbox_claim_state(
            "Ich war nicht beim Freistaat Bayern beschäftigt.", cfg,
        ))
        self.assertIsNone(engine._confirmed_checkbox_claim_state(
            "Ich stimme der Verarbeitung meiner Daten zu.", cfg,
        ))

    def test_fill_form_stops_before_touching_fields_on_human_verification(self):
        engine, _db = _load_engine()
        page = SimpleNamespace(url="https://apply.example.org/job")
        with patch.object(engine, "is_bot_wall", return_value=True), \
             patch.object(engine, "has_captcha", return_value=False):
            self.assertEqual(engine.fill_form(page, {}, None, None, {}), 0)

    def test_tracker_security_verification_page_is_detected_early(self):
        engine, _db = _load_engine()
        page = SimpleNamespace(
            url="https://jmmst.com/job-token",
            inner_text=lambda selector, timeout=None: "Performing security verification",
            frames=[],
        )
        self.assertTrue(engine.is_bot_wall(page))

    def test_submit_button_accepts_german_absenden_label(self):
        from playwright.sync_api import sync_playwright

        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('<button type="button">Absenden *</button>')
            button = engine.submit_button(page)
            self.assertIsNotNone(button)
            self.assertIn("Absenden", button.inner_text())
            browser.close()

    def test_linkedin_prefilled_review_allows_submit_without_three_new_field_changes(self):
        engine, _db = _load_engine()

        class Button:
            def is_visible(self, timeout=None): return True
            def is_enabled(self, timeout=None): return True

        class Buttons:
            def count(self): return 1
            def nth(self, index): return Button()

        class Dialog:
            def is_visible(self, timeout=None): return True
            def inner_text(self, timeout=None): return "Apply to Example Co. Review your application"
            def get_by_role(self, role, name=None): return Buttons()

        class Dialogs:
            def count(self): return 1
            def nth(self, index): return Dialog()

        class Page:
            url = "https://www.linkedin.com/jobs/view/1234567890/"
            def get_by_role(self, role): return Dialogs()

        self.assertIsNotNone(engine._linkedin_review_submit_button(Page()))

    def test_reviewed_route_requires_matching_source_title_and_company(self):
        job = {'url': 'https://de.linkedin.com/jobs/view/robotics-engineer-at-prefix-dev-4489319294',
               'title': 'Robotics Engineer', 'company': 'prefix.dev'}
        self.assertEqual(_verified_employer_route(job), '')
        self.assertEqual(_verified_employer_route(dict(job, company='Other employer')), '')
        self.assertEqual(_verified_employer_route(dict(job, title='Different role')), '')
        self.assertEqual(_verified_employer_route(dict(job, url='https://example.org/jobs/123')), '')

    def test_personio_does_not_repeat_cv_after_sdk_clears_native_input(self):
        import tempfile
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
            cv = Path(folder) / 'candidate_cv.pdf'
            cv.write_bytes(b'%PDF-test-fixture')
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('''<input type="file" name="documents.cv"><input placeholder="Expected salary"><div id="attachments"></div>
                <script>window.uploads=0; document.querySelector('input').onchange = e => {
                    uploads++; document.querySelector('#attachments').textContent=e.target.files[0].name;
                    e.target.value=''; };</script>''')
            _fill_personio_confirmed_fields(page, {}, cv)
            self.assertEqual(page.locator('input[type="file"]').evaluate('e=>e.files.length'), 0)
            self.assertEqual(page.locator('input[placeholder="Expected salary"]').input_value(), '3500 EUR brutto pro Monat')
            _fill_personio_confirmed_fields(page, {}, cv)
            self.assertEqual(page.evaluate('window.uploads'), 1)
            browser.close()

    def test_ferchau_fallback_uses_only_confirmed_contact_fields_and_cv(self):
        import tempfile
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
            cv = Path(folder) / 'candidate_cv.pdf'
            cv.write_bytes(b'%PDF-test-fixture')
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('''<form>
                <div class="cxsFieldContainer"><label>Anrede <select class="cxsSelectField" name="salutation">
                <option>Frau</option><option>Herr</option></select></label></div>
                <label>Email <input type="email" name="email"></label>
                <label>Telefon <input type="tel" name="phone"></label>
                <label>Straße und Hausnummer <input name="street"></label>
                <label>Postleitzahl <input name="postal"></label>
                <label>Stadt <input name="city"></label>
                <div class="cxsFieldContainer"><label>Land <input placeholder="Land auswählen"></label>
                <select class="cxsSelectField" hidden><option value="">Wählen</option><option value="AT" selected>Österreich</option><option value="DE">Deutschland</option></select>
                <div class="form__selectbox-option" onclick="this.parentElement.querySelector('select').value=this.innerText">Deutschland</div></div>
                <div class="cxsFieldContainer"><label>Wie bist du auf uns aufmerksam geworden? <input placeholder="Auswählen"></label>
                <select class="cxsSelectField" hidden><option value="">Wählen</option><option>LinkedIn</option></select>
                <div class="form__selectbox-option" onclick="this.parentElement.querySelector('select').value=this.innerText">LinkedIn</div></div>
                <label>Lebenslauf <input type="file" name="cv"></label>
                <label>CV hochladen * <input type="file" name="cv_attachment"></label>
            </form>''')
            ferchau_page = SimpleNamespace(
                url='https://recruiting.ferchau.com/apply', locator=page.locator,
                wait_for_timeout=page.wait_for_timeout, frames=page.frames, main_frame=page.main_frame,
            )
            cfg = {'profile': {
                'email': 'candidate+jobs@example.com', 'phone': '+1 555 0100',
                'street': 'Example Street', 'house_number': '14',
                'postal_code': '12345', 'city': 'Example City', 'country': 'Germany',
                'salutation': 'Frau',
            }}
            filled = _fill_ferchau_confirmed_fields(ferchau_page, cfg, cv, {'platform': 'LinkedIn'})
            self.assertGreaterEqual(filled, 7)
            self.assertEqual(page.locator('[name=email]').input_value(), 'candidate+jobs@example.com')
            self.assertEqual(page.locator('[name=phone]').input_value(), '+15550100')
            self.assertEqual(page.locator('[name=street]').input_value(), 'Example Street 14')
            self.assertEqual(page.locator('[name=postal]').input_value(), '12345')
            self.assertEqual(page.locator('[name=city]').input_value(), 'Example City')
            self.assertEqual(page.locator('.cxsSelectField').nth(0).input_value(), 'Frau')
            self.assertEqual(page.locator('.cxsSelectField').nth(1).input_value(), 'DE')
            self.assertEqual(page.locator('.cxsSelectField').nth(1).locator('option:checked').inner_text(), 'Deutschland')
            self.assertEqual(page.locator('.cxsSelectField').nth(2).input_value(), 'LinkedIn')
            self.assertEqual(page.locator('[name=cv]').evaluate('el => el.files.length'), 1)
            self.assertEqual(page.locator('[name=cv_attachment]').evaluate('el => el.files.length'), 1)
            browser.close()

    def test_linkedin_follow_company_checkbox_is_declined_as_optional_marketing(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('''<div role="dialog">
              <label><input id="follow" type="checkbox" checked>
                Follow T&amp;S (Technology &amp; Strategy) to stay up to date with their page
              </label>
            </div>''')
            self.assertGreaterEqual(_enforce_authorized_consent_choices(page), 1)
            self.assertFalse(page.locator('#follow').is_checked())
            self.assertEqual(_authorized_consent_issues(page), [])
            browser.close()

    def test_ferchau_required_cv_button_opens_file_chooser_without_existing_input(self):
        from playwright.sync_api import sync_playwright
        import tempfile

        with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
            cv = Path(folder) / "candidate_cv.pdf"
            cv.write_bytes(b"%PDF-test-fixture")
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('''<div>Straße und Hausnummer Postleitzahl Stadt Land</div>
              <button id="upload" type="button" onclick="const input=document.createElement('input');
                input.type='file'; input.name='cv_attachment'; document.body.appendChild(input); input.click();">
                CV hochladen *</button>''')
            ferchau_page = SimpleNamespace(
                url="https://recruiting.ferchau.com/de/de/apply",
                locator=page.locator,
                get_by_role=page.get_by_role,
                get_by_text=page.get_by_text,
                expect_file_chooser=page.expect_file_chooser,
            )
            _fill_ferchau_confirmed_fields(ferchau_page, {}, cv)
            self.assertEqual(page.locator('input[type="file"]').evaluate('el=>el.files.length'), 1)
            browser.close()

    def test_ferchau_uses_online_category_for_confirmed_linkedin_source(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('''<div>Straße und Hausnummer Postleitzahl Stadt Land</div>
              <div class="form__selectbox-option">Herr</div>
              <div class="cxsFieldContainer"><label>Wie bist du auf uns aufmerksam geworden?</label>
                <input id="source" type="text" placeholder="Auswählen" onclick="document.querySelector('#source-menu').style.display='block'">
                <select class="cxsSelectField" hidden>
                  <option value="">Wählen</option><option value="online">Online</option>
                </select>
                <span id="error">Bitte fügen Sie hier einen Wert ein.</span>
                <div id="source-menu" class="form__selectbox-option" style="display:none" onclick="this.parentElement.querySelector('select').value='online'; document.querySelector('#source').value='Online'; document.querySelector('#error').remove()">Online</div>
              </div>''')
            ferchau_page = SimpleNamespace(
                url="https://recruiting.ferchau.com/de/de/apply",
                locator=page.locator,
                get_by_role=page.get_by_role,
                get_by_text=page.get_by_text,
                expect_file_chooser=page.expect_file_chooser,
                frames=page.frames,
                main_frame=page.main_frame,
                wait_for_timeout=page.wait_for_timeout,
            )
            cfg = {"profile": {"country": "Germany", "salutation": "Frau"}}
            _fill_ferchau_confirmed_fields(ferchau_page, cfg, None, {"source": "linkedin"})
            self.assertEqual(page.locator("select.cxsSelectField").input_value(), "online")
            self.assertEqual(page.locator("#source").input_value(), "Online")
            self.assertFalse(page.locator("#error").count())
            browser.close()

    def test_apply_popup_does_not_adopt_privacy_information(self):
        engine, _db = _load_engine()
        # Execute the real helper against a popup that redirects to a policy.
        class Popup:
            url = 'https://www.ferchau.com/de/de/datenschutz'
            def wait_for_load_state(self, *args, **kwargs): pass
            def close(self): self.closed = True
        popup = Popup()
        class Wait:
            value = popup
            def __enter__(self): return self
            def __exit__(self, *args): return False
        page = SimpleNamespace(url='https://example.org/job/123', context=SimpleNamespace(pages=[]),
            expect_popup=lambda **kwargs: Wait(), wait_for_timeout=lambda *args: None,
            goto=lambda *args, **kwargs: self.fail('Privacy page must not replace the application'))
        locator = SimpleNamespace(get_attribute=lambda key: '/apply', click=lambda **kwargs: None)
        self.assertFalse(engine._click_apply_and_adopt_popup(page, locator))
        self.assertTrue(popup.closed)
        locator = SimpleNamespace(get_attribute=lambda key: '/privacy-policy',
            click=lambda **kwargs: self.fail('Do not click a policy link as Apply'))
        self.assertFalse(engine._click_apply_and_adopt_popup(page, locator))

    def test_personio_other_slot_uploads_requested_letter_and_certificate_without_id(self):
        import tempfile
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
            paths = {key: Path(folder) / f'{key}.pdf' for key in ('cover', 'certificate', 'transcript', 'residence_permit')}
            for path in paths.values(): path.write_bytes(b'%PDF-test-fixture')
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('''<h2>Documents</h2><p>Please upload your CV, recent certificates as well as a brief cover letter (in total max. 20 MB).</p>
                <input type="file" name="documents.cv"><input type="file" name="documents.other" multiple>''')
            cfg = {'documents': {k: str(p) for k,p in paths.items() if k != 'cover'}}
            self.assertEqual(_fill_personio_requested_documents(page, cfg, paths['cover']), 2)
            self.assertEqual(page.locator('input[multiple]').evaluate('e=>[...e.files].map(f=>f.name)'), ['cover.pdf','certificate.pdf'])
            self.assertEqual(_fill_personio_requested_documents(page, cfg, paths['cover']), 0)
            self.assertEqual(page.locator('input[name="documents.cv"]').evaluate('e=>e.files.length'), 0)
            page.locator('p').evaluate("e=>e.innerText='You may upload other files here.'")
            page.locator('input[multiple]').set_input_files([])
            self.assertEqual(_fill_personio_requested_documents(page, cfg, paths['cover']), 0)
            self.assertEqual(page.locator('input[multiple]').evaluate('e=>e.files.length'), 0)
            browser.close()

    def test_personio_other_slot_supports_single_file_inputs_and_add_file_button(self):
        import tempfile
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
            cover = Path(folder) / 'cover.pdf'
            certificate = Path(folder) / 'certificate.pdf'
            cover.write_bytes(b'%PDF-test-fixture')
            certificate.write_bytes(b'%PDF-test-fixture')
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('''<p>Please upload your CV, recent certificates as well as a brief cover letter.</p>
                <label>CV <input type="file" name="documents.cv"></label>
                <section id="other"><label>Other (Optional)</label><div id="rows"><input type="file" name="documents.other"></div>
                <button type="button" id="add">Add file</button></section>
                <script>document.querySelector('#add').onclick=()=>{const input=document.createElement('input');input.type='file';input.name='documents.other';document.querySelector('#rows').append(input)}</script>''')
            cfg = {'documents': {'certificate': str(certificate)}}
            self.assertEqual(_fill_personio_requested_documents(page, cfg, cover), 2)
            uploaded = page.locator('#other input[type=file]').evaluate_all(
                'els => els.flatMap(e => [...e.files].map(f => f.name))'
            )
            self.assertEqual(uploaded, ['cover.pdf', 'certificate.pdf'])
            self.assertEqual(page.locator('input[name="documents.cv"]').evaluate('e=>e.files.length'), 0)
            browser.close()

    def test_stellenpakete_fills_only_confirmed_contact_cv_cover_and_required_privacy(self):
        import tempfile
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
            cv = Path(folder) / 'candidate.pdf'
            cover = Path(folder) / 'cover.pdf'
            cv.write_bytes(b'%PDF-cv')
            cover.write_bytes(b'%PDF-cover')
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            html = '''<h1>C++ Softwareentwickler (m/w/d)</h1><div>MLR System GmbH</div>
                <form><label><input type="radio" name="salutation" value="Herr"> Herr</label>
                <label><input type="radio" name="salutation" value="Frau"> Frau</label>
                <input placeholder="Vorname*"><input placeholder="Nachname*"><input placeholder="E-Mail-Adresse*" type="email">
                <input placeholder="Telefonnummer" type="tel"><section><h2>Bewerbungsunterlagen hochladen (PDF)</h2>
                <label>Lebenslauf* <input type="file" name="cv"></label>
                <label>Zusätzliche Dokumente Mehrfach-Upload (0/8) <input type="file" name="additional" multiple></label></section>
                <label><input type="checkbox" required> Ich willige in die Datenverarbeitung gemäß der Datenschutzerklärung von Stellenpakete.de ein.*</label></form>'''
            page.route('https://apply.stellenpakete.de/**', lambda route: route.fulfill(status=200, body=html))
            page.goto('https://apply.stellenpakete.de/jobs/123')
            cfg = {'profile': {'first_name': 'Alex', 'last_name': 'Example', 'email': 'candidate+jobs@example.com',
                'phone': '+1 555 0100', 'salutation': 'Frau'}}
            job = {'title': 'C++ Softwareentwickler (m/w/d)', 'company': 'MLR System GmbH'}
            changed = _fill_stellenpakete_confirmed_fields(page, cfg, cv, cover, job)
            self.assertEqual(changed, 7, {
                'salutation': page.locator('input[name="salutation"][value="Frau"]').is_checked(),
                'cv': page.locator('input[name="cv"]').evaluate('e=>[...e.files].map(f=>f.name)'),
                'additional': page.locator('input[name="additional"]').evaluate('e=>[...e.files].map(f=>f.name)'),
                'values': [page.locator(selector).first.input_value() for selector in (
                    'input[placeholder="Vorname*"]', 'input[placeholder="Nachname*"]',
                    'input[placeholder="E-Mail-Adresse*"]', 'input[placeholder="Telefonnummer"]')],
            })
            self.assertTrue(job['_job_agent_stellenpakete_form_verified'])
            self.assertEqual(page.locator('input[placeholder="Vorname*"]').input_value(), 'Alex')
            self.assertEqual(page.locator('input[placeholder="Nachname*"]').input_value(), 'Example')
            self.assertEqual(page.locator('input[placeholder="E-Mail-Adresse*"]').input_value(), 'candidate+jobs@example.com')
            self.assertEqual(page.locator('input[placeholder="Telefonnummer"]').input_value(), '+1 555 0100')
            self.assertTrue(page.locator('input[name="salutation"][value="Frau"]').is_checked())
            self.assertEqual(page.locator('input[name="cv"]').evaluate('e=>e.files[0].name'), 'candidate.pdf')
            self.assertEqual(page.locator('input[name="additional"]').evaluate('e=>e.files[0].name'), 'cover.pdf')
            self.assertTrue(_enforce_authorized_consent_choices(page))
            self.assertTrue(page.locator('input[type="checkbox"]').is_checked())
            browser.close()

    def test_usercentrics_saves_essential_only_without_accepting_all(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('''<div role="dialog"><h2>Wir respektieren Ihre Privatsphäre</h2>
                <div><span>Marketing</span><button role="switch" aria-checked="false"></button></div>
                <div><span>Funktionell</span><button role="switch" aria-checked="true" onclick="this.setAttribute('aria-checked','false')"></button></div>
                <div><span>Essenziell</span><button role="switch" aria-checked="true"></button></div>
                <button id="save" onclick="document.body.dataset.action='save';document.body.dataset.functional=document.querySelectorAll('[role=switch]')[1].getAttribute('aria-checked');document.body.dataset.essential=document.querySelectorAll('[role=switch]')[2].getAttribute('aria-checked');document.querySelector('[role=dialog]').remove()">Einstellungen speichern</button>
                <button id="accept" onclick="document.body.dataset.action='accept'">Akzeptieren</button></div>''')

            self.assertTrue(_save_usercentrics_essential_cookies_only(page))
            self.assertEqual(page.locator('body').get_attribute('data-action'), 'save')
            self.assertEqual(page.locator('[role="dialog"]').count(), 0)
            self.assertEqual(page.locator('body').get_attribute('data-functional'), 'false')
            self.assertEqual(page.locator('body').get_attribute('data-essential'), 'true')
            browser.close()

    def test_usercentrics_open_shadow_dom_banner_is_detected(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('<div id="usercentrics-root"></div>')
            page.locator('#usercentrics-root').evaluate('''el => {
              const root = el.attachShadow({mode: 'open'});
              root.innerHTML = `<div role="dialog"><h2>Wir respektieren Ihre Privatsphäre</h2>
                <div><span>Marketing</span><button role="switch" aria-checked="false"></button></div>
                <div><span>Funktionell</span><button role="switch" aria-checked="true" onclick="this.setAttribute('aria-checked','false')"></button></div>
                <div><span>Essenziell</span><button role="switch" aria-checked="true"></button></div>
                <button onclick="document.body.dataset.saved='yes';this.closest('[role=dialog]').remove()">Einstellungen speichern</button>
                <button>Akzeptieren</button></div>`;
            }''')

            self.assertTrue(_save_usercentrics_essential_cookies_only(page))
            self.assertEqual(page.locator('body').get_attribute('data-saved'), 'yes')
            browser.close()

    def test_usercentrics_aria_pressed_optional_toggle_is_disabled(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('''<div role="dialog"><h2>Wir respektieren Ihre Privatsphäre</h2>
                <div><span>Funktionell</span><button aria-pressed="true" onclick="this.setAttribute('aria-pressed','false')"></button></div>
                <div><span>Essenziell</span><button aria-pressed="true"></button></div>
                <button onclick="document.body.dataset.saved='yes';document.querySelector('[role=dialog]').remove()">Einstellungen speichern</button></div>''')

            self.assertTrue(_save_usercentrics_essential_cookies_only(page))
            self.assertEqual(page.locator('body').get_attribute('data-saved'), 'yes')
            browser.close()

    def test_linkedin_explicit_removed_job_page_is_closed_but_generic_load_error_is_not(self):
        engine, _db = _load_engine()
        page = SimpleNamespace(url="https://www.linkedin.com/jobs/view/4485455704/", title=lambda: "Jobs | LinkedIn")
        with patch.object(engine, "page_body_all", return_value="Unable to load the page. Job id provided may not be valid or the job posting has been removed."):
            self.assertTrue(engine.is_dead_listing(page))
        with patch.object(engine, "page_body_all", return_value="Unable to load the page. Check your network connection."):
            self.assertFalse(engine.is_dead_listing(page))

    def test_germany_work_authorization_does_not_infer_sponsorship_or_foreign_rights(self):
        engine, _db = _load_engine()
        cfg = {"profile": {"work_authorization_country": "Germany", "work_authorization": "User confirms full-time and part-time employment in Germany."},
               "apply": {"require_sponsorship": None}, "_job_location": "Munich, Germany"}
        self.assertEqual(engine.offline_answer(
            "Do you hold the applicable right to work in the country where the role is located?", ["No", "Yes"], cfg,
        ), "Yes")
        self.assertEqual(engine.offline_answer("Are you authorized to work in Germany?", ["No", "Yes"], cfg), "Yes")
        for question in ("Are you authorized to work in the United States?", "Will you require visa sponsorship?", "Do you have unrestricted right to work in Germany?"):
            with self.subTest(question=question):
                self.assertIsNone(engine.offline_answer(question, ["No", "Yes"], cfg))
        cfg["_job_location"] = "Paris, France"
        self.assertIsNone(engine.offline_answer("Do you hold the applicable right to work in the country where the role is located?", ["No", "Yes"], cfg))

    def test_linkedin_alternate_email_choice_must_be_explicit(self):
        engine, _db = _load_engine()
        self.assertEqual(
            engine._linkedin_alternate_email_option_index(
                ["Old saved email", "Use another email address"]
            ),
            1,
        )
        self.assertIsNone(
            engine._linkedin_alternate_email_option_index(
                ["Old saved email", "Personal", "Work"]
            )
        )

    def test_linkedin_phone_strips_german_dial_code_only_when_picker_is_present(self):
        engine, _db = _load_engine()

        class PhoneField:
            def __init__(self, dial_code): self.dial_code = dial_code
            def evaluate(self, _script): return self.dial_code

        self.assertEqual(
            engine._linkedin_phone_for_field(PhoneField("49"), "+49 151 00000000"),
            "15100000000",
        )
        self.assertEqual(
            engine._linkedin_phone_for_field(PhoneField(""), "+49 151 00000000"),
            "+49 151 00000000",
        )

    def test_cookie_banner_essential_only_choice_is_recognized(self):
        engine, _db = _load_engine()
        self.assertIn("nur erforderliche cookies erlauben", engine._COOKIE_REJECT_PATS)

    def test_employer_application_handoff_requires_visible_exact_apply_link(self):
        engine, _db = _load_engine()

        class Anchor:
            def __init__(self, label, href, visible=True):
                self.label, self.href, self.visible = label, href, visible
            def is_visible(self, timeout=None): return self.visible
            def inner_text(self, timeout=None): return self.label
            def get_attribute(self, name): return self.href if name == "href" else None

        class Anchors:
            def __init__(self, rows): self.rows = rows
            def count(self): return len(self.rows)
            def nth(self, index): return self.rows[index]

        class Page:
            url = "https://www.tgw-group.com/de/karriere/job"
            def __init__(self, rows): self.rows = rows
            def locator(self, _selector): return Anchors(self.rows)

        self.assertEqual(
            _explicit_employer_application_url(Page([
                Anchor("Mehr erfahren", "/details"),
                Anchor("JETZT BEWERBEN", "https://recruiting.tgw-group.com/apply/job"),
            ])),
            ("https://recruiting.tgw-group.com/apply/job", "JETZT BEWERBEN"),
        )
        self.assertIsNone(_explicit_employer_application_url(Page([
            Anchor("Jetzt bewerben", "/apply", visible=False),
            Anchor("Apply", "/apply"),
        ])))

    def test_zero_field_page_with_captcha_is_classified_as_blocked(self):
        engine, _db = _load_engine()
        with patch.object(engine, "has_captcha", return_value=True):
            reason = engine._zero_field_manual_reason(object(), 0)
        self.assertIn("captcha", reason)
        self.assertNotIn("form may not have loaded", reason)

    def test_zero_field_page_without_blocker_keeps_load_failure_reason(self):
        engine, _db = _load_engine()
        with patch.object(engine, "has_captcha", return_value=False), patch.object(
            engine, "is_bot_wall", return_value=False
        ):
            reason = engine._zero_field_manual_reason(object(), 0)
        self.assertIn("only 0 field(s) filled", reason)

    def test_required_phone_fallback_uses_national_number_with_selected_german_code(self):
        from playwright.sync_api import sync_playwright

        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            options = {"headless": True}
            chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
            executable = next((path for path in (chrome, edge) if path.is_file()), None)
            if executable:
                options["executable_path"] = str(executable)
            try:
                browser = playwright.chromium.launch(**options)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
            page = browser.new_page()
            page.set_content("""<!doctype html><body>
              <label>Country code <select><option selected>Germany (+49)</option></select></label>
              <label>Phone number <input id="phone" type="tel" required value="+49 170 12345678"></label>
            </body>""")
            filled = engine._fill_required_phone(
                page, {"profile": {"phone": "+49 170 12345678"}},
            )
            self.assertEqual(filled, 1)
            self.assertEqual(page.locator("#phone").input_value(), "17012345678")
            browser.close()

    def test_required_resume_audit_accepts_uploaded_file_widget_chip(self):
        from playwright.sync_api import sync_playwright

        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            options = {"headless": True}
            chrome = Path(r"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")
            edge = Path(r"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe")
            executable = next((path for path in (chrome, edge) if path.is_file()), None)
            if executable:
                options["executable_path"] = str(executable)
            try:
                browser = playwright.chromium.launch(**options)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
            page = browser.new_page()
            page.set_content("""<!doctype html><form>
              <div class="ashby-application-form-field-entry">
                <label for="resume">Resume*</label>
                <input id="resume" type="file" required>
                <div>Candidate_Example_CV.pdf</div>
                <button type="button" aria-label="Remove file">×</button>
              </div>
            </form>""")
            self.assertNotIn("Resume", engine.required_field_issues(page))
            browser.close()

    def test_required_audit_does_not_inherit_sibling_asterisks(self):
        from playwright.sync_api import sync_playwright

        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            options = {"headless": True}
            chrome = Path(r"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")
            edge = Path(r"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe")
            executable = next((path for path in (chrome, edge) if path.is_file()), None)
            if executable:
                options["executable_path"] = str(executable)
            try:
                browser = playwright.chromium.launch(**options)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
            page = browser.new_page()
            page.set_content("""<!doctype html><form>
              <div role="group">
                <label for="email">Email*</label>
                <input id="email" type="email" required value="candidate@example.com">
                <label for="birthday">Birthday</label>
                <input id="birthday" type="date">
              </div>
            </form>""")
            issues = engine.required_field_issues(page)
            self.assertNotIn("Birthday", issues)
            browser.close()

    def test_linkedin_easy_apply_uses_confirmed_cached_answers(self):
        from playwright.sync_api import sync_playwright

        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            options = {"headless": True}
            chrome = Path(r"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")
            edge = Path(r"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe")
            executable = next((path for path in (chrome, edge) if path.is_file()), None)
            if executable:
                options["executable_path"] = str(executable)
            try:
                browser = playwright.chromium.launch(**options)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
            page = browser.new_page()
            page.set_content("""<!doctype html><div role="dialog"><h2>Apply to Bluebird</h2>
              <label>How many years of work experience do you have with PyTorch?
                <input aria-label="How many years of work experience do you have with PyTorch?" type="text">
              </label>
              <label>What was the largest number of GPUs you used in one training job?
                <input aria-label="What was the largest number of GPUs you used in one training job?" type="text">
              </label>
            </div>""")

            def cached_answer(_con, key):
                if "pytorch" in key:
                    return "3"
                if "largest number of gpus" in key:
                    return "20"
                return None

            with patch.object(engine.db, "get_qa_answer", side_effect=cached_answer):
                filled = engine._fill_linkedin_application_dialog(
                    page,
                    {"profile": {}, "active_persona": "appsec", "apply": {}},
                    {"company": "Bluebird", "title": "Senior Machine Learning Engineer"},
                    None,
                    None,
                )
            self.assertEqual(filled, 2)
            self.assertEqual(
                [page.locator("input").nth(i).input_value() for i in range(2)],
                ["3", "20"],
            )
            browser.close()

    def test_linkedin_dialog_fills_hidden_native_start_date_radios(self):
        from playwright.sync_api import sync_playwright

        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            )
            page = browser.new_page()
            page.set_content('''<div role="dialog"><h2>Apply to RoboService</h2>
              <fieldset><span>When can you start?</span>
              <label><input style="width:0;height:0" type="radio" name="start"
                aria-label="When can you start?" value="now">Immediately</label>
              <label><input style="width:0;height:0" type="radio" name="start"
                aria-label="When can you start?" value="month">Within one month</label>
              </fieldset><fieldset><span>Have you built this proprietary system?</span>
              <label><input type="radio" name="unknown"
                aria-label="Have you built this proprietary system?" value="yes">Yes</label>
              <label><input type="radio" name="unknown"
                aria-label="Have you built this proprietary system?" value="no">No</label>
              </fieldset>
            </div>''')
            filled = engine._fill_linkedin_application_dialog(
                page, {"profile": {"notice_period": "Immediately"}, "apply": {}},
                {"company": "RoboService"}, None, None,
            )
            self.assertEqual(filled, 1)
            self.assertTrue(page.locator('input[value="now"]').is_checked())
            self.assertEqual(page.locator('input[name="unknown"]:checked').count(), 0)
            page.locator('input').evaluate_all("els => els.forEach(e => {e.removeAttribute('name'); e.removeAttribute('aria-label'); e.checked=false;})")
            filled = engine._fill_linkedin_application_dialog(
                page, {"profile": {"notice_period": "Immediately"}, "apply": {}},
                {"company": "RoboService"}, None, None,
            )
            self.assertEqual(filled, 1)
            self.assertTrue(page.locator('input[value="now"]').is_checked())
            self.assertEqual(page.locator('fieldset').nth(1).locator('input:checked').count(), 0)
            self.assertEqual(page.locator('input[name]').count(), 0)
            browser.close()

    def test_residence_country_and_voluntary_recording_are_not_confused_with_city_or_privacy(self):
        from playwright.sync_api import sync_playwright
        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            )
            page = browser.new_page()
            page.set_content('''<form>
              <label for="residence">What is your country of residence?</label><input id="residence">
              <fieldset><legend>I have read the required candidate privacy notice *</legend>
                <label><input id="privacy" type="checkbox" required>Yes</label>
              </fieldset>
              <fieldset><legend>Are you open to relocation?</legend>
                <label><input type="radio" name="relocation" value="yes">Yes</label>
                <label><input type="radio" name="relocation" value="no">No</label>
              </fieldset>
              <fieldset><legend>Do you hold the right to work? *</legend>
                <label><input type="radio" name="permit" value="yes">Yes</label>
                <label><input type="radio" name="permit" value="no">No</label>
              </fieldset>
              <fieldset><legend>Optional interview recording with Metaview. Participation is entirely voluntary.
                Please see our privacy policy here. *</legend>
                <label><input type="radio" name="recording" value="yes" checked>Yes</label>
                <label><input type="radio" name="recording" value="no">No</label>
              </fieldset>
            </form>''')
            cfg = {"profile": {"country": "Germany", "location": "Example City"},
                   "apply": {"answers": {}, "dropdown_answers": {}}}
            self.assertTrue(engine.fill_field(page.locator('#residence'), cfg))
            self.assertEqual(page.locator('#residence').input_value(), 'Germany')
            page.locator('#residence').fill('')
            engine.fill_location(page, cfg)
            self.assertEqual(page.locator('#residence').input_value(), 'Germany')
            _enforce_authorized_consent_choices(page)
            self.assertTrue(page.locator('#privacy').is_checked())
            self.assertTrue(page.locator('input[name="recording"][value="no"]').is_checked())
            self.assertEqual(_authorized_consent_issues(page), [])
            browser.close()

    def test_image_number_verification_is_detected_without_solving(self):
        from playwright.sync_api import sync_playwright

        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            options = {"headless": True}
            chrome = Path(r"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")
            edge = Path(r"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe")
            executable = next((path for path in (chrome, edge) if path.is_file()), None)
            if executable:
                options["executable_path"] = str(executable)
            try:
                browser = playwright.chromium.launch(**options)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
            page = browser.new_page()
            page.set_content("""<!doctype html><title>Apply</title><div>
              <label for="answer">Enter the number *</label>
              <img width="140" height="42" alt="challenge" src="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' width='140' height='42'><text x='5' y='30'>5 + 3</text></svg>">
              <input id="answer" required>
            </div>""")
            self.assertTrue(engine.has_captcha(page))
            browser.close()

    def test_application_privacy_yes_and_bewerberpool_no_are_selected(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            options = {"headless": True}
            chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
            executable = next((path for path in (chrome, edge) if path.is_file()), None)
            if executable:
                options["executable_path"] = str(executable)
            try:
                browser = playwright.chromium.launch(**options)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
            page = browser.new_page()
            page.set_content("""<!doctype html><form>
                  <fieldset>
                    <legend>Einwilligungserklärung Datenschutz (Bewerbung) *</legend>
                    <label><input type="radio" name="application_privacy" value="yes" required> Ja</label>
                    <label><input type="radio" name="application_privacy" value="no"> Nein</label>
                  </fieldset>
                  <fieldset>
                    <legend>Einwilligung erweiterte Verwendung</legend>
                    <p>Ich willige ein, dass meine Daten im Bewerberpool gespeichert und für weitere Stellenangebote genutzt werden.</p>
                    <label><input type="radio" name="bewerberpool" value="yes"> Ja</label>
                    <label><input type="radio" name="bewerberpool" value="no"> Nein</label>
                  </fieldset>
                  <fieldset>
                    <legend>Datenschutz für Bewerbung *</legend>
                    <select id="privacy_select"><option value="">Bitte auswählen</option><option value="yes">Ich stimme zu</option><option value="no">Ich stimme nicht zu</option></select>
                  </fieldset>
                  <fieldset>
                    <legend>Weitergabe der Bewerbung an Tochtergesellschaften</legend>
                    <select id="subsidiary_select"><option value="">Bitte auswählen</option><option value="yes">Ich stimme zu</option><option value="no">Ich stimme nicht zu</option></select>
                  </fieldset>
                </form>""")
            changed = _enforce_authorized_consent_choices(page)
            self.assertEqual(changed, 4)
            self.assertTrue(
                page.locator('input[name="application_privacy"][value="yes"]').is_checked(),
                page.locator("input").evaluate_all("els => els.map(el => [el.name, el.value, el.checked])"),
            )
            self.assertTrue(page.locator('input[name="bewerberpool"][value="no"]').is_checked())
            self.assertEqual(page.locator("#privacy_select").input_value(), "yes")
            self.assertEqual(page.locator("#subsidiary_select").input_value(), "no")
            self.assertEqual(_authorized_consent_issues(page), [])
            browser.close()

    def test_hidden_required_privacy_clone_does_not_block_checked_visible_consent(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            options = {"headless": True}
            chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
            executable = next((path for path in (chrome, edge) if path.is_file()), None)
            if executable:
                options["executable_path"] = str(executable)
            try:
                browser = playwright.chromium.launch(**options)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
            page = browser.new_page()
            page.set_content('''<!doctype html><form>
              <label><input id="privacy" type="checkbox" required checked>
                Ich willige in die Datenverarbeitung gemäß der Datenschutzerklärung von Stellenpakete.de ein.*
              </label>
              <div style="display:none"><label><input type="checkbox" required>
                Ich willige in die Datenverarbeitung gemäß der Datenschutzerklärung von Stellenpakete.de ein.*
              </label></div>
            </form>''')
            self.assertEqual(_authorized_consent_issues(page), [])
            browser.close()

    def test_optional_checkbox_accessible_name_is_cleared_in_shared_dialog(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            options = {"headless": True}
            chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
            executable = next((path for path in (chrome, edge) if path.is_file()), None)
            if executable:
                options["executable_path"] = str(executable)
            try:
                browser = playwright.chromium.launch(**options)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
            page = browser.new_page()
            page.set_content('''<div role="dialog">
              <label><input type="checkbox" aria-label="Mark job as a top choice"></label>
              <label><input id="follow" type="checkbox" aria-label="Follow T&amp;S to stay up to date with their page" checked></label>
              <button>Submit application</button>
            </div>''')
            self.assertGreaterEqual(_enforce_authorized_consent_choices(page), 1)
            self.assertFalse(page.locator("#follow").is_checked())
            self.assertEqual(_authorized_consent_issues(page), [])
            browser.close()

    def test_unrelated_select_is_not_misread_as_optional_consent(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            options = {"headless": True}
            chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
            executable = next((path for path in (chrome, edge) if path.is_file()), None)
            if executable:
                options["executable_path"] = str(executable)
            try:
                browser = playwright.chromium.launch(**options)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
            page = browser.new_page()
            page.set_content('''<form>
              <label>Country<select id="country"><option selected>Deutschland</option></select></label>
              <label><input id="follow" type="checkbox" aria-label="Follow T&amp;S to stay up to date with their page" checked></label>
              <p>Die Unternehmen verarbeiten personenbezogene Daten für einen Zeitraum von 24 Monaten.</p>
            </form>''')
            _enforce_authorized_consent_choices(page)
            self.assertFalse(page.locator("#follow").is_checked())
            self.assertEqual(_authorized_consent_issues(page), [])
            browser.close()

    def test_xing_application_route_must_match_sheet_listing_id(self):
        expected = {
            "_job_agent_original_url": "https://www.xing.com/jobs/aachen-research-role-158386587",
            "company": "RWTH Aachen University",
            "title": "Research Assistant Physical AI",
        }
        mismatch = _xing_route_mismatch_reason(
            expected,
            "https://www.xing.com/jobs/custom-apply/aachen-ml-engineer-158652222",
        )
        self.assertIn("158652222", mismatch)
        self.assertIn("158386587", mismatch)
        self.assertIsNone(_xing_route_mismatch_reason(
            expected,
            "https://www.xing.com/jobs/custom-apply/aachen-research-role-158386587",
        ))
        self.assertIsNone(_xing_route_mismatch_reason(
            {**expected, "_job_agent_original_url": "https://example.org/jobs/158386587"},
            "https://www.xing.com/jobs/custom-apply/158652222",
        ))

    def test_xing_handoff_rejects_a_different_employer_brand(self):
        reason = application_identity_mismatch(
            expected_title="Automation & Safety Software Engineer",
            expected_company="Magazino GmbH",
            source_url="https://www.xing.com/jobs/munich-automation-safety-158804979",
            target_url="https://careers.hensoldt.com/login",
            page_title="HENSOLDT Employee Login",
            headings=["Employee Login"],
            body="HENSOLDT Career Opportunities. Sign in.",
        )
        self.assertIn("hensoldt", reason.casefold())

    def test_xing_handoff_rejects_foreign_host_even_when_source_page_matches_company(self):
        reason = application_identity_mismatch(
            expected_title="Software Engineer (m/w/d)",
            expected_company="Akkodis Germany Tech Experts GmbH",
            source_url="https://www.xing.com/jobs/gilching-software-engineer-robotics-mobile-manipulation-159160293",
            target_url="https://jobs.hensoldt.net/job/Taufkirchen-Softwareingenieur-embedded/1363559055",
            page_title="Akkodis Germany Tech Experts GmbH — Software Engineer Robotics",
            headings=["Software Engineer"],
            body="Akkodis Germany Tech Experts GmbH. HENSOLDT Employee Login.",
        )
        self.assertIn("hensoldt", reason.casefold())

    def test_xing_handoff_allows_expected_employer_host(self):
        self.assertIsNone(application_identity_mismatch(
            expected_title="Automation & Safety Software Engineer",
            expected_company="Magazino GmbH",
            source_url="https://www.xing.com/jobs/munich-automation-safety-158804979",
            target_url="https://magazino.softgarden.io/apply",
            page_title="Apply for Automation and Safety Software Engineer",
            headings=["Automation & Safety Software Engineer"],
            body="Magazino application form.",
        ))

    def test_xing_handoff_allows_employer_brand_in_compound_careers_domain(self):
        self.assertIsNone(application_identity_mismatch(
            expected_title="Software Engineer",
            expected_company="SCHIESSER GmbH",
            source_url="https://www.xing.com/jobs/example-158804979",
            target_url="https://www.zukunft-schiesser.com/career/login",
            page_title="Employee Login",
            headings=["Employee Login"],
            body="Sign in to continue.",
        ))

    def test_xing_handoff_allows_tgw_group_company_domain(self):
        self.assertIsNone(application_identity_mismatch(
            expected_title="Process & IT Consultant Mobile Robotics",
            expected_company="TGW Logistics GmbH",
            source_url="https://www.xing.com/jobs/wels-process-it-consultant-mobile-robotics-158605128",
            target_url="https://www.tgw-group.com/career/jobs/example",
            page_title="TGW Logistics - Careers",
            headings=["Process & IT Consultant Mobile Robotics"],
            body="TGW Logistics GmbH job application.",
        ))

    def test_xing_handoff_allows_employer_ats_subdomain_with_short_brand_token(self):
        self.assertIsNone(application_identity_mismatch(
            expected_title="Process & IT Consultant Mobile Robotics",
            expected_company="TGW Logistics GmbH",
            source_url="https://www.xing.com/jobs/wels-process-it-consultant-mobile-robotics-158605128",
            target_url="https://recruiting.tgw-group.com/process-it-consultant-mobile-robotics-de-f1131.html",
            page_title="Apply now",
            headings=["Application"],
            body="",
        ))

    def test_xing_listing_host_is_not_misclassified_as_a_foreign_employer(self):
        self.assertIsNone(application_identity_mismatch(
            expected_title="AI Transformation Specialist (m/w/d)",
            expected_company="GRIMME Landmaschinenfabrik SE & Co. KG",
            source_url="https://www.xing.com/jobs/damme-ai-transformation-specialist-158064153",
            target_url="https://www.xing.com/jobs/damme-ai-transformation-specialist-158064153",
            page_title="AI Transformation Specialist (m/w/d)",
            headings=["AI Transformation Specialist (m/w/d)"],
            body="GRIMME Landmaschinenfabrik SE & Co. KG",
        ))

    def test_xing_handoff_allows_generic_sap_successfactors_tenant_host(self):
        self.assertIsNone(application_identity_mismatch(
            expected_title="AI Transformation Specialist (m/w/d)",
            expected_company="GRIMME Landmaschinenfabrik SE & Co. KG",
            source_url="https://www.xing.com/jobs/damme-ai-transformation-specialist-158064153",
            target_url="https://career55.sapsf.eu/process-apply",
            page_title="AI Transformation Specialist (m/w/d)",
            headings=["AI Transformation Specialist"],
            body="GRIMME Landmaschinenfabrik SE & Co. KG application.",
        ))

    def test_xing_handoff_allows_government_job_portal_when_page_identifies_employer(self):
        self.assertIsNone(application_identity_mismatch(
            expected_title="Research Assistant Physical AI Robot Learning",
            expected_company="RWTH Aachen University",
            source_url="https://www.xing.com/jobs/aachen-physical-ai-robot-learning-158386587",
            target_url="https://www.service.bund.de/IMPORTE/Stellenangebote/role.html",
            page_title="Research Assistant Physical AI Robot Learning — RWTH Aachen University",
            headings=["RWTH Aachen University"],
            body="Employer: RWTH Aachen University. Application details are on the university website.",
        ))

    def test_xing_matching_application_route_id_allows_generic_login_gate(self):
        self.assertIsNone(application_identity_mismatch(
            expected_title="Senior Robotics Software Engineer",
            expected_company="Brunel GmbH",
            source_url="https://www.xing.com/jobs/muenchen-senior-robotics-engineer-159159957",
            target_url="https://www.xing.com/jobs/external-apply/muenchen-senior-robotics-engineer-159159957",
            page_title="Welcome back!",
            headings=["E-mail", "Password"],
            body="Log in to continue.",
        ))

    def test_xing_different_application_route_id_stays_blocked(self):
        reason = application_identity_mismatch(
            expected_title="Senior Robotics Software Engineer",
            expected_company="Brunel GmbH",
            source_url="https://www.xing.com/jobs/muenchen-senior-robotics-engineer-159159957",
            target_url="https://www.xing.com/jobs/external-apply/other-role-158064153",
            page_title="Welcome back!",
            headings=["E-mail", "Password"],
            body="Log in to continue.",
        )
        self.assertIn("does not identify the expected listing", reason)

    def test_xing_step_does_not_treat_selected_country_helper_as_validation_error(self):
        self.assertFalse(_xing_step_has_validation_blocker(
            "Which country do you live in? Please select Germany. Continue"
        ))
        self.assertTrue(_xing_step_has_validation_blocker(
            "Phone number is required"
        ))

    def test_xing_embedded_wizard_is_detected_without_an_apply_route(self):
        class Body:
            def inner_text(self, timeout=0):
                return (
                    "Your application for the role of Senior Engineer at Batch Robotics. "
                    "Step 4 of 5. Add your documents."
                )

        class Page:
            url = "https://www.xing.com/jobs/munich-senior-engineer-123456789"

            @staticmethod
            def locator(_selector):
                return Body()

        self.assertTrue(_is_xing_application_page(Page()))

    def test_xing_embedded_wizard_rejects_an_unrelated_saved_application(self):
        class Body:
            def inner_text(self, timeout=0):
                return (
                    "Your application for the role of Senior Robotics Engineer - State Estimation, "
                    "VIO & Sensor Fusion at Promethion Industries. Step 1 of 4. "
                    "How can Promethion Industries contact you?"
                )

        class Page:
            url = "https://www.xing.com/jobs/gilching-software-engineer-robotics-159160293"

            @staticmethod
            def locator(_selector):
                return Body()

        mismatch = _xing_embedded_wizard_mismatch_reason(
            Page(),
            {
                "title": "Software Engineer (m/w/d)",
                "company": "Akkodis Germany Tech Experts GmbH",
            },
        )
        self.assertIn("Promethion Industries", mismatch)
        self.assertIn("no fields were changed", mismatch)

    def test_xing_phone_replaces_invalid_prefill_with_confirmed_local_format(self):
        class Body:
            def inner_text(self, timeout=0):
                return "Your application for the role of Engineer at Example GmbH. Step 1 of 4. Germany (+49)."

        class Field:
            def __init__(self):
                self.value = "+49 170 00000000"
            def is_visible(self, timeout=0):
                return True
            def input_value(self, timeout=0):
                return self.value
            def fill(self, value, timeout=0):
                self.value = value
            def press(self, key, timeout=0):
                return None

        class Fields:
            def __init__(self, field):
                self.field = field
            def count(self):
                return 1
            def nth(self, _index):
                return self.field

        class Page:
            url = "https://www.xing.com/jobs/example-123456789"
            def __init__(self):
                self.field = Field()
            def locator(self, selector):
                return Body() if selector == "body" else Fields(self.field)

        page = Page()
        self.assertEqual(
            _fill_xing_confirmed_local_phone(page, {"profile": {"phone": "+49 170 12345678"}}),
            1,
        )
        self.assertEqual(page.field.value, "17012345678")

    def test_xing_save_prompt_is_closed_without_selecting_quit(self):
        class Page:
            def __init__(self):
                self.dismissed = False
            def evaluate(self, _script):
                self.dismissed = True
                return True
            def locator(self, selector):
                if selector == "body":
                    return SimpleNamespace(
                        inner_text=lambda timeout=0: "Application wizard" if self.dismissed else "Application wizard"
                    )
                raise AssertionError(selector)
            def wait_for_timeout(self, _milliseconds):
                return None

        page = Page()
        self.assertTrue(_dismiss_xing_save_prompt(page))
        self.assertTrue(page.dismissed)

    def test_xing_discard_confirmation_closes_without_discarding_form(self):
        class Page:
            def __init__(self):
                self.dismissed = False
            def evaluate(self, _script):
                self.dismissed = True
                return True
            def locator(self, selector):
                if selector == "body":
                    return SimpleNamespace(inner_text=lambda timeout=0: (
                        "Your application for the role of Batch Robotics. Step 1 of 5"
                        if self.dismissed else
                        "Discard application? We recommend you e-mail this job ad to yourself"
                    ))
                raise AssertionError(selector)
            def wait_for_timeout(self, _milliseconds):
                return None

        page = Page()
        self.assertTrue(_dismiss_xing_discard_confirmation(page))
        self.assertTrue(page.dismissed)

    def test_cv_attached_as_cover_letter_does_not_suppress_explicit_cv_upload(self):
        class Body:
            def inner_text(self, timeout=0):
                return "Anschreiben / Cover letter CV.pdf Datei entfernen"

        class Field:
            def __init__(self):
                self.names = []
                self.uploaded = False
            def evaluate(self, script, *args):
                if "const attrs" in script:
                    return "Lebenslauf / CV"
                if "Array.from(el.files" in script:
                    return self.names
                if "(el, filename)" in script:
                    return False
                raise AssertionError("Unexpected upload evaluation")
            def set_input_files(self, path, timeout=0):
                self.uploaded = True
                self.names = [Path(path).name]

        class Page:
            def __init__(self):
                self.field = Field()
                self.frames = []
            def locator(self, selector):
                if selector == "body":
                    return Body()
                if selector == 'input[type="file"]':
                    return SimpleNamespace(count=lambda: 1, nth=lambda _index: self.field)
                raise AssertionError(selector)
            def wait_for_timeout(self, _milliseconds):
                return None

        page = Page()
        self.assertTrue(_ensure_explicit_cv_upload(page, PROJECT / "application_documents" / "CV.pdf"))
        self.assertTrue(page.field.uploaded)
        self.assertEqual(page.field.names, ["CV.pdf"])

    def test_kempten_custom_select_matches_inaccessible_host_by_accessible_name(self):
        class Control:
            def get_attribute(self, name):
                return "AnredePflichtfeld" if name == "aria-label" else None
            def evaluate(self, _script):
                return ""

        class Controls:
            def __init__(self, control):
                self.control = control
            def count(self):
                return 1
            def nth(self, _index):
                return self.control

        class Page:
            def __init__(self):
                self.control = Control()
            def locator(self, _selector):
                return Controls(self.control)

        page = Page()
        self.assertIs(_kempten_labeled_control(page, r"Anrede"), page.control)

    def test_candidate_cfg_includes_confirmed_structured_address_and_salutation(self):
        config = SimpleNamespace(
            DOCUMENTS_DIR=PROJECT / "application_documents",
            APPLICATION_EMAIL="",
            APPLICATION_FORM_TIMEOUT_SECONDS=1200,
            ALTER_COVER_LETTER_BEFORE_APPLY=True,
            DEEPSEEK_API_KEY="",
            AI_MODEL="deepseek-chat",
            BROWSER_EXECUTABLE_PATH="",
        )
        cfg = _candidate_cfg(
            {"name": "Alex Example", "education": [], "skills": {}, "job_source": "StepStone",
             "job_employment_type": "Full-time"},
            config,
            PROJECT / "application_documents" / "CV.pdf",
        )
        self.assertEqual(cfg["profile"]["street"], "Example Street")
        self.assertEqual(cfg["profile"]["house_number"], "14")
        self.assertEqual(cfg["profile"]["postal_code"], "12345")
        self.assertEqual(cfg["profile"]["degree"], "M.Sc. Example Studies")
        self.assertEqual(cfg["profile"]["date_of_birth"], "1990-01-01")
        self.assertEqual(cfg["profile"]["annual_salary_expectation"], "42000")
        self.assertEqual(cfg["profile"]["birthplace"], "Example City, Example Country")
        self.assertEqual(cfg["profile"]["place_of_birth"], "Example City, Example Country")
        self.assertEqual(cfg["profile"]["gender"], "Female")
        self.assertEqual(cfg["profile"]["registration_fallback_email"], "candidate@example.com")
        self.assertEqual(cfg["profile"]["robot_imitation_learning_years"], 2)
        self.assertEqual(
            cfg["apply"]["dropdown_answers"]["Which country do you live in"],
            "Example Country",
        )
        engine, _db = _load_engine()
        self.assertEqual(
            engine._match_dropdown_answer("Gender", cfg["apply"]["dropdown_answers"]),
            "Female",
        )
        self.assertEqual(
            engine._match_dropdown_answer("Do you have a severe disability?", cfg["apply"]["dropdown_answers"]),
            "Yes",
        )
        self.assertEqual(
            engine._match_dropdown_answer("When can you start?", cfg["apply"]["dropdown_answers"]),
            "Available within 30 days",
        )
        self.assertEqual(
            engine._match_dropdown_answer(
                "What is your expected gross annual salary in EUR?",
                cfg["apply"]["dropdown_answers"],
            ),
            "42000",
        )
        self.assertEqual(
            engine._match_dropdown_answer(
                "Are you willing to relocate to Munich?",
                cfg["apply"]["dropdown_answers"],
            ),
            "Yes",
        )
        self.assertEqual(
            engine._match_dropdown_answer(
                "What is your work authorization status for Germany?",
                cfg["apply"]["dropdown_answers"],
            ),
            "I can work here, but only for a limited time",
        )
        self.assertEqual(
            engine._match_dropdown_answer("Arbeitserlaubnis", cfg["apply"]["dropdown_answers"]),
            None,
        )
        profile = {
            "visa_status": "Job seeker visa, Temporary Permit Type A",
            "work_authorization": "Synthetic profile confirms full-time and part-time work authorization in the example region.",
            "robot_imitation_learning_years": 2,
            "earliest_start_date": "Available within 30 days",
        }
        self.assertEqual(
            engine._confirmed_profile_dropdown_option(
                "How many years of professional experience do you have in imitation or reinforcement learning on real robots?",
                ["No professional experience", "1 year"], profile,
            ),
            None,
        )
        self.assertEqual(
            engine._confirmed_profile_dropdown_option(
                "What is your work authorization status for Germany?",
                ["I can work here without any restrictions", "I can work here, but only for a limited time",
                 "I can work here, but only for my current employer", "I can't work here yet"], profile,
            ),
            "I can work here, but only for a limited time",
        )
        self.assertEqual(
            engine._confirmed_profile_dropdown_option(
                "Arbeitserlaubnis",
                ["EU mit unbefristeter Arbeitserlaubnis", "EU mit befristeter Arbeitserlaubnis",
                 "Nicht EU mit unbefristeter Arbeitserlaubnis", "Nicht EU mit befristeter Arbeitserlaubnis"], profile,
            ),
            None,
        )
        self.assertEqual(
            engine._match_dropdown_answer(
                "Which country do you live in?",
                cfg["apply"]["dropdown_answers"],
            ),
            "Example Country",
        )
        self.assertIsNone(
            engine._match_dropdown_answer(
                "Which country are you a citizen of?",
                cfg["apply"]["dropdown_answers"],
            )
        )
        self.assertEqual(cfg["apply"]["dropdown_answers"]["Anrede"], "Frau")
        self.assertEqual(
            cfg["apply"]["dropdown_answers"][
                "Waren Sie bereits beim Freistaat Bayern beschäftigt"
            ],
            "Yes",
        )
        self.assertEqual(
            cfg["apply"]["dropdown_answers"][
                "Liegt bei Ihnen eine Schwerbehinderung bzw. eine Gleichstellung gemäß SGB IX vor"
            ],
            "Yes",
        )
        self.assertEqual(
            cfg["apply"]["dropdown_answers"][
                "Wo haben Sie von unserer Ausschreibung erfahren"
            ],
            "StepStone",
        )
        self.assertEqual(cfg["apply"]["answers"]["referral_source"], "StepStone")

    def test_confirmed_contact_fields_use_full_combined_address_and_distinguish_birthplace(self):
        class Control:
            def __init__(self, label, value=""):
                self.label, self.value = label, value
            def evaluate(self, script):
                if "tagName" in script:
                    return False
                return self.label
            def input_value(self, **_kwargs):
                return self.value
            def get_attribute(self, name):
                return "text" if name == "type" else None
            def fill(self, value, **_kwargs):
                self.value = value
        class Controls:
            def __init__(self, values): self.values = values
            def count(self): return len(self.values)
            def nth(self, index): return self.values[index]
        class Page:
            def __init__(self):
                self.controls = Controls([
                    Control("Strasse und Hausnummer *", "Unrelated CV text"),
                    Control("PLZ *", "11111"),
                    Control("Ort *", "Paper"),
                    Control("Geburtsort *", ""),
                ])
            def locator(self, _selector): return self.controls
        page = Page()
        changed, unresolved = _set_confirmed_contact_fields(page, {
            "street": "Sample Road", "house_number": "14",
            "zip_code": "12345", "city": "Example City", "birthplace": "Example City, Example Country",
        })
        self.assertEqual(changed, 4)
        self.assertEqual(unresolved, [])
        self.assertEqual(page.controls.values[0].value, "Sample Road 14")
        self.assertEqual(page.controls.values[2].value, "Example City")
        self.assertEqual(page.controls.values[3].value, "Example City, Example Country")

    def test_confirmed_contact_field_answers_use_only_confirmed_profile_values(self):
        profile = {
            "street": "Example Street", "house_number": "14",
            "zip_code": "12345", "city": "Example City", "country": "Germany",
            "salutation": "Frau", "birthplace": "Example City, Example Country", "date_of_birth": "1990-01-01",
        }
        self.assertEqual(_confirmed_contact_answer("Straße und Hausnummer *", profile),
                         ("street_address", "Example Street 14"))
        self.assertEqual(_confirmed_contact_answer("Ort *", profile), ("city", "Example City"))
        self.assertEqual(_confirmed_contact_answer("Anredetitel", profile), ("salutation", "Frau"))
        self.assertEqual(_confirmed_contact_answer("Land", profile), ("country", "Germany"))
        self.assertEqual(_confirmed_contact_answer("Geburtsort *", profile), ("birthplace", "Example City, Example Country"))
        self.assertEqual(
            _confirmed_contact_answer("Geburtsdatum (TT.MM.JJJJ) *", profile),
            ("date_of_birth", "01.01.1990"),
        )
        self.assertIsNone(_confirmed_contact_answer("Current employer", profile))

    def test_required_cover_letter_upload_replaces_cv_and_verifies_visible_filename(self):
        class Upload:
            def __init__(self):
                self.filename = "Candidate_Example_CV.pdf"
                self.events = []
            def evaluate(self, script, *args):
                if "Array.from(el.files" in script:
                    return [self.filename] if self.filename else []
                if "(el, filename)" in script:
                    return str(args[0]).casefold() in self.filename.casefold()
                return "anschreiben Ansschreiben / Komplette Unterlagen *"
            def set_input_files(self, path, **_kwargs):
                self.events.append(path)
                self.filename = Path(path).name if path else ""
        class Controls:
            def __init__(self, upload): self.upload = upload
            def count(self): return 1
            def nth(self, _index): return self.upload
        class Page:
            def __init__(self, upload): self.uploads = Controls(upload)
            def locator(self, _selector): return self.uploads
        with tempfile.NamedTemporaryFile(suffix=".docx") as letter:
            upload = Upload()
            required, attached = _ensure_required_cover_letter_upload(Page(upload), letter.name)
        self.assertTrue(required)
        self.assertTrue(attached)
        self.assertTrue(upload.filename.endswith(".docx"))
        self.assertEqual(upload.events[0], [])
    def test_stepstone_transition_wait_uses_page_change_and_timeout(self):
        class Page:
            def __init__(self, raises=False): self.raises = raises
            def wait_for_function(self, expression, *, arg, timeout):
                self.expression = expression
                self.arg = arg
                self.timeout = timeout
                if self.raises:
                    raise TimeoutError("loading spinner")

        page = Page()
        self.assertTrue(_wait_for_stepstone_page_transition(
            page, "https://stepstone.de/old", "guest dialog", timeout_ms=25000,
        ))
        self.assertEqual(page.timeout, 25000)
        self.assertEqual(page.arg["beforeUrl"], "https://stepstone.de/old")
        self.assertIn("text.length < 100", page.expression)

        self.assertFalse(_wait_for_stepstone_page_transition(
            Page(raises=True), "https://stepstone.de/old", "guest dialog",
        ))

    def test_stepstone_terms_page_advances_only_after_authorized_acceptance(self):
        class Body:
            def inner_text(self, timeout=None):
                return "Schritt 1 von 3 Startseite Nutzungsbedingungen"

        class Action:
            def __init__(self): self.clicked = False
            def is_visible(self, timeout=None): return True
            def click(self, **kwargs): self.clicked = True
            def count(self): return 1
            @property
            def first(self): return self
            def nth(self, _index): return self

        class Page:
            url = "https://www.stepstone.de/job/123/application/authentication"
            def __init__(self): self.action = Action()
            def locator(self, selector):
                return Body() if selector == "body" else self.action
            def get_by_role(self, *_args, **_kwargs): return self.action
            def get_by_text(self, *_args, **_kwargs): return self.action
            def wait_for_function(self, *_args, **_kwargs): return None
            def wait_for_timeout(self, *_args, **_kwargs): return None

        page = Page()
        state = {"terms_agreement_accepted": True, "guest_path_followed": True}
        with patch("job_applier.applypilot_adapter._save_application_checkpoint"):
            self.assertTrue(_advance_stepstone_terms_page(page, {"title": "Kempten role"}, state))
        self.assertTrue(page.action.clicked)
        self.assertTrue(state["stepstone_terms_step_advanced"])

        state = {"terms_agreement_accepted": False, "guest_path_followed": True}
        self.assertFalse(_advance_stepstone_terms_page(page, {}, state))
        self.assertTrue(page.action.clicked)

    def test_applypilot_classifies_generic_german_application_documents_as_cv_slot(self):
        engine, _db = _load_engine()

        self.assertTrue(engine._is_resume_upload(
            "Bewerbungsdokumente", "Bewerbungsdokumente", ".pdf", True,
        ))
        self.assertTrue(engine._is_resume_upload(
            "application documents", "application documents", "", False,
        ))
        self.assertFalse(engine._is_resume_upload(
            "Transcript", "Transcript", ".pdf", True, is_supporting=True,
        ))
        self.assertFalse(engine._is_resume_upload(
            "formular[disability_upload]", "Nachweis einer Schwerbehinderung hochladen", ".pdf", True,
        ))
        self.assertFalse(engine._is_resume_upload(
            "proof_of_identity", "required upload", ".pdf", True,
        ))

    def test_workable_linkedin_handoff_opens_application_tab_before_filling(self):
        engine, _db = _load_engine()

        class Page:
            url = "https://apply.workable.com/animore/j/D07B9C5E20"
            field_count = 0
            has_form = False
            frames = []
            main_frame = None

            def get_by_role(self, role, name=None):
                if role == "tab" and name and name.search("APPLICATION"):
                    return ApplicationTab(self)
                return EmptyLocator()

            def locator(self, _selector):
                return FormLocator(self)

            def wait_for_timeout(self, _milliseconds):
                return None

        class EmptyLocator:
            first = None
            def __init__(self): self.first = self
            def count(self): return 0
            def is_visible(self, timeout=None): return False

        class ApplicationTab(EmptyLocator):
            def __init__(self, page):
                super().__init__()
                self.page = page
            def count(self): return 1
            def is_visible(self, timeout=None): return True
            def click(self, timeout=None):
                self.page.field_count = 5
                self.page.has_form = True

        class FormLocator(EmptyLocator):
            def __init__(self, page):
                super().__init__()
                self.page = page
            def count(self): return int(self.page.has_form)

        page = Page()
        with patch.object(engine, "_fillable_frames", return_value=[]), \
             patch.object(engine, "_application_control_count", side_effect=lambda _scope: page.field_count), \
             patch.object(engine, "dismiss_cookies"):
            self.assertTrue(engine._workable_overview(page))
            self.assertTrue(engine._open_workable_application(page))
        self.assertEqual(page.field_count, 5)

    def test_applypilot_maps_earliest_possible_start_to_today_when_immediate(self):
        from datetime import datetime, timezone
        engine, _db = _load_engine()
        question = "What is your earliest possible start date?"
        profile = {"earliest_start_date": "Immediately"}
        today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.assertEqual(
            engine._confirmed_start_date_value(question, profile, native_date=True),
            today_iso,
        )
        self.assertEqual(
            engine._confirmed_start_date_value(question, profile, native_date=False),
            datetime.now(timezone.utc).strftime("%m/%d/%Y"),
        )
        self.assertEqual(
            engine._confirmed_start_date_value(
                "Frühestmöglicher Starttermin?", profile, native_date=False,
            ),
            datetime.now(timezone.utc).strftime("%m/%d/%Y"),
        )
        self.assertIsNone(engine._confirmed_start_date_value(
            "Date of birth", profile, native_date=True,
        ))

    def test_identity_phone_match_covers_german_and_telephone_labels(self):
        engine, _db = _load_engine()
        self.assertTrue(engine._identity_field_matches("phone", "Telefon* (z.B. +49 xxx xxxxxxx)"))
        self.assertTrue(engine._identity_field_matches("phone", "Telefonnummer"))
        self.assertTrue(engine._identity_field_matches("phone", "telephone required"))
        self.assertTrue(engine._identity_field_matches("phone", "Mobile number"))
        self.assertFalse(engine._identity_field_matches("phone", "hotel preference"))

    def test_identity_match_covers_german_names_and_email_labels(self):
        engine, _db = _load_engine()
        self.assertTrue(engine._identity_field_matches("first name", "Vorname*"))
        self.assertTrue(engine._identity_field_matches("first name", "firstname"))
        self.assertTrue(engine._identity_field_matches("last name", "Nachname*"))
        self.assertTrue(engine._identity_field_matches("last name", "lastname"))
        self.assertTrue(engine._identity_field_matches("email", "E-Mail*"))
        self.assertTrue(engine._identity_field_matches("email", "email"))

    def test_bundesagentur_external_job_link_resolves_to_partner_listing(self):
        engine, _db = _load_engine()
        original = "https://www.arbeitsagentur.de/jobsuche/jobdetail/13649-13308107AB-S"
        partner = "https://www.absolventa.de/stellenangebote/13308107?utm_source=BAG"
        html = (
            '<a href="https://www.absolventa.de/stellenangebote/13308107?utm_source=BAG">'
            'Externe Seite öffnen</a>'
        )
        with patch.object(engine, "fetch_text", return_value=html):
            resolved = engine.external_apply_url({"url": original})

        self.assertEqual(resolved, partner)

    def test_stepstone_email_gate_starts_with_base_registration_email(self):
        class EmailField:
            def __init__(self, body): self.body, self.values = body, []
            def count(self): return 1
            def is_visible(self, timeout=None): return True
            def input_value(self, timeout=None): return self.values[-1] if self.values else ""
            def fill(self, value, timeout=None):
                self.values.append(value)
                self.body.text = (
                    "Wir brauchen deine E-Mail-Adresse. Gib eine gültige E-Mail-Adresse ein."
                    if "+ajob" in value else "Passwort erstellen"
                )

        class Body:
            text = "Wir brauchen deine E-Mail-Adresse, um zu checken, ob du schon einen Account hast."
            def inner_text(self, timeout=None): return self.text

        body = Body()
        email = EmailField(body)

        class Button:
            def count(self): return 1
            def is_visible(self, timeout=None): return True
            def click(self, timeout=None): return None

        class Page:
            url = "https://www.stepstone.de/job/application/authentication"
            def locator(self, selector):
                if selector == "body": return body
                if selector.startswith('input[type="email"]'): return SimpleNamespace(first=email)
                raise AssertionError(selector)
            def get_by_role(self, *_args, **_kwargs): return SimpleNamespace(first=Button())
            def wait_for_timeout(self, _milliseconds): return None

        cfg = {"email": {
            "address": "candidate+jobs@example.com",
            "registration_email": "candidate+jobs@example.com",
            "registration_fallback_email": "candidate@example.com",
        }}
        state = {"login_attempted": True, "account_required": "stale email-only attempt"}
        self.assertTrue(_stepstone_email_gate(Page(), cfg, state))
        self.assertEqual(email.values, ["candidate@example.com"])
        self.assertEqual(state["registration_email"], "candidate@example.com")
        self.assertNotIn("login_attempted", state)
        self.assertNotIn("account_required", state)
        self.assertEqual(cfg["email"]["registration_email"], "candidate@example.com")

    def test_stepstone_second_email_gate_replaces_repopulated_alias_with_base(self):
        class EmailField:
            def __init__(self): self.values = []
            def count(self): return 1
            def is_visible(self, timeout=None): return True
            def input_value(self, timeout=None): return "+".join(("candidate", "ajob@gmail.com"))
            def fill(self, value, timeout=None): self.values.append(value)

        class Body:
            text = "Wir brauchen deine E-Mail-Adresse. Gib eine gültige E-Mail-Adresse ein."
            def inner_text(self, timeout=None): return self.text

        body, email = Body(), EmailField()

        class Button:
            def count(self): return 1
            def is_visible(self, timeout=None): return True
            def click(self, timeout=None): body.text = "Passwort erstellen"

        class Page:
            url = "https://www.stepstone.de/job/application/authentication"
            def locator(self, selector):
                if selector == "body": return body
                if selector.startswith('input[type="email"]'): return SimpleNamespace(first=email)
                raise AssertionError(selector)
            def get_by_role(self, *_args, **_kwargs): return SimpleNamespace(first=Button())
            def wait_for_timeout(self, _milliseconds): return None

        state = {
            "stepstone_email_gate_attempted": True,
            "stepstone_email_gate_last_submitted_email": "candidate@example.com",
        }
        cfg = {"email": {
            "address": "candidate+jobs@example.com",
            "registration_fallback_email": "candidate@example.com",
        }}
        self.assertTrue(_stepstone_email_gate(Page(), cfg, state))
        self.assertEqual(email.values, ["candidate@example.com"])
        self.assertEqual(state["registration_email"], "candidate@example.com")

    def test_stepstone_email_gate_uses_base_once_when_page_does_not_advance(self):
        class EmailField:
            def __init__(self): self.values = []
            def count(self): return 1
            def is_visible(self, timeout=None): return True
            def fill(self, value, timeout=None): self.values.append(value)

        class Body:
            def inner_text(self, timeout=None): return "Wir brauchen deine E-Mail-Adresse, um zu checken, ob du schon einen Account hast."

        body, email = Body(), EmailField()
        class Button:
            def count(self): return 1
            def is_visible(self, timeout=None): return True
            def click(self, timeout=None): return None
        class Page:
            url = "https://www.stepstone.de/job/application/authentication"
            def locator(self, selector):
                if selector == "body": return body
                if selector.startswith('input[type="email"]'): return SimpleNamespace(first=email)
                raise AssertionError(selector)
            def get_by_role(self, *_args, **_kwargs): return SimpleNamespace(first=Button())
            def wait_for_timeout(self, _milliseconds): return None

        state = {}
        cfg = {"email":{"address":"candidate+jobs@example.com", "registration_fallback_email":"candidate@example.com"}}
        self.assertFalse(_stepstone_email_gate(Page(), cfg, state))
        self.assertEqual(email.values, ["candidate@example.com"])
        self.assertTrue(state["account_required"])
        self.assertFalse(_stepstone_email_gate(Page(), cfg, state))
        self.assertEqual(email.values, ["candidate@example.com"])

    def test_guest_application_path_is_followed_before_login_gate(self):
        class GuestAction:
            def __init__(self): self.clicked = False
            def is_visible(self, timeout=None): return not self.clicked
            def click(self, timeout=None): self.clicked = True

        class Actions:
            def __init__(self, action): self.action = action
            def count(self): return 1
            def nth(self, index): return self.action

        class EmptyActions:
            def count(self): return 0
            def nth(self, index): raise IndexError(index)

        class HiddenAction:
            def is_visible(self, timeout=None): return False
            def click(self, timeout=None): raise AssertionError("unexpected click")

        class Page:
            url = "https://www.stepstone.de/apply/guest"
            def __init__(self): self.guest = GuestAction()
            def get_by_role(self, role, name):
                if role == "link" and name.search("Nein, als Gast fortfahren"):
                    return Actions(self.guest)
                return Actions(HiddenAction())
            def locator(self, _selector): return EmptyActions()
            def wait_for_timeout(self, _milliseconds): pass

        page, state = Page(), {}
        with patch("integrations.accounts_log.get_account_for_hostname") as lookup:
            _local_account_login(None, None, {}, page, {}, state)

        self.assertTrue(page.guest.clicked)
        self.assertTrue(state.get("guest_path_followed"))
        self.assertFalse(state.get("login_attempted"))
        lookup.assert_not_called()

    def test_email_registration_cta_opens_existing_local_registration_flow(self):
        class Action:
            def __init__(self, visible, callback=None):
                self.visible, self.callback = visible, callback
            def is_visible(self, timeout=None): return self.visible
            def click(self, timeout=None):
                if self.callback:
                    self.callback()

        class Actions:
            def __init__(self, action): self.action = action
            def count(self): return 1
            def nth(self, index): return self.action

        class EmptyActions:
            def count(self): return 0
            def nth(self, index): raise IndexError(index)

        class Body:
            def inner_text(self, timeout=None): return "Create an account with email"

        class Page:
            url = "https://apply.jobware.de/jobs/123"
            def __init__(self): self.registration_clicked = False
            def get_by_role(self, role, name):
                if role == "button" and name.search("Registrieren mit E-Mail"):
                    return Actions(Action(not self.registration_clicked,
                                          lambda: setattr(self, "registration_clicked", True)))
                return Actions(Action(False))
            def locator(self, selector):
                return Body() if selector == "body" else EmptyActions()
            def wait_for_timeout(self, _milliseconds): pass
            def wait_for_selector(self, *_args, **_kwargs): raise TimeoutError()

        page, state = Page(), {}
        with patch("integrations.accounts_log.get_account_for_hostname") as lookup:
            _local_account_login(None, None, {}, page, {}, state)

        self.assertTrue(page.registration_clicked)
        self.assertTrue(state.get("email_registration_opened"))
        self.assertTrue(state.get("login_form_pending"))
        self.assertFalse(state.get("login_attempted"))
        lookup.assert_not_called()

    def setUp(self):
        self.config = SimpleNamespace(
            DOCUMENTS_DIR=PROJECT / "application_documents",
            APPLICATION_EMAIL="candidate+jobs@example.com",
            DEEPSEEK_API_KEY="test-secret",
            AI_MODEL="deepseek-chat",
            EMAIL_ADDRESS="candidate@example.com",
            EMAIL_APP_PASSWORD="mail-secret",
            REGISTRATION_FALLBACK_EMAIL="candidate@example.com",
            ALTER_COVER_LETTER_BEFORE_APPLY=True,
            BROWSER_EXECUTABLE_PATH="",
        )

    def test_cookie_manager_confirms_current_selection_before_generic_banner_handling(self):
        engine, _db = _load_engine()

        class Locator:
            def __init__(self, page, role, name):
                self.page, self.role, self.name = page, role, name
                self.matched_name = ""
            @property
            def first(self):
                return self
            def or_(self, other):
                return self if self.count() else other
            def count(self):
                return int(
                    self.role == "button"
                    and self.name.search("Meine Auswahl bestätigen") is not None
                )
            def click(self, timeout=None):
                self.page.clicked.append((self.role, self.name.pattern))

        class Page:
            def __init__(self):
                self.main_frame = self
                self.frames = []
                self.clicked = []
            def get_by_role(self, role, name):
                return Locator(self, role, name)
            def wait_for_timeout(self, _ms):
                pass

        page = Page()
        self.assertTrue(engine.dismiss_cookies(page))
        self.assertEqual(len(page.clicked), 1)
        self.assertRegex(page.clicked[0][1], "meine auswahl")

    def test_cookie_manager_rejects_optional_cookies_when_available(self):
        engine, _db = _load_engine()

        class Locator:
            def __init__(self, page, role, name):
                self.page, self.role, self.name = page, role, name
            @property
            def first(self): return self
            def or_(self, other): return self if self.count() else other
            def count(self):
                self.matched_name = "Alle Cookies ablehnen" if self.role == "button" and self.name.search("Alle Cookies ablehnen") else ""
                return int(bool(self.matched_name))
            def is_visible(self, timeout=None): return bool(self.count())
            def click(self, timeout=None): self.page.clicked.append(self.matched_name)

        class Page:
            def __init__(self):
                self.main_frame = self
                self.frames = []
                self.clicked = []
            def get_by_role(self, role, name): return Locator(self, role, name)
            def wait_for_timeout(self, _milliseconds): pass
            def evaluate(self, _script): pass

        page = Page()
        self.assertTrue(engine.dismiss_cookies(page))
        self.assertEqual(len(page.clicked), 1)
        self.assertEqual(page.clicked[0], "Alle Cookies ablehnen")

    def test_cookie_manager_prefers_ferchau_essential_choice_over_settings(self):
        from playwright.sync_api import sync_playwright
        engine, _db = _load_engine()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            page = browser.new_page()
            page.set_content('''<button onclick="document.body.dataset.choice='all'">Cookies akzeptieren</button>
                <button onclick="document.body.dataset.choice='essential'">Essentielle Cookies akzeptieren</button>
                <button onclick="document.body.dataset.choice='settings'">Cookie-Einstellungen konfigurieren</button>''')
            self.assertTrue(engine.dismiss_cookies(page))
            self.assertEqual(page.locator('body').get_attribute('data-choice'), 'essential')
            browser.close()

    def test_cookie_manager_opens_settings_then_selects_essential_only(self):
        engine, _db = _load_engine()

        class Locator:
            def __init__(self, page, role, name):
                self.page, self.role, self.name = page, role, name
                self.match = ""
            @property
            def first(self): return self
            def or_(self, other): return self if self.count() else other
            def count(self):
                if self.role != "button": return 0
                if not self.page.settings_open and self.name.search("Einstellungen oder ablehnen"):
                    self.match = "Einstellungen oder ablehnen"
                elif self.page.settings_open and self.name.search("nur notwendige cookies"):
                    self.match = "Nur notwendige Cookies"
                else:
                    self.match = ""
                return int(bool(self.match))
            def is_visible(self, timeout=None): return bool(self.count())
            def click(self, timeout=None):
                self.page.clicked.append(self.match)
                if self.match == "Einstellungen oder ablehnen":
                    self.page.settings_open = True

        class Page:
            def __init__(self):
                self.main_frame = self
                self.frames = []
                self.clicked = []
                self.settings_open = False
            def get_by_role(self, role, name): return Locator(self, role, name)
            def wait_for_timeout(self, _milliseconds): pass
            def evaluate(self, _script): pass

        page = Page()
        self.assertTrue(engine.dismiss_cookies(page))
        self.assertEqual(page.clicked, ["Einstellungen oder ablehnen", "Nur notwendige Cookies"])

    def test_xing_edit_or_decline_opens_settings_and_rejects_optional_cookies(self):
        engine, _db = _load_engine()

        class Locator:
            def __init__(self, page, role, name):
                self.page, self.role, self.name, self.match = page, role, name, ""
            @property
            def first(self): return self
            def or_(self, other): return self if self.count() else other
            def count(self):
                if self.role != "button": return 0
                if not self.page.settings_open and self.name.search("edit or decline"):
                    self.match = "Edit or decline"
                elif self.page.settings_open and self.name.search("reject all"):
                    self.match = "Reject all"
                else:
                    self.match = ""
                return int(bool(self.match))
            def is_visible(self, timeout=None): return bool(self.count())
            def click(self, timeout=None):
                self.page.clicked.append(self.match)
                if self.match == "Edit or decline": self.page.settings_open = True

        class Page:
            def __init__(self):
                self.main_frame = self
                self.frames = []
                self.clicked = []
                self.settings_open = False
            def get_by_role(self, role, name): return Locator(self, role, name)
            def wait_for_timeout(self, _milliseconds): pass
            def evaluate(self, _script): pass

        page = Page()
        self.assertTrue(engine.dismiss_cookies(page))
        self.assertEqual(page.clicked, ["Edit or decline", "Reject all"])

    def test_cookie_preferences_save_only_when_optional_toggles_are_off(self):
        engine, _db = _load_engine()

        class Toggle:
            def is_checked(self): return False
            def get_attribute(self, _name): return None

        class Locator:
            def __init__(self, page, selector="", role="", name=None):
                self.page, self.selector, self.role, self.name = page, selector, role, name
            @property
            def first(self): return self
            def or_(self, other): return self if self.count() else other
            def count(self):
                if self.selector.startswith('input[type="checkbox"]'):
                    return 4
                if self.role == "button" and self.name.search("Speichern und Beenden"):
                    return 1
                return 0
            def nth(self, _index): return Toggle()
            def inner_text(self, timeout=None): return "Wir verwenden Cookies"
            def is_visible(self, timeout=None): return bool(self.count())
            def click(self, timeout=None): self.page.clicked.append("Speichern und Beenden")

        class Page:
            def __init__(self):
                self.main_frame = self
                self.frames = []
                self.clicked = []
            def locator(self, selector):
                return Locator(self, selector=selector)
            def get_by_role(self, role, name):
                return Locator(self, role=role, name=name)
            def wait_for_timeout(self, _milliseconds): pass

        page = Page()
        self.assertTrue(engine.dismiss_cookies(page))
        self.assertEqual(page.clicked, ["Speichern und Beenden"])

    def test_cookie_preferences_accept_zero_count_summary_when_toggles_are_hidden(self):
        engine, _db = _load_engine()

        class Locator:
            def __init__(self, page, selector="", role="", name=None):
                self.page, self.selector, self.role, self.name = page, selector, role, name
            @property
            def first(self): return self
            def or_(self, other): return self if self.count() else other
            def count(self):
                if self.role == "button" and self.name.search("Speichern und Beenden"):
                    return 1
                return 0
            def inner_text(self, timeout=None): return self.page.body
            def is_visible(self, timeout=None): return bool(self.count())
            def click(self, timeout=None): self.page.clicked.append("save")

        class Page:
            def __init__(self):
                self.main_frame = self
                self.frames = []
                self.clicked = []
                self.body = (
                    "Wir verwenden Cookies. 0/1 akzeptiert. 0/9 akzeptiert. "
                    "0/1 akzeptiert. 0/1 akzeptiert."
                )
            def locator(self, selector): return Locator(self, selector=selector)
            def get_by_role(self, role, name): return Locator(self, role=role, name=name)
            def wait_for_timeout(self, _milliseconds): pass

        page = Page()
        self.assertTrue(engine.dismiss_cookies(page))
        self.assertEqual(page.clicked, ["save"])

    def test_application_form_detection_ignores_cookie_consent_controls(self):
        engine, _db = _load_engine()

        class Scope:
            def __init__(self, application_fields):
                self.application_fields = application_fields
            def locator(self, selector):
                class Locator:
                    def __init__(self, count): self._count = count
                    def count(self): return self._count
                return Locator(self.application_fields if selector == engine._APPLICATION_CONTROL_SELECTOR else 4)

        self.assertEqual(engine._application_control_count(Scope(False)), 0)
        self.assertEqual(engine._application_control_count(Scope(True)), 1)

    def test_applypilot_prioritizes_german_apply_button(self):
        engine, _db = _load_engine()

        class Locator:
            def __init__(self, page, role, name):
                self.page, self.role, self.name = page, role, name
            @property
            def first(self): return self
            def or_(self, other): return self if self.count() else other
            def count(self):
                return int(
                    self.role == "button"
                    and self.name.search("Jetzt bewerben") is not None
                )
            def nth(self, _index): return self
            def evaluate(self, _script): return False
            def click(self, **_kwargs): self.page.clicked.append(self.name.pattern)

        class Page:
            def __init__(self):
                self.url = "https://careers.example.de/job/123"
                self.main_frame = self
                self.frames = []
                self.clicked = []
            def get_by_role(self, role, name): return Locator(self, role, name)
            def wait_for_timeout(self, _milliseconds): pass
            def wait_for_load_state(self, *_args, **_kwargs): pass

        page = Page()
        self.assertTrue(engine.click_apply(page, cfg=None))
        self.assertEqual(len(page.clicked), 1)
        self.assertEqual(page.clicked[0], "jetzt bewerben")

    def test_applypilot_uses_exact_german_text_cta_without_button_role(self):
        engine, _db = _load_engine()

        class Locator:
            def __init__(self, page, count=0):
                self.page, self._count, self.first = page, count, self
            def count(self): return self._count
            def nth(self, _index): return self
            def is_visible(self, timeout=None): return self._count > 0
            def click(self, **_kwargs): self.page.clicked = True

        class Page:
            def __init__(self):
                self.url = "https://careers.example.de/job/trainee-robotics"
                self.main_frame = self
                self.frames = []
                self.clicked = False
            def get_by_role(self, _role, name=None, **_kwargs): return Locator(self)
            def get_by_text(self, _name, **_kwargs): return Locator(self, count=1)
            def wait_for_timeout(self, _milliseconds): pass
            def wait_for_load_state(self, *_args, **_kwargs): pass

        page = Page()
        with patch.object(engine, "dismiss_cookies", return_value=False):
            self.assertTrue(engine.click_apply(page, cfg=None))
        self.assertTrue(page.clicked)

    def test_applypilot_adopts_employer_tab_opened_by_generic_apply_cta(self):
        engine, _db = _load_engine()

        class Popup:
            url = "https://careers.example.de/application/123"
            def is_closed(self): return False
            def wait_for_load_state(self, *_args, **_kwargs): pass
            def close(self): self.was_closed = True

        class PopupWait:
            def __init__(self, page): self.page, self.value = page, None
            def __enter__(self): return self
            def __exit__(self, *_args):
                self.value = self.page.popup
                return False

        class Locator:
            def __init__(self, page, role, name): self.page, self.role, self.name = page, role, name
            @property
            def first(self): return self
            def count(self):
                return int(self.role == "button" and self.name.search("Jetzt bewerben") is not None)
            def nth(self, _index): return self
            def evaluate(self, _script): return False
            def click(self, **_kwargs):
                self.page.clicked += 1
                self.page.popup = Popup()
                self.page.context.pages.append(self.page.popup)

        class Page:
            def __init__(self):
                self.url = "https://careers.example.de/job/123"
                self.main_frame = self
                self.frames = []
                self.clicked = 0
                self.popup = None
                self.context = SimpleNamespace(pages=[self])
            def get_by_role(self, role, name): return Locator(self, role, name)
            def get_by_text(self, _name, **_kwargs): return Locator(self, "text", re.compile(""))
            def expect_popup(self, **_kwargs): return PopupWait(self)
            def goto(self, url, **_kwargs):
                self.url = url
                return SimpleNamespace(status=200)
            def wait_for_timeout(self, _milliseconds): pass
            def wait_for_load_state(self, *_args, **_kwargs): pass

        page = Page()
        with patch.object(engine, "dismiss_cookies", return_value=False):
            self.assertTrue(engine.click_apply(page, cfg=None))
        self.assertEqual(page.clicked, 1)
        self.assertEqual(page.url, "https://careers.example.de/application/123")
        self.assertTrue(page.popup.was_closed)

    def test_applypilot_recognizes_stepstone_german_interest_action(self):
        engine, _db = _load_engine()

        class Locator:
            def __init__(self, page, role, name): self.page, self.role, self.name = page, role, name
            @property
            def first(self): return self
            def or_(self, other): return self if self.count() else other
            def count(self):
                return int(self.role == "button" and self.name.search("Ich bin interessiert") is not None)
            def nth(self, _index): return self
            def evaluate(self, _script): return False
            def click(self, **_kwargs): self.page.clicked.append(self.name.pattern)

        class Page:
            def __init__(self):
                self.url = "https://www.stepstone.de/stellenangebote--job/123"
                self.main_frame = self
                self.frames = []
                self.clicked = []
            def get_by_role(self, role, name): return Locator(self, role, name)
            def wait_for_timeout(self, _milliseconds): pass
            def wait_for_load_state(self, *_args, **_kwargs): pass

        page = Page()
        self.assertTrue(engine.click_apply(page, cfg=None))
        self.assertEqual(len(page.clicked), 1)
        self.assertEqual(page.clicked[0], "ich bin interessiert")

    def test_hoerbiger_handoff_follows_observed_successfactors_link(self):
        engine, _db = _load_engine()

        class CTA:
            first = None
            def __init__(self, page):
                self.page = page
                self.first = self
            def count(self): return 1
            def is_visible(self, timeout=None): return True
            def click(self, timeout=None):
                self.page.url = "https://career5.successfactors.eu/careers?company=HOEProd"

        class Page:
            def __init__(self):
                self.url = "https://careers.hoerbiger.com/job/example/1584-de_DE/"
                self.selectors = []
                self.cta = CTA(self)
                self.main_frame = self
                self.frames = []
                self.context = SimpleNamespace(pages=[self])
            def locator(self, selector):
                self.selectors.append(selector)
                return self.cta
            def wait_for_timeout(self, _milliseconds): pass
            def wait_for_load_state(self, *_args, **_kwargs): pass
            def is_closed(self): return False

        page = Page()
        with patch.object(engine, "dismiss_cookies", return_value=True):
            self.assertTrue(engine.click_apply(page, cfg=None))
        self.assertEqual(page.url, "https://career5.successfactors.eu/careers?company=HOEProd")
        self.assertEqual(page.selectors, ['a[href*="/talentcommunity/apply/"]'])

    def test_xing_handoff_follows_hoerbiger_successfactors_cta(self):
        destination = "https://career5.successfactors.eu/careers?company=HOEProd"

        class CTA:
            def __init__(self, page): self.page = page
            @property
            def first(self): return self
            async def count(self): return 1
            async def is_visible(self, timeout=None): return True
            async def click(self, timeout=None): self.page.url = destination

        class Page:
            def __init__(self):
                self.url = "https://careers.hoerbiger.com/job/example/1584-de_DE/"
                self.context = SimpleNamespace(pages=[self])
                self.cta = CTA(self)
            def locator(self, _selector): return self.cta
            async def wait_for_timeout(self, _milliseconds): pass

        page = Page()
        resolved = asyncio.run(_hoerbiger_application_url(page, page.url))
        self.assertEqual(resolved, destination)
        self.assertEqual(page.url, destination)

    def test_linkedin_source_keeps_external_forms_on_confirmed_application_email(self):
        cfg = _candidate_cfg(
            {"name": "Test Candidate", "email": "cv@example.com", "education": [], "skills": {}},
            self.config,
            self.config.DOCUMENTS_DIR / "CV.pdf",
            source="LinkedIn",
        )
        self.assertEqual(cfg["profile"]["email"], "candidate+jobs@example.com")
        self.assertEqual(cfg["profile"]["linkedin_application_email"], "candidate-linkedin@example.com")

    def test_cfg_does_not_give_form_engine_mailbox_access(self):
        cfg = _candidate_cfg(
            {"name": "Test Candidate", "email": "cv@example.com", "education": [], "skills": {}},
            self.config,
            self.config.DOCUMENTS_DIR / "CV.pdf",
        )
        self.assertEqual([p["name"] for p in cfg["llm"]["providers"]], ["deepseek-application-forms"])
        self.assertEqual(cfg["profile"]["email"], "candidate+jobs@example.com")
        self.assertNotIn("mail-secret", json.dumps(cfg["llm"]))
        self.assertNotIn("mail-secret", json.dumps(cfg["profile"]))
        self.assertEqual(cfg["email"]["address"], "candidate+jobs@example.com")
        self.assertEqual(cfg["email"]["registration_email"], "candidate@example.com")
        self.assertEqual(cfg["email"]["app_password"], "")

    def test_explicit_document_map_only_contains_project_documents(self):
        isolated_config = SimpleNamespace(**vars(self.config))
        isolated_config.DOCUMENTS_DIR = Path(self.profile_temp.name) / "application_documents"
        cfg = _candidate_cfg(
            {"name": "Test Candidate", "education": [], "skills": {}},
            isolated_config,
            self.config.DOCUMENTS_DIR / "CV.pdf",
        )
        self.assertTrue(Path(cfg["documents"]["transcript"]).is_file())
        self.assertTrue(Path(cfg["documents"]["certificate"]).is_file())
        self.assertTrue(Path(cfg["documents"]["residence_permit"]).is_file())

    def test_application_form_deadline_defaults_to_thirty_minutes(self):
        cfg = _candidate_cfg(
            {"name": "Test Candidate", "education": [], "skills": {}},
            self.config,
            self.config.DOCUMENTS_DIR / "CV.pdf",
        )
        self.assertEqual(cfg["apply"]["fill_timeout_seconds"], 1800)
        self.assertEqual(cfg["apply"]["vacancy_timeout_seconds"], 1800)
        self.config.APPLICATION_FORM_TIMEOUT_SECONDS = 600
        shorter = _candidate_cfg(
            {"name": "Test Candidate", "education": [], "skills": {}},
            self.config,
            self.config.DOCUMENTS_DIR / "CV.pdf",
        )
        self.assertEqual(shorter["apply"]["fill_timeout_seconds"], 600)
        self.assertEqual(shorter["apply"]["vacancy_timeout_seconds"], 600)

    def test_applypilot_form_engine_has_logger_for_resume_upload_branch(self):
        import logging

        engine, _db = _load_engine()
        self.assertIsInstance(engine.logger, logging.Logger)

    def test_form_fill_retries_share_one_deadline_instead_of_resetting_it(self):
        engine, _db = _load_engine()
        engine._FILL_DEADLINE = 0
        engine._TL.fill_deadline = 0
        cfg = {"apply": {"fill_timeout_seconds": 1200}}
        self.assertTrue(engine._extend_fill_budget(cfg))
        deadline = engine._TL.fill_deadline
        self.assertTrue(engine._extend_fill_budget(cfg))
        self.assertEqual(engine._TL.fill_deadline, deadline)

    def test_form_fill_fallback_deadline_is_thirty_minutes(self):
        engine, _db = _load_engine()
        engine._FILL_DEADLINE = 0
        engine._TL.fill_deadline = 0
        with patch.object(engine, "_quit_requested", return_value=False), patch.object(
            engine.time, "monotonic", return_value=100.0,
        ):
            self.assertTrue(engine._extend_fill_budget({"apply": {}}))
        self.assertEqual(engine._TL.fill_deadline, 1900.0)

    def test_required_field_fallback_retries_and_reaudits_starred_fields(self):
        engine, _db = _load_engine()
        cfg = {"apply": {"fill_timeout_seconds": 1200}}
        with (
            patch.object(engine, "required_field_issues", side_effect=[["Email *"], []]),
            patch.object(engine, "_extend_fill_budget", side_effect=[True, True, True, True, True, False]),
            patch.object(engine, "_mark_step"),
            patch.object(engine, "fill_location", return_value=0),
            patch.object(engine, "fill_institution", return_value=0),
            patch.object(engine, "fill_all_react_selects", return_value=0),
            patch.object(engine, "fill_form", return_value=1),
            patch.object(engine, "_fill_identity", return_value=0),
            patch.object(engine, "llm_fill", return_value=0),
        ):
            filled, issues = engine._retry_required_fields_until_ready(
                object(), cfg, {}, "cv.pdf", "cover.pdf", 3,
            )

        self.assertEqual(filled, 4)
        self.assertEqual(issues, [])

    def test_required_field_fallback_stops_after_repeated_no_progress(self):
        engine, _db = _load_engine()
        cfg = {"apply": {"fill_timeout_seconds": 1200}}
        page = SimpleNamespace(wait_for_timeout=lambda _ms: None)
        with (
            patch.object(engine, "required_field_issues", return_value=["E-Mail-Adresse *"]),
            patch.object(engine, "_extend_fill_budget", return_value=True),
            patch.object(engine, "_mark_step"),
            patch.object(engine, "fill_location", return_value=0),
            patch.object(engine, "fill_institution", return_value=0),
            patch.object(engine, "fill_all_react_selects", return_value=0),
            patch.object(engine, "fill_form", return_value=0),
            patch.object(engine, "_fill_identity", return_value=0),
            patch.object(engine, "llm_fill", return_value=0),
        ):
            filled, issues = engine._retry_required_fields_until_ready(
                page, cfg, {}, "cv.pdf", "cover.pdf", 3,
            )

        self.assertEqual(filled, 3)
        self.assertEqual(issues, ["E-Mail-Adresse *"])

    def test_external_apply_popup_becomes_the_active_form_page(self):
        engine, _db = _load_engine()

        class Page:
            def __init__(self):
                self.closed = False
                self.front = False
                self.loaded = False

            def is_closed(self):
                return self.closed

            def bring_to_front(self):
                self.front = True

            def wait_for_load_state(self, state, timeout):
                self.loaded = state == "domcontentloaded" and timeout == 12000

        listing, application = Page(), Page()
        context = SimpleNamespace(pages=[listing, application])
        listing.context = application.context = context

        self.assertIs(engine._activate_new_application_page(listing), application)
        self.assertTrue(application.front)
        self.assertTrue(application.loaded)

    def test_human_verification_detector_scans_challenge_text_in_frames(self):
        from job_applier.applypilot_adapter import _human_verification_required

        class Body:
            def __init__(self, text): self.text = text
            def inner_text(self, timeout=None): return self.text

        class Scope:
            def __init__(self, text): self.text = text
            def locator(self, _selector): return Body(self.text)

        page = Scope("")
        page.frames = [Scope("Please verify that you are human to continue")]
        self.assertTrue(_human_verification_required(page))

    def test_human_verification_detector_recognizes_visible_captcha_widget(self):
        from job_applier.applypilot_adapter import _human_verification_required

        class Widget:
            def count(self): return 1
            def nth(self, _index): return self
            def is_visible(self, timeout=None): return True

        class Scope:
            frames = []
            def locator(self, selector):
                if selector == "body":
                    return SimpleNamespace(inner_text=lambda timeout=None: "")
                return Widget()

        self.assertTrue(_human_verification_required(Scope()))

    def test_linkedin_external_apply_link_is_selected_only_from_visible_application_anchors(self):
        engine, _db = _load_engine()

        class Locator:
            def evaluate_all(self, _script):
                return [
                    {"href": "https://www.linkedin.com/jobs/view/123/", "label": "Apply"},
                    {"href": "https://employer.example/jobs/123/apply", "label": "Apply on company website"},
                    {"href": "https://employer.example/jobs", "label": "Company jobs"},
                ]

        class Page:
            def locator(self, selector):
                assert selector == "a[href]"
                return Locator()

        self.assertEqual(
            engine._linkedin_external_apply_target(Page()),
            "https://employer.example/jobs/123/apply",
        )

    def test_linkedin_profile_share_label_state_is_unambiguous(self):
        engine, _db = _load_engine()
        self.assertEqual(engine._linkedin_profile_share_label_state(True, False), "on")
        self.assertEqual(engine._linkedin_profile_share_label_state(False, True), "off")
        self.assertIsNone(engine._linkedin_profile_share_label_state(False, False))
        self.assertIsNone(engine._linkedin_profile_share_label_state(True, True))

    def test_linkedin_profile_share_prompt_turns_off_unlabeled_switch_before_handoff(self):
        engine, _db = _load_engine()

        class Empty:
            @property
            def first(self): return self
            def count(self): return 0

        class ContinueButton:
            def __init__(self, page): self.page = page
            @property
            def first(self): return self
            def count(self): return 1
            def is_visible(self, timeout=None): return True
            def click(self, timeout=None): self.page.continue_clicked = True

        class Dialog:
            def __init__(self, page): self.page = page
            def is_visible(self, timeout=None): return True
            def inner_text(self, timeout=None): return "Share your profile?"
            def get_by_role(self, role, name=None):
                if role == "switch": return Empty()
                if role == "button" and name and name.fullmatch("Continue"):
                    return ContinueButton(self.page)
                return Empty()
            def locator(self, _selector): return Empty()
            def get_by_text(self, pattern):
                return ShareStateLabel(self.page, pattern)

        class ShareStateLabel:
            def __init__(self, page, pattern): self.page, self.pattern = page, pattern
            @property
            def first(self): return self
            def count(self): return int(self.is_visible())
            def is_visible(self, timeout=None):
                value = "On" if self.pattern.fullmatch("On") else "Off"
                return self.page.share_state == value
            def bounding_box(self): return {"x": 100, "y": 100, "width": 16, "height": 16}

        class Dialogs:
            def __init__(self, page): self.page = page
            def count(self): return 1
            def nth(self, _index): return Dialog(self.page)

        class PopupWait:
            value = None
            def __enter__(self): return self
            def __exit__(self, *_args): return False

        class Page:
            url = "https://www.linkedin.com/jobs/view/123/"
            def __init__(self):
                self.share_state = "On"
                self.continue_clicked = False
                self.waits_after_continue = 0
                self.context = SimpleNamespace(pages=[self])
                self.mouse = SimpleNamespace(click=self.toggle_share)
            def get_by_role(self, role):
                return Dialogs(self) if role == "dialog" else Empty()
            def screenshot(self, **_kwargs): raise RuntimeError("screenshot is not needed in this test")
            def wait_for_timeout(self, _ms):
                if self.continue_clicked:
                    self.waits_after_continue += 1
                    if self.waits_after_continue >= 3:
                        self.url = "https://jobs.example/apply"
            def expect_popup(self, **_kwargs): return PopupWait()
            def is_closed(self): return False
            def toggle_share(self, *_coords): self.share_state = "Off"

        page = Page()
        ticks = iter(range(1000))
        fake_time = SimpleNamespace(monotonic=lambda: next(ticks) / 10, time=lambda: 0)
        with patch.object(engine, "time", fake_time):
            self.assertTrue(engine._linkedin_profile_share_handoff(page))
        self.assertEqual(page.share_state, "Off")
        self.assertEqual(page.url, "https://jobs.example/apply")

    def test_linkedin_apply_cta_handler_follows_visible_external_apply_link(self):
        engine, _db = _load_engine()

        class Action:
            def is_visible(self, timeout=None): return True
            def evaluate(self, _script):
                return {
                    "tag": "A", "role": "", "text": "Apply", "aria": "",
                    "type": "", "target": "_blank",
                    "href": "https://jobs.company.example/application/123",
                }

        class Actions:
            def count(self): return 1
            def nth(self, _index): return Action()

        class Page:
            url = "https://www.linkedin.com/jobs/view/123/"
            def __init__(self):
                self.context = SimpleNamespace(pages=[self])
                self.visited = []
            def locator(self, selector):
                if selector == "body":
                    return SimpleNamespace(inner_text=lambda **_kwargs: "")
                return Actions()
            def screenshot(self, **_kwargs): raise RuntimeError("screenshots disabled in test")
            def goto(self, url, **_kwargs):
                self.visited.append(url)
                self.url = url
                return SimpleNamespace(status=200)

        page = Page()
        self.assertTrue(engine._linkedin_open_apply_cta(page))
        self.assertEqual(page.visited, ["https://jobs.company.example/application/123"])

    def test_linkedin_apply_cta_resumes_job_specific_saved_application(self):
        engine, _db = _load_engine()
        expected_context = {"expected_job": {
            "url": "https://www.linkedin.com/jobs/view/123456789/",
            "title": "Robotics Engineer",
            "company": "Example Company",
        }}

        class Action:
            def is_visible(self, timeout=None): return True
            def evaluate(self, _script):
                return {"tag": "BUTTON", "role": "", "text": "Continue", "aria": "",
                        "type": "", "target": "", "href": ""}
            def click(self, **_kwargs):
                page.url = "https://www.linkedin.com/jobs/view/123456789/?application=continue"

        class Actions:
            def count(self): return 1
            def nth(self, _index): return Action()

        class Empty:
            def count(self): return 0
            def all(self): return []

        class PopupWait:
            value = None
            def __enter__(self): return self
            def __exit__(self, *_args): return False

        class Page:
            url = "https://www.linkedin.com/jobs/view/123456789/"
            def __init__(self):
                self.context = SimpleNamespace(pages=[self])
                self.frames = []
            def locator(self, selector):
                if selector == "body":
                    return SimpleNamespace(inner_text=lambda **_kwargs: (
                        "Robotics Engineer Example Company "
                        "You last modified this application 6 hours ago"
                    ))
                return Actions()
            def get_by_role(self, *_args, **_kwargs): return Empty()
            def screenshot(self, **_kwargs): raise RuntimeError("screenshots disabled in test")
            def wait_for_timeout(self, _ms): pass
            def is_closed(self): return False
            def expect_popup(self, **_kwargs): return PopupWait()

        page = Page()
        with (
            patch.object(engine, "_linkedin_profile_share_handoff", lambda _page: False),
            patch.object(engine, "_linkedin_profile_share_prompt_visible", lambda _page: False),
            patch.object(engine, "_application_control_count", lambda _scope: 0),
            patch.object(engine, "_job_agent_context", expected_context, create=True),
        ):
            self.assertTrue(engine._linkedin_open_apply_cta(page))
        self.assertIn("application=continue", page.url)

    def test_visible_dialog_detection_uses_accessible_role(self):
        engine, _db = _load_engine()

        class Dialog:
            def count(self): return 1
            def nth(self, _index): return self
            def is_visible(self, timeout=None): return True

        class Page:
            def get_by_role(self, role):
                return Dialog() if role == "dialog" else DialogEmpty()
            def locator(self, _selector): raise RuntimeError("shadow-root selector is unavailable")

        class DialogEmpty:
            def count(self): return 0

        self.assertTrue(engine._has_visible_dialog(Page()))

    def test_linkedin_form_escape_does_not_dismiss_visible_easy_apply_dialog(self):
        engine, _db = _load_engine()

        class Dialog:
            def count(self): return 1
            def nth(self, _index): return self
            def is_visible(self, timeout=None): return True

        class Page:
            url = "https://www.linkedin.com/jobs/view/123456789/"
            def __init__(self):
                self.escapes = []
                self.keyboard = SimpleNamespace(press=self.escapes.append)
            def get_by_role(self, role): return Dialog() if role == "dialog" else Empty()
            def locator(self, _selector): raise RuntimeError("dialog lives in shadow DOM")

        class Empty:
            def count(self): return 0

        page = Page()
        self.assertFalse(engine._safe_form_escape(page))
        self.assertEqual(page.escapes, [])

    def test_wizard_step_advancer_skips_hidden_duplicate_and_uses_dialog_button(self):
        engine, _db = _load_engine()

        class Button:
            def __init__(self, visible): self.visible, self.clicked = visible, False
            def is_visible(self, timeout=None): return self.visible
            def is_enabled(self, timeout=None): return True
            def click(self, timeout=None): self.clicked = True

        class Buttons:
            def __init__(self, items): self.items = items
            def count(self): return len(self.items)
            def nth(self, index): return self.items[index]

        hidden, visible = Button(False), Button(True)

        class Dialog:
            def is_visible(self, timeout=None): return True
            def inner_text(self, timeout=None): return "Apply to Example, Contact info"
            def get_by_role(self, role, name=None): return Buttons([hidden, visible])

        class Page:
            def get_by_role(self, role, name=None):
                return Buttons([Dialog()]) if role == "dialog" else Buttons([])

        self.assertTrue(engine._click_application_step_control(Page()))
        self.assertFalse(hidden.clicked)
        self.assertTrue(visible.clicked)

    def test_linkedin_form_filling_stays_inside_easy_apply_dialog(self):
        engine, _db = _load_engine()
        page = SimpleNamespace(url="https://www.linkedin.com/jobs/view/123456789/")
        with patch.object(engine, "_fill_linkedin_application_dialog", return_value=3) as dialog_fill, \
             patch.object(engine, "fill_scope", side_effect=AssertionError("page-level fill is unsafe")):
            self.assertEqual(engine.fill_form(page, {}, "cv.pdf", None, job={"company": "Example"}), 3)
        dialog_fill.assert_called_once_with(page, {}, {"company": "Example"}, "cv.pdf", None)

    def test_linkedin_save_prompt_close_preserves_application_without_saving_or_discarding(self):
        engine, _db = _load_engine()

        class Control:
            def __init__(self): self.clicked = False
            def is_visible(self, timeout=None): return True
            def is_enabled(self, timeout=None): return True
            def click(self, timeout=None): self.clicked = True

        close = Control()

        class Controls:
            def count(self): return 1
            def nth(self, _index): return close

        class Dialog:
            def locator(self, _selector): return Controls()

        self.assertTrue(engine._close_linkedin_save_prompt(Dialog()))
        self.assertTrue(close.clicked)

    def test_residence_permit_is_selected_only_for_explicit_id_or_permit_requests(self):
        engine, _db = _load_engine()
        docs = {
            "residence_permit": "permit.pdf",
            "transcript": "transcript.pdf",
            "certificate": "certificate.pdf",
        }
        self.assertEqual(engine._requested_supporting_document("Upload proof of identity", docs), "permit.pdf")
        self.assertEqual(engine._requested_supporting_document("Residence permit proof", docs), "permit.pdf")
        self.assertIsNone(engine._requested_supporting_document("Arbeitszeugnis (optional)", docs))
        self.assertIsNone(engine._requested_supporting_document("Employment certificate", docs))
        self.assertIsNone(engine._requested_supporting_document("Work permit status", docs))
        self.assertIsNone(engine._requested_supporting_document("Supporting documents", docs))

    def test_linkedin_sourced_jobs_are_attempted(self):
        row = {
            "URL": "https://www.linkedin.com/jobs/view/123456/",
            "Platform": "LinkedIn",
            "Date Saved": (datetime.now().astimezone() - timedelta(hours=36)).isoformat(),
            "Title": "Robotics Engineer",
            "Score": "90%",
        }
        config = SimpleNamespace(MIN_MATCH_SCORE=0.65, APPLY_DELAY_HOURS=24)
        self.assertTrue(_applicable_row(row, config))

    def test_live_job_page_detects_old_relative_and_calendar_dates(self):
        class BodyLocator:
            def __init__(self, body):
                self.body = body

            def inner_text(self, timeout=None):
                return self.body

        class Page:
            def __init__(self, body):
                self.body = body

            def locator(self, selector):
                return BodyLocator(self.body)

        expected = {
            "title": "Robotics Project Engineer / Automation Project Manager (w/m/d)",
            "company": "Brunel GmbH NL Mannheim",
        }
        old_relative = Page(
            "Robotics Project Engineer / Automation Project Manager (w/m/d) "
            "Brunel GmbH NL Mannheim Vollzeit Vor 4 Tagen veröffentlicht Jetzt bewerben"
        )
        fresh_relative = Page(
            "Robotics Project Engineer / Automation Project Manager (w/m/d) "
            "Brunel GmbH NL Mannheim Vollzeit Vor 2 Tagen veröffentlicht Jetzt bewerben"
        )
        old_month_relative = Page(
            "Robotics Project Engineer / Automation Project Manager (w/m/d) "
            "Brunel GmbH NL Mannheim posted 6 months ago Jetzt bewerben"
        )
        old_german_month_relative = Page(
            "Robotics Project Engineer / Automation Project Manager (w/m/d) "
            "Brunel GmbH NL Mannheim Vor 6 Monaten veröffentlicht Jetzt bewerben"
        )
        old_calendar = Page(
            "Robotics Project Engineer / Automation Project Manager (w/m/d) "
            "Brunel GmbH NL Mannheim Vollzeit 19.10.2026 Jetzt bewerben"
        )
        self.assertIn("stale", _page_stale_listing_reason(old_relative, expected, 72).casefold())
        self.assertIsNone(_page_stale_listing_reason(fresh_relative, expected, 72))
        self.assertIn("stale", _page_stale_listing_reason(old_month_relative, expected, 72).casefold())
        self.assertIn("stale", _page_stale_listing_reason(old_german_month_relative, expected, 72).casefold())
        self.assertIn("stale", _page_stale_listing_reason(old_calendar, expected, 72).casefold())

    def test_stale_employer_handoff_matches_specific_heading_and_blocks_filling(self):
        from unittest.mock import Mock
        heading = "Wissenschaftliche*r Mitarbeiter*in - Softwaresicherheit & Programmanalyse (deutschlandweit)"
        expected = {"title": "Wissenschaftliche*r Mitarbeiter*in – Softwaresicherheit und Programmanalyse (deutschlandweit)", "company": ""}
        old_date = (datetime.now() - timedelta(days=8)).strftime('%d.%m.%Y')
        class Page:
            url = "https://jobs.fraunhofer.de/job/765355701/"
            def locator(self, selector):
                if selector == 'body':
                    return SimpleNamespace(inner_text=lambda timeout=None: f"Datum: {old_date} {heading} Jetzt bewerben")
                return SimpleNamespace(all_inner_texts=lambda: [heading])
        page = Page()
        self.assertIn('stale', _page_stale_listing_reason(page, expected, 144).lower())
        original = Mock(return_value=3)
        engine = SimpleNamespace(_job_agent_context=None, fill_scope=original, ask_llm_answers=lambda *a, **kw: {})
        state = {}
        _patch_engine(engine, None, None, '', state)
        engine._job_agent_context['expected_job'] = expected
        with patch('job_applier.applypilot_adapter._save_application_checkpoint'):
            self.assertEqual(engine.fill_scope(page, {}, None, None, page=page, job=expected), 0)
        original.assert_not_called()
        self.assertIn('stale_listing', state)

    def test_privacy_policy_revision_date_does_not_make_a_job_stale(self):
        class Page:
            def locator(self, selector):
                if selector == 'body':
                    return SimpleNamespace(inner_text=lambda timeout=None: 'FERCHAU Stand der Datenschutzerklärung: 21.08.2026 Datenschutzhinweise der FERCHAU GmbH für Bewerber')
                return SimpleNamespace(all_inner_texts=lambda: ['Datenschutzhinweise der FERCHAU GmbH für Bewerber'])
        self.assertIsNone(_page_stale_listing_reason(Page(), {'company': 'FERCHAU', 'title': 'Entwicklungsingenieur Mechatronik (m/w/d)'}, 144))

    def test_applypilot_detects_xing_unavailable_job_ad_as_closed(self):
        engine, _db = _load_engine()

        class Body:
            def inner_text(self, timeout=None):
                return "This job ad isn't available. Run a search to find other jobs."

        page = SimpleNamespace(
            url="https://www.xing.com/jobs/konstanz-senior-software-engineer-computer-vision-158601825",
            title=lambda: "XING",
            frames=[],
            main_frame=None,
            inner_text=lambda _selector, timeout=None: Body().inner_text(timeout),
        )
        self.assertTrue(engine.is_dead_listing(page))

    def test_applypilot_detects_jobmesh_expired_redirect_as_closed(self):
        engine, _db = _load_engine()
        page = SimpleNamespace(
            url="https://jobmesh.de/jobs?query=robotics&state=expired",
            title=lambda: "Jobs in der Nähe finden - Jobbörse JobMESH",
        )
        self.assertTrue(engine.is_dead_listing(page))

    def test_human_verification_detector_recognizes_challenge_without_guessing_fields(self):
        page = SimpleNamespace(
            locator=lambda _selector: SimpleNamespace(
                inner_text=lambda timeout=None: "Sicherheitsabfrage. Bitte geben Sie die dargestellten Zeichen ein."
            )
        )
        self.assertTrue(_human_verification_required(page))
        page.locator = lambda _selector: SimpleNamespace(
            inner_text=lambda timeout=None: "Application form. Enter your name and email."
        )
        self.assertFalse(_human_verification_required(page))

    def test_human_verification_detector_ignores_bare_captcha_mentions(self):
        page = SimpleNamespace(
            locator=lambda _selector: SimpleNamespace(
                inner_text=lambda timeout=None: "Our application process uses captcha filtering for spam prevention."
            )
        )
        self.assertFalse(_human_verification_required(page))
        page.locator = lambda _selector: SimpleNamespace(
            inner_text=lambda timeout=None: "Please complete the CAPTCHA challenge to continue."
        )
        self.assertTrue(_human_verification_required(page))

    def test_xing_employer_site_handoff_follows_only_explicit_external_cta(self):
        class Link:
            def __init__(self, href):
                self.href = href
            def get_attribute(self, name):
                return self.href if name == "href" else None

        class Links:
            def __init__(self, href):
                self.href = href
            def count(self):
                return 1
            def nth(self, index):
                return Link(self.href)

        class Page:
            url = "https://www.xing.com/jobs/example-123"
            def get_by_role(self, role, name):
                return Links("https://careers.example.org/jobs/123")

        self.assertEqual(
            _xing_employer_apply_url(Page()),
            "https://careers.example.org/jobs/123",
        )

        Page.url = "https://careers.example.org/jobs/123"
        self.assertEqual(_xing_employer_apply_url(Page()), "")

    def test_xing_employer_cta_selection_ignores_similar_job_cards(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            options = {"headless": True}
            chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
            executable = next((path for path in (chrome, edge) if path.is_file()), None)
            if executable:
                options["executable_path"] = str(executable)
            try:
                browser = playwright.chromium.launch(**options)
            except Exception as exc:
                self.skipTest(f"Playwright Chromium is not installed: {type(exc).__name__}")
            page = browser.new_page()
            html = """<!doctype html><body>
              <section class="similar-job">
                <h2>Software Engineer (w/m/d)</h2><p>HENSOLDT</p>
                <a href="https://jobs.hensoldt.net/job/123">Visit employer website</a>
              </section>
              <main class="selected-job">
                <h1>Software Engineer (m/w/d)</h1>
                <p>Akkodis Germany Tech Experts GmbH</p>
                <a href="https://careers.akkodis.com/jobs/456">Visit employer website</a>
              </main>
            </body>"""
            page.route(
                "https://www.xing.com/**",
                lambda route: route.fulfill(status=200, body=html, content_type="text/html"),
            )
            page.goto("https://www.xing.com/jobs/gilching-software-engineer-robotics-mobile-manipulation-159160293")
            target = _xing_employer_apply_url(
                page,
                "Software Engineer (m/w/d)",
                "Akkodis Germany Tech Experts GmbH",
            )
            self.assertEqual(target, "https://careers.akkodis.com/jobs/456")
            self.assertFalse(_xing_context_matches_job(
                "Softwareingenieur für Embedded Software HENSOLDT",
                "Software Engineer (m/w/d)",
                "Akkodis Germany Tech Experts GmbH",
            ))
            browser.close()

    def test_indeed_auth_wall_detection_and_empty_form_is_retryable(self):
        page = SimpleNamespace(url="https://secure.indeed.com/auth?continue=%2Fviewjob")
        self.assertTrue(_indeed_login_wall(page))
        page.url = "https://careers.example.org/apply"
        self.assertFalse(_indeed_login_wall(page))
        self.assertTrue(_retryable_empty_form("only 0 field(s) filled — form may not have loaded correctly"))
        self.assertTrue(_retryable_empty_form("only 0 fields filled — form may not have loaded correctly"))
        self.assertTrue(_retryable_empty_form("no Submit button found — form may need another look"))
        self.assertFalse(_retryable_empty_form("requires account registration"))

    def test_xing_phone_uses_local_number_when_german_dial_code_is_selected(self):
        class Body:
            def inner_text(self, timeout=None):
                return "Germany (+49) Phone number"

        cfg = {"profile": {"phone": "+49 170 12345678"}}
        for path in (
            "/jobs/apply/example",
            "/jobs/external-apply/example-159159957",
        ):
            page = SimpleNamespace(
                url=f"https://www.xing.com{path}",
                locator=lambda selector: Body(),
            )
            adapted = _xing_phone_config(page, cfg)
            self.assertEqual(adapted["profile"]["phone"], "17012345678")
            self.assertEqual(cfg["profile"]["phone"], "+49 170 12345678")

    def test_xing_residence_question_selects_confirmed_country_only(self):
        class Locator:
            def __init__(self, page, kind, matches=1):
                self.page, self.kind, self.matches = page, kind, matches
            def count(self):
                return self.matches
            def nth(self, _index):
                return self
            def is_visible(self, timeout=None):
                return self.matches > 0
            def select_option(self, label, timeout=None):
                self.page.selected = label
            def click(self, timeout=None):
                if self.kind == "placeholder":
                    self.page.open = True
                elif self.kind == "option":
                    self.page.selected = "Germany"

        class Page:
            url = "https://www.xing.com/jobs/external-apply/example-159159957"
            def __init__(self, body):
                self.body, self.selected, self.open = body, "", False
            def locator(self, selector):
                return SimpleNamespace(inner_text=lambda timeout=None: self.body)
            def get_by_label(self, _name):
                return Locator(self, "label", matches=0)
            def get_by_role(self, role, name=None):
                if role == "combobox":
                    return Locator(self, "combobox", matches=0)
                if role == "button" and str(name).startswith("re.compile('^please select"):
                    return Locator(self, "placeholder")
                if role == "option":
                    return Locator(self, "option")
                return Locator(self, role, matches=0)

        page = Page("Which country do you live in?\nPlease select")
        self.assertEqual(_fill_xing_residence_country(page, {"profile": {"country": "Germany"}}), 1)
        self.assertEqual(page.selected, "Germany")

        citizenship_page = Page("Which country are you a citizen of?\nPlease select")
        self.assertEqual(
            _fill_xing_residence_country(citizenship_page, {"profile": {"country": "Germany"}}),
            0,
        )
        self.assertFalse(citizenship_page.open)

    def test_custom_xing_application_fills_confirmed_annual_salary(self):
        class Field:
            def __init__(self):
                self.value = ""
            def is_visible(self, timeout=None):
                return True
            def is_enabled(self, timeout=None):
                return True
            def input_value(self, timeout=None):
                return self.value
            def fill(self, value, timeout=None):
                self.value = value

        field = Field()
        class Fields:
            def count(self):
                return 1
            def nth(self, index):
                return field
        class Page:
            url = "https://www.xing.com/jobs/custom-apply/example"
            def locator(self, _selector):
                return Fields()
        engine = SimpleNamespace(label_of=lambda _field: "What is your expected gross annual salary in EUR?")
        page = Page()
        self.assertEqual(_fill_xing_salary_fields(page, engine), 1)
        self.assertEqual(field.value, "42000")

    def test_salary_is_converted_from_confirmed_monthly_to_annual_gross(self):
        self.assertEqual(
            _salary_value_for_form("What is your expected gross annual salary in EUR?"),
            "42000",
        )
        self.assertEqual(_salary_value_for_form("Bruttojahresgehalt in EUR"), "42000")
        self.assertEqual(_salary_value_for_form("Gehaltsvorstellung (€/brutto/Jahr)"), "42000")
        self.assertEqual(_salary_value_for_form("Gehaltsvorstellung? Jährlich"), "42000")
        self.assertEqual(_salary_value_for_form("Expected monthly salary in EUR"), "3500")
        self.assertEqual(_salary_value_for_form("Expected annual net salary in EUR"), "")

    def test_xing_question_mapping_uses_only_confirmed_answers(self):
        profile = {
            "visa_status": "Job seeker visa, Temporary Permit Type A",
            "work_authorization": "Synthetic profile confirms full-time and part-time work authorization in the example region.",
            "earliest_start_date": "Available within 30 days",
            "robot_imitation_learning_years": 2,
        }
        self.assertEqual(
            _xing_confirmed_question_choice(
                "What is your work authorization status for Germany?",
                ["I can work here without any restrictions", "I can work here, but only for a limited time",
                 "I can work here, but only for my current employer", "I can't work here yet"], profile,
            ),
            "I can work here, but only for a limited time",
        )
        self.assertEqual(
            _xing_confirmed_question_choice(
                "When can you start?", ["Immediately", "In 1 month"], profile,
            ),
            None,
        )
        self.assertEqual(
            _xing_confirmed_question_choice(
                "How many years of professional experience in imitation learning on real robots?",
                ["No professional experience", "1 year"], profile,
            ),
            None,
        )
        self.assertIsNone(
            _xing_confirmed_question_choice("What is your date of birth?", ["01/01/2000"], profile),
        )

    def test_xing_relocation_radio_uses_confirmed_full_time_preference(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            )
            page = browser.new_page()
            page.set_content('''<form><fieldset>
              <legend>Are you willing to relocate to Munich?</legend>
              <label><input type="radio" name="relocate" value="yes">Yes</label>
              <label><input type="radio" name="relocate" value="no">No</label>
            </fieldset></form>''')
            filled = _fill_xing_confirmed_employer_questions(page, {"profile": {
                "relocation_preference": "Test profile is open to relocating for full-time work.",
                "job_employment_type": "Full-time",
            }})
            self.assertEqual(filled, 1)
            self.assertTrue(page.locator('input[name="relocate"][value="yes"]').is_checked())
            browser.close()

    def test_xing_document_slots_use_only_the_given_cv_and_cover_letter(self):
        class Chooser:
            def __init__(self):
                self.files = []
            def set_files(self, path, timeout=None):
                self.files.append(path)

        class ExpectChooser:
            def __init__(self, page):
                self.page = page
            def __enter__(self):
                return self
            @property
            def value(self):
                return self.page.last_button.chooser
            def __exit__(self, *args):
                return False

        class Button:
            def __init__(self, page):
                self.page = page
                self.chooser = Chooser()
            def count(self):
                return 1
            def is_visible(self, timeout=None):
                return True
            def click(self, timeout=None):
                self.page.last_button = self
                return None
            def expect(self, *args, **kwargs):
                return None

        class Heading:
            def __init__(self, button, present=True):
                self.button = button
                self.present = present
            @property
            def first(self):
                return self
            def count(self):
                return int(self.present)
            def locator(self, selector):
                return self.button

        class Page:
            url = "https://www.xing.com/jobs/apply/example"
            def __init__(self, cover_slot_available=True):
                self.buttons = [Button(self), Button(self)]
                self.index = 0
                self.last_button = None
                self.cover_slot_available = cover_slot_available
            def get_by_text(self, label):
                pattern = getattr(label, "pattern", str(label))
                if "cover letter" in pattern.casefold() or "anschreiben" in pattern.casefold():
                    return Heading(self.buttons[min(self.index, 1)], self.cover_slot_available)
                button = self.buttons[self.index]
                self.index += 1
                return Heading(button)
            def expect_file_chooser(self, timeout=None):
                return ExpectChooser(self)
            def wait_for_timeout(self, _milliseconds):
                return None

        cv = self.config.DOCUMENTS_DIR / "CV.pdf"
        cover = self.config.DOCUMENTS_DIR / "templates" / "cover_letter_template_revised.docx"
        page = Page(cover_slot_available=True)
        self.assertEqual(_upload_xing_application_documents(page, cv, cover), 2)
        self.assertEqual(page.buttons[0].chooser.files, [str(cv)])
        self.assertEqual(page.buttons[1].chooser.files, [str(cover)])
        Page.url = "https://www.xing.com/jobs/external-apply/example-159159957"
        page = Page(cover_slot_available=True)
        self.assertEqual(_upload_xing_application_documents(page, cv, cover), 2)
        Page.url = "https://www.xing.com/jobs/custom-apply/example"
        page = Page(cover_slot_available=True)
        self.assertEqual(_upload_xing_application_documents(page, cv, cover), 2)
        page = Page(cover_slot_available=False)
        self.assertEqual(_upload_xing_application_documents(page, cv, cover), 1)
        self.assertEqual(page.buttons[1].chooser.files, [])

    def test_xing_saved_document_picker_confirms_only_the_exact_filename(self):
        from job_applier.applypilot_adapter import _complete_xing_document_picker

        class Element:
            def __init__(self, *, visible=True, enabled=True, found=True):
                self.visible = visible
                self.enabled = enabled
                self.found = found
                self.clicks = 0
            @property
            def last(self):
                return self
            def count(self):
                return int(self.found)
            def is_visible(self, timeout=None):
                return self.visible
            def is_enabled(self):
                return self.enabled
            def click(self, timeout=None):
                self.clicks += 1

        class Dialog(Element):
            def __init__(self, filename, button):
                super().__init__()
                self.filename = filename
                self.button = button
            def get_by_text(self, name, exact=False):
                if exact:
                    found = name == self.filename
                else:
                    found = bool(name.fullmatch(self.filename)) if hasattr(name, "fullmatch") else name == self.filename
                return Element(found=found)
            def get_by_role(self, role, name=None):
                return self.button

        class Page:
            def __init__(self, filename):
                self.heading = Element()
                self.button = Element()
                self.dialog = Dialog(filename, self.button)
                self.url = "https://www.xing.com/jobs/custom-apply/example"
            def get_by_role(self, role, name=None):
                if role == "heading":
                    return self.heading
                if role == "dialog":
                    return self.dialog
                raise AssertionError(role)
            def wait_for_timeout(self, _milliseconds):
                pass

        cv = self.config.DOCUMENTS_DIR / "CV.pdf"
        correct = Page(cv.name.upper())
        self.assertTrue(_complete_xing_document_picker(correct, cv, "Your CV"))
        self.assertEqual(correct.button.clicks, 1)

        wrong = Page("A different saved CV.pdf")
        self.assertFalse(_complete_xing_document_picker(wrong, cv, "Your CV"))
        self.assertEqual(wrong.button.clicks, 0)

    def test_xing_empty_cover_letter_picker_uploads_the_supplied_file(self):
        from job_applier.applypilot_adapter import _complete_xing_document_picker

        class Element:
            def __init__(self, *, visible=True, enabled=True, found=True, on_click=None):
                self.visible = visible
                self.enabled = enabled
                self.found = found
                self.on_click = on_click
                self.clicks = 0
            @property
            def last(self):
                return self
            def count(self):
                return int(self.found)
            def is_visible(self, timeout=None):
                return self.visible
            def is_enabled(self):
                return self.enabled
            def click(self, timeout=None):
                self.clicks += 1
                if self.on_click:
                    self.on_click()

        class Chooser:
            def __init__(self, add_button):
                self.add_button = add_button
                self.files = []
            def set_files(self, path, timeout=None):
                self.files.append(path)
                self.add_button.enabled = True

        class ExpectChooser:
            def __init__(self, page):
                self.page = page
            def __enter__(self):
                return self
            @property
            def value(self):
                return self.page.chooser
            def __exit__(self, *args):
                return False

        class Dialog(Element):
            def __init__(self):
                super().__init__()
                self.add_button = Element(enabled=False)
                self.upload_button = Element()
                self.chooser = Chooser(self.add_button)
            def get_by_text(self, _name, exact=False):
                return Element(found=False)
            def get_by_role(self, role, name=None):
                if getattr(name, "pattern", "") == "^add document$":
                    return self.add_button
                return self.upload_button

        class Page:
            def __init__(self):
                self.heading = Element()
                self.dialog = Dialog()
                self.chooser = self.dialog.chooser
                self.url = "https://www.xing.com/jobs/custom-apply/example"
            def get_by_role(self, role, name=None):
                return self.heading if role == "heading" else self.dialog
            def expect_file_chooser(self, timeout=None):
                return ExpectChooser(self)
            def wait_for_timeout(self, _milliseconds):
                pass

        cover = self.config.DOCUMENTS_DIR / "tailored_cover.docx"
        page = Page()
        self.assertTrue(_complete_xing_document_picker(page, cover, "Your cover letter"))
        self.assertEqual(page.chooser.files, [str(cover)])
        self.assertEqual(page.dialog.add_button.clicks, 1)

    def test_cover_letter_question_uses_template_or_stays_blank(self):
        class Engine:
            _job_agent_context = None

            @staticmethod
            def fill_scope(*args, **kwargs):
                return 0

            @staticmethod
            def ask_llm_answers(job, questions, cfg):
                return {q["label"]: "LLM generated text" for q in questions}

        questions = [
            {"label": "Cover letter"},
            {"label": "Anschreiben"},
            {"label": "Motivationsschreiben"},
            {"label": "Why do you want this role?"},
        ]
        _patch_engine(Engine, None, None, "", {})
        self.assertNotIn("Cover letter", Engine.ask_llm_answers({}, questions, {}))
        self.assertNotIn("Anschreiben", Engine.ask_llm_answers({}, questions, {}))
        self.assertNotIn("Motivationsschreiben", Engine.ask_llm_answers({}, questions, {}))

        Engine._job_agent_context["cover_text"] = "Approved template text"
        answers = Engine.ask_llm_answers({}, questions, {})
        self.assertEqual(answers["Cover letter"], "Approved template text")
        self.assertEqual(answers["Anschreiben"], "Approved template text")
        self.assertEqual(answers["Motivationsschreiben"], "Approved template text")
        self.assertEqual(answers["Why do you want this role?"], "LLM generated text")

    def test_existing_site_cover_letter_is_replaced_by_template_or_cleared(self):
        class Engine:
            _job_agent_context = None
            fill_scope = staticmethod(lambda *args, **kwargs: 0)
            ask_llm_answers = staticmethod(lambda *args, **kwargs: {})
            fill_field = staticmethod(lambda _el, _cfg, **_kwargs: False)

            @staticmethod
            def label_of(_el):
                return "Anschreiben"

        class Field:
            def __init__(self): self.values = []
            def fill(self, value, timeout=None): self.values.append((value, timeout))

        _patch_engine(Engine, None, None, "Approved template text", {})
        field = Field()
        self.assertTrue(Engine.fill_field(field, {}))
        self.assertEqual(field.values, [("Approved template text", 1500)])

        Engine._job_agent_context["cover_text"] = ""
        field = Field()
        self.assertFalse(Engine.fill_field(field, {}))
        self.assertEqual(field.values, [("", 1500)])

    def test_restored_site_cover_letter_textarea_is_overwritten_or_cleared(self):
        class Field:
            def __init__(self, label="Anschreiben", value="old saved site letter"):
                self.label, self.value, self.fills = label, value, []
            def is_visible(self, timeout=None): return True
            def evaluate(self, _script): return self.label
            def input_value(self, timeout=None): return self.value
            def fill(self, value, timeout=None):
                self.fills.append((value, timeout))
                self.value = value

        class Locator:
            def __init__(self, fields): self.fields = fields
            def count(self): return len(self.fields)
            def nth(self, index): return self.fields[index]

        class Scope:
            def __init__(self, fields): self.fields = fields
            def locator(self, selector): return Locator(self.fields if selector == "textarea" else [])

        field = Field()
        self.assertEqual(_replace_template_cover_letter(Scope([field]), "Approved template text"), 1)
        self.assertEqual(field.value, "Approved template text")

        stale = Field(value="old saved site letter")
        self.assertEqual(_replace_template_cover_letter(Scope([stale]), ""), 1)
        self.assertEqual(stale.value, "")

    def test_visible_cursor_marker_is_installed_for_applypilot_pages(self):
        class Page:
            def __init__(self):
                self.init_script = ""
                self.evaluated_script = ""

            def add_init_script(self, script):
                self.init_script = script

            def evaluate(self, script):
                self.evaluated_script = script

        page = Page()
        _install_cursor_marker(page)
        self.assertIn("job-agent-cursor", page.init_script)
        self.assertIn("mousemove", page.evaluated_script)
        self.assertIn("focusin", page.init_script)

    def test_cursor_marker_is_registered_before_application_page_loads(self):
        class BrowserContext:
            def __init__(self):
                self.init_script = ""

            def add_init_script(self, script):
                self.init_script = script

        class Engine:
            _job_agent_context = None
            fill_scope = staticmethod(lambda *args, **kwargs: 0)
            ask_llm_answers = staticmethod(lambda *args, **kwargs: {})

            @staticmethod
            def new_browser_context(*args, **kwargs):
                return BrowserContext()

        _patch_engine(Engine, None, None, "", {})
        browser_context = Engine.new_browser_context()
        self.assertIn("job-agent-cursor", browser_context.init_script)
        self.assertIn("focusin", browser_context.init_script)

    def test_saved_credentials_do_not_fill_or_submit_registration_fields(self):
        class Locator:
            def __init__(self, count=0, text=""):
                self.items = [{} for _ in range(count)]
                self.text = text
                self.values = []
                self.first = self

            def count(self):
                return len(self.items)

            def nth(self, index):
                return self

            def is_visible(self, timeout=None):
                return True

            def fill(self, value, timeout=None):
                self.values.append(value)

            def inner_text(self, timeout=None):
                return self.text

        class Page:
            url = "https://jobs.example.com/register"

            def __init__(self):
                self.body = Locator(text="Create an account with email and password")
                self.fields = {
                    'input[type="password"]:visible': Locator(count=2),
                    'input[type="email"]:visible, input[autocomplete="username"]:visible, input[name*="email" i]:visible, input[name*="user" i]:visible, input[id*="username" i]:visible, input[name*="session_key" i]:visible': Locator(count=1),
                    'input[autocomplete="given-name"], input[name*="first" i], input[id*="first" i]': Locator(count=1),
                    'input[autocomplete="family-name"], input[name*="last" i], input[id*="last" i]': Locator(count=1),
                }

            def locator(self, selector):
                return self.body if selector == "body" else self.fields.get(selector, Locator())

        page = Page()
        state = {}
        with patch(
            "integrations.accounts_log.get_account_for_hostname",
            return_value=("saved@example.com", "LocalOnly!42"),
        ):
            _local_account_login(
                None, None,
                {"profile": {"first_name": "Test", "last_name": "Candidate"}},
                page, {}, state,
            )
        self.assertFalse(state.get("registration_credentials_filled"))
        self.assertTrue(state.get("registration_detected"))
        self.assertIn("existing-account login link is unavailable", state.get("account_required", ""))
        self.assertEqual(page.fields['input[type="email"]:visible, input[autocomplete="username"]:visible, input[name*="email" i]:visible, input[name*="user" i]:visible, input[id*="username" i]:visible, input[name*="session_key" i]:visible'].values, [])
        self.assertEqual(page.fields['input[type="password"]:visible'].values, [])

    def test_stepstone_base_email_registration_uses_continue_application_button(self):
        class Locator:
            def __init__(self, count=0, text=""):
                self._count, self.text, self.first = count, text, self
            def count(self): return self._count
            def is_visible(self, timeout=None): return self._count > 0
            def is_enabled(self, timeout=None): return self._count > 0
            def is_editable(self, timeout=None): return self._count > 0
            def input_value(self, timeout=None): return self.text
            def inner_text(self, timeout=None): return self.text
            def fill(self, *_args, **_kwargs): raise AssertionError("saved credentials must not be entered into signup")

        class Page:
            url = "https://www.stepstone.de/job/application/authentication"
            def __init__(self):
                self.body = Locator(text="Mit deiner Registrierung stimmst du unseren Nutzungsbedingungen zu")
            def locator(self, selector):
                if selector == "body": return self.body
                if selector == 'input[type="password"]:visible': return Locator(count=1)
                if selector == 'input[type="password"][autocomplete="new-password"]:visible': return Locator()
                if selector.startswith('input[type="email"]:visible'): return Locator(count=1)
                if "pwdConf" in selector or "passwordConfirm" in selector or "emailConf" in selector or "emailConfirm" in selector:
                    return Locator()
                return Locator()
            def get_by_role(self, *_args, **_kwargs): return Locator()
            def get_by_text(self, *_args, **_kwargs): return Locator()

        page = Page()
        state = {"registration_email": "candidate@example.com"}
        cfg = {"email": {"registration_email": "candidate@example.com"}, "profile": {}}
        with patch("integrations.accounts_log.get_account_for_hostname", return_value=("candidate+jobs@example.com", "old-local-password")), \
             patch("job_applier.applypilot_adapter._create_local_site_account", return_value="Email verification is required before applying.") as create:
            _local_account_login(None, None, cfg, page, {"url": page.url}, state)

        create.assert_called_once()
        self.assertEqual(create.call_args.args[:4], (None, page, cfg, {"url": page.url}))
        self.assertIs(create.call_args.args[4], state)
        self.assertEqual(create.call_args.args[5].count(), 1)
        self.assertEqual(create.call_args.kwargs, {"allow_continue_application": True})
        self.assertEqual(state["registration_email"], "candidate@example.com")
        self.assertEqual(state["account_required"], "Email verification is required before applying.")
        self.assertTrue(state["registration_detected"])

    def test_stepstone_login_disclaimer_uses_saved_credentials_and_apply_continue_button(self):
        class Locator:
            def __init__(self, count=0, text=""):
                self._count, self.text, self.first = count, text, self
                self.values = []
            def count(self): return self._count
            def is_visible(self, timeout=None): return self._count > 0
            def is_enabled(self, timeout=None): return self._count > 0
            def is_editable(self, timeout=None): return self._count > 0
            def input_value(self, timeout=None): return self.text
            def inner_text(self, timeout=None): return self.text
            def fill(self, value, timeout=None): self.values.append(value)
            def click(self, timeout=None): pass

        class Password(Locator):
            def fill(self, value, timeout=None): self.values.append(value)

        class Page:
            url = "https://www.stepstone.de/job/application/authentication"
            def __init__(self):
                self.body = Locator(
                    text="Mit deiner Registrierung stimmst du den Nutzungsbedingungen zu. Passwort vergessen?",
                )
                self.email = Locator(count=1)
                self.password = Password(count=1)
                self.submit = Locator(count=1)
                self.submit.click = self._submit
            def _submit(self, timeout=None): self.password._count = 0
            def locator(self, selector):
                if selector == "body": return self.body
                if selector == 'input[type="password"]:visible': return self.password
                if selector == 'input[type="password"][autocomplete="new-password"]:visible': return Locator()
                if selector.startswith('input[type="email"]:visible'): return self.email
                if "pwdConf" in selector or "passwordConfirm" in selector or "emailConf" in selector or "emailConfirm" in selector:
                    return Locator()
                return Locator()
            def get_by_role(self, role, name=None, **_kwargs):
                pattern = getattr(name, "pattern", "")
                if role == "button" and "bewerbung fortführen" in pattern:
                    return self.submit
                return Locator()
            def get_by_text(self, *_args, **_kwargs): return Locator()
            def wait_for_timeout(self, _ms): pass

        page, state = Page(), {}
        with patch(
            "integrations.accounts_log.get_account_for_hostname",
            return_value=("candidate@example.com", "LocalOnly-Password"),
        ):
            _local_account_login(None, None, {"profile": {}}, page, {"url": page.url}, state)

        self.assertEqual(page.email.values, ["candidate@example.com"])
        self.assertEqual(page.password.values, ["LocalOnly-Password"])
        self.assertEqual(page.password.count(), 0)
        self.assertTrue(state.get("login_attempted"))
        self.assertNotIn("account_required", state)

    def test_stepstone_custom_anmeldung_tab_uses_saved_credentials(self):
        class Locator:
            def __init__(self, count=0, text=""):
                self._count, self.text, self.first = count, text, self
                self.values = []
            def count(self): return self._count
            def is_visible(self, timeout=None): return self._count > 0
            def is_enabled(self, timeout=None): return self._count > 0
            def is_editable(self, timeout=None): return self._count > 0
            def input_value(self, timeout=None): return self.text
            def inner_text(self, timeout=None): return self.text
            def get_attribute(self, _name): return ""
            def fill(self, value, timeout=None): self.values.append(value)
            def click(self, timeout=None): pass

        class Body:
            def __init__(self, page): self.page = page
            def inner_text(self, timeout=None):
                if self.page.login_tab_clicked:
                    return "Anmeldung mit E-Mail und Passwort"
                return "Registrierung mit E-Mail. Mit deiner Registrierung stimmst du zu."

        class Page:
            def __init__(self, host):
                self.url = f"https://{host}/job/application/authentication"
                self.login_tab_clicked = False
                self.email = Locator(count=1)
                self.password = Locator(count=1)
                self.body = Body(self)
            def get_by_role(self, role, name=None, **_kwargs):
                pattern = getattr(name, "pattern", "")
                if role == "button" and "anmelden" in pattern and "bewerbung fortführen" in pattern:
                    page = self
                    class LoginButton(Locator):
                        def click(self, timeout=None): page.password._count = 0
                    return LoginButton(count=1)
                return Locator()
            def locator(self, selector):
                if selector == "body": return self.body
                if selector == 'input[type="password"]:visible': return self.password
                if selector == 'input[type="password"][autocomplete="new-password"]:visible': return Locator()
                if selector.startswith('input[type="email"]:visible'): return self.email
                return Locator()
            def get_by_text(self, *_args, **_kwargs): return Locator()
            def evaluate(self, _script):
                self.login_tab_clicked = True
                return True
            def wait_for_timeout(self, _ms): pass

        for host in ("www.stepstone.de", "www.jobware.de"):
            with self.subTest(host=host):
                page = Page(host)
                state = {}
                cfg = {"profile": {}}
                with patch(
                    "integrations.accounts_log.get_account_for_hostname",
                    return_value=("candidate@example.com", "LocalOnly-Password"),
                ):
                    _local_account_login(None, None, cfg, page, {"url": page.url}, state)

                self.assertTrue(page.login_tab_clicked)
                self.assertEqual(page.email.values, ["candidate@example.com"])
                self.assertEqual(page.password.values, ["LocalOnly-Password"])
                self.assertTrue(state.get("registration_detected"))
                self.assertNotIn("account_required", state)

    def test_new_account_password_stays_local_and_is_saved_after_verification_gate(self):
        class Field:
            def __init__(self, meta):
                self.meta, self.values, self.checked = meta, [], False
            def evaluate(self, _script): return self.meta
            def fill(self, value, timeout=None): self.values.append(value)
            def check(self, timeout=None): self.checked = True

        class LocatorList:
            def __init__(self, items): self.items = items
            def count(self): return len(self.items)
            def nth(self, index): return self.items[index]

        class Body:
            def inner_text(self, timeout=None): return "Check your inbox to verify your email"

        class RegisterButton:
            def inner_text(self): return "Bewerbung fortführen"
            def get_attribute(self, _name): return ""
            def click(self, timeout=None): return None

        email = Field({"type":"email","name":"email","required":True,"value":""})
        first = Field({"type":"text","name":"first_name","required":True,"value":""})
        last = Field({"type":"text","name":"last_name","required":True,"value":""})
        password = Field({"type":"password","name":"password","required":True,"value":""})
        confirm = Field({"type":"password","name":"password_confirmation","required":True,"value":""})
        controls = LocatorList([email, first, last, password, confirm])
        passwords = LocatorList([password, confirm])
        actions = LocatorList([RegisterButton()])

        class Page:
            url = "https://www.stepstone.de/job/application/authentication"
            def locator(self, selector):
                if selector == "body": return Body()
                if selector == 'input[type="password"]': return passwords
                if selector == 'input:visible, textarea:visible, select:visible': return controls
                if selector == 'button:visible, input[type="submit"]:visible': return actions
                raise AssertionError(selector)
            def wait_for_timeout(self, _milliseconds): return None

        state = {}
        with patch("integrations.accounts_log.log_account") as save:
            result = _create_local_site_account(
                None, Page(), {
                    "profile":{"email":"candidate+jobs@example.com","first_name":"Alex","last_name":"Example"},
                    "email":{"registration_email":"candidate@example.com"},
                },
                {"company":"Example","title":"Engineer","url":"https://www.stepstone.de/job"},
                state, passwords,
                allow_continue_application=True,
            )

        self.assertIn("Email verification is required", result)
        self.assertTrue(state["registration_detected"])
        self.assertEqual(email.values, ["candidate@example.com"])
        self.assertEqual(first.values, ["Alex"])
        self.assertEqual(last.values, ["Example"])
        self.assertEqual(password.values, confirm.values)
        self.assertTrue(8 <= len(password.values[0]) <= 128)
        save.assert_called_once()
        self.assertEqual(save.call_args.args[3], "https://www.stepstone.de/job")
        self.assertEqual(save.call_args.args[4], "candidate@example.com")
        self.assertEqual(save.call_args.args[5], password.values[0])

    def test_new_account_retries_local_mail_code_until_late_message_arrives(self):
        class Field:
            def __init__(self, meta): self.meta, self.values = meta, []
            def evaluate(self, _script): return self.meta
            def fill(self, value, timeout=None): self.values.append(value)

        class LocatorList:
            def __init__(self, items): self.items = items
            def count(self): return len(self.items)
            def nth(self, index): return self.items[index]

        class Body:
            text = "Create account"
            def inner_text(self, timeout=None): return self.text

        class RegisterButton:
            def __init__(self, page): self.page = page
            def inner_text(self): return "Create Account"
            def get_attribute(self, _name): return ""
            def click(self, timeout=None):
                self.page.code_visible = True
                self.page.body.text = "Check your inbox. Enter verification code."

        class ConfirmButton:
            def __init__(self, page): self.page = page
            def count(self): return 1
            def is_visible(self, timeout=None): return True
            def get_attribute(self, _name): return ""
            def inner_text(self, timeout=None): return "Confirm"
            def click(self, timeout=None):
                self.page.code_visible = False
                self.page.body.text = "Account verified"

        class Empty:
            @property
            def first(self): return self
            def count(self): return 0

        email = Field({"type":"email","name":"email","required":True,"value":""})
        first = Field({"type":"text","name":"first_name","required":True,"value":""})
        last = Field({"type":"text","name":"last_name","required":True,"value":""})
        password = Field({"type":"password","name":"password","required":True,"value":""})
        confirm_password = Field({"type":"password","name":"password_confirmation","required":True,"value":""})
        controls = LocatorList([email, first, last, password, confirm_password])
        passwords = LocatorList([password, confirm_password])

        class Page:
            url = "https://careers.example.org/register"
            def __init__(self):
                self.body = Body()
                self.code_visible = False
                self.register = RegisterButton(self)
                self.confirm = ConfirmButton(self)
            def locator(self, selector):
                if selector == "body": return self.body
                if selector == 'input[type="password"]': return passwords
                if selector == 'input:visible, textarea:visible, select:visible': return controls
                if selector == 'button:visible, input[type="submit"]:visible': return LocatorList([self.register])
                raise AssertionError(selector)
            def wait_for_timeout(self, _milliseconds): return None
            def get_by_role(self, role, name=None):
                if role == "button" and name and name.fullmatch("Confirm"):
                    return LocatorList([self.confirm])
                return Empty()

        class Engine:
            _CODE_PROMPT_RE = re.compile(r"verification code", re.I)
            @staticmethod
            def _has_code_input(page): return page.code_visible
            def __init__(self): self.code_checks = 0
            def try_email_code(self, page, cfg, job, since_dt=None):
                self.code_checks += 1
                return self.code_checks >= 2

        page, engine, state = Page(), Engine(), {}
        cfg = {
            "profile":{"first_name":"Alex","last_name":"Example"},
            "email":{"registration_fallback_email":"candidate@example.com","provider":"gmail_api"},
        }
        with patch("integrations.accounts_log.log_account") as save:
            result = _create_local_site_account(
                engine, page, cfg,
                {"company":"Example","title":"Engineer","url":"https://careers.example.org/job"},
                state, passwords,
            )

        self.assertEqual(result, "")
        self.assertEqual(engine.code_checks, 2)
        self.assertFalse(page.code_visible)
        self.assertEqual(page.body.text, "Account verified")
        save.assert_called_once()

    def test_new_registration_uses_base_email_without_trying_application_alias(self):
        class Field:
            def __init__(self, meta): self.meta, self.values = meta, []
            def evaluate(self, script):
                if "validity.valid" in script: return False
                return self.meta
            def fill(self, value, timeout=None): self.values.append(value)

        class LocatorList:
            def __init__(self, items): self.items = items
            def count(self): return len(self.items)
            def nth(self, index): return self.items[index]

        email = Field({"type":"email","name":"email","required":True,"value":""})
        first = Field({"type":"text","name":"first_name","required":True,"value":""})
        last = Field({"type":"text","name":"last_name","required":True,"value":""})
        password = Field({"type":"password","name":"password","required":True,"value":""})
        confirmation = Field({"type":"password","name":"password_confirmation","required":True,"value":""})
        controls = LocatorList([email, first, last, password, confirmation])
        passwords = LocatorList([password, confirmation])

        class Body:
            text = "Create account"
            def inner_text(self, timeout=None): return self.text

        body = Body()

        class RegisterButton:
            def __init__(self): self.clicks = 0
            def inner_text(self): return "Create Account"
            def get_attribute(self, _name): return ""
            def click(self, timeout=None):
                self.clicks += 1
                body.text = "Please enter a valid email address" if self.clicks == 1 else "Check your inbox to verify your email"

        button = RegisterButton()
        actions = LocatorList([button])

        class Page:
            url = "https://careers.example.org/register"
            def locator(self, selector):
                if selector == "body": return body
                if selector == 'input[type="password"]': return passwords
                if selector == 'input:visible, textarea:visible, select:visible': return controls
                if selector == 'button:visible, input[type="submit"]:visible': return actions
                raise AssertionError(selector)
            def wait_for_timeout(self, _milliseconds): return None

        state = {}
        cfg = {
            "profile":{"email":"candidate+jobs@example.com","first_name":"Alex","last_name":"Example"},
            "email":{"registration_fallback_email":"candidate@example.com"},
        }
        with patch("integrations.accounts_log.log_account") as save:
            result = _create_local_site_account(
                None, Page(), cfg, {"company":"Example","title":"Engineer","url":"https://careers.example.org/job"},
                state, passwords,
            )

        self.assertIn("did not accept the confirmed base email", result)
        self.assertEqual(button.clicks, 1)
        self.assertEqual(email.values, ["candidate@example.com"])
        save.assert_not_called()

    def test_registration_declines_required_talent_pool_choice(self):
        class Field:
            def __init__(self, meta, options=()):
                self.meta, self.options, self.values = meta, list(options), []
            def evaluate(self, script):
                if "validity.valid" in script: return False
                return self.meta
            def fill(self, value, timeout=None): self.values.append(value)
            def locator(self, selector):
                if selector == "option": return LocatorList(self.options)
                raise AssertionError(selector)
            def select_option(self, value): self.values.append(value)

        class Option:
            def __init__(self, text, value): self.text, self.value = text, value
            def inner_text(self): return self.text
            def get_attribute(self, name): return self.value if name == "value" else None

        class LocatorList:
            def __init__(self, items): self.items = items
            def count(self): return len(self.items)
            def nth(self, index): return self.items[index]

        class Body:
            text = "Create account"
            def inner_text(self, timeout=None): return self.text

        body = Body()
        email = Field({"type":"email","tag":"input","name":"email","required":True,"value":""})
        first = Field({"type":"text","tag":"input","name":"first_name","required":True,"value":""})
        last = Field({"type":"text","tag":"input","name":"last_name","required":True,"value":""})
        password = Field({"type":"password","tag":"input","name":"password","required":True,"value":""})
        pool = Field({
            "type":"select-one","tag":"select","name":"talent_pool","required":True,"value":"",
            "label":"Ich bin damit einverstanden, dass meine Daten in einem Talentpool gespeichert werden",
        }, [Option("Bitte auswählen", ""), Option("Ja, ich möchte beitreten", "yes"), Option("Nein, ich möchte nicht beitreten", "no")])
        controls = LocatorList([email, first, last, password, pool])
        passwords = LocatorList([password])

        class RegisterButton:
            def __init__(self): self.clicks = 0
            def inner_text(self): return "Create Account"
            def get_attribute(self, name): return ""
            def click(self, timeout=None):
                self.clicks += 1
                body.text = "Account created"

        button = RegisterButton()

        class Page:
            url = "https://careers.example.org/register"
            def locator(self, selector):
                if selector == "body": return body
                if selector == 'input[type="password"]': return passwords
                if selector == 'input:visible, textarea:visible, select:visible': return controls
                if selector == 'button:visible, input[type="submit"]:visible': return LocatorList([button])
                raise AssertionError(selector)
            def wait_for_timeout(self, _milliseconds): return None

        cfg = {
            "profile":{"first_name":"Alex","last_name":"Example"},
            "email":{"registration_fallback_email":"candidate@example.com"},
        }
        with patch("integrations.accounts_log.log_account") as save:
            result = _create_local_site_account(
                None, Page(), cfg, {"company":"Example","title":"Engineer","url":"https://careers.example.org/job"},
                {}, passwords,
            )

        self.assertEqual(result, "")
        self.assertEqual(pool.values, ["no"])
        self.assertEqual(button.clicks, 1)
        save.assert_called_once()

    def test_account_gate_blocks_engine_filling_and_submission(self):
        class Engine:
            _job_agent_context = None
            _quit_requested = staticmethod(lambda: False)
            fill_scope = staticmethod(lambda *args, **kwargs: 3)
            ask_llm_answers = staticmethod(lambda *args, **kwargs: {})
            llm_fill = staticmethod(lambda *args, **kwargs: 3)
            _submit_if_running = staticmethod(lambda *args, **kwargs: True)

        state = {"account_required": "This site requires account registration."}
        _patch_engine(Engine, None, None, "", state)
        self.assertEqual(Engine.fill_scope(object(), {}, None, None, page=object(), job={}), 0)
        self.assertEqual(Engine.llm_fill(object(), {}, {}), 0)
        self.assertFalse(Engine._submit_if_running(object(), object(), {}))

    def test_verified_stale_listing_blocks_linkedin_direct_actions(self):
        from unittest.mock import Mock
        actions = {name: Mock(return_value=5) for name in (
            "fill_form", "_fill_linkedin_application_dialog", "_linkedin_open_apply_cta",
        )}
        engine = SimpleNamespace(
            _job_agent_context=None,
            fill_scope=lambda *a, **kw: 3,
            ask_llm_answers=lambda *a, **kw: {},
            **actions,
        )
        state = {"stale_listing": "Posting is 168 hours old; limit 144."}
        _patch_engine(engine, None, None, "", state)
        self.assertEqual(engine.fill_form(object(), {}, None, None), 0)
        self.assertEqual(engine._fill_linkedin_application_dialog(object(), {}, {}, None, None), 0)
        self.assertFalse(engine._linkedin_open_apply_cta(object()))
        for original in actions.values():
            original.assert_not_called()
        state.clear()
        self.assertEqual(engine.fill_form(object(), {}, None, None), 5)
        actions["fill_form"].assert_called_once()

    def test_unconfirmed_clearance_question_never_reaches_api_or_cache(self):
        from unittest.mock import Mock
        ask = Mock(return_value={"Do you hold security clearance?": "No"})
        engine = SimpleNamespace(
            _job_agent_context=None, fill_scope=lambda *a, **kw: 0,
            ask_llm_answers=ask,
        )
        _patch_engine(engine, None, None, "", {})
        job = {}
        result = engine.ask_llm_answers(
            job, [{"label": "Do you hold security clearance?"}], {"apply": {"answers": {}}},
        )
        self.assertEqual(result, {})
        self.assertEqual(job, {})
        ask.assert_not_called()

    def test_human_verification_gate_blocks_llm_filling_and_submission(self):
        class Engine:
            _job_agent_context = None
            fill_scope = staticmethod(lambda *args, **kwargs: 3)
            ask_llm_answers = staticmethod(lambda *args, **kwargs: {})
            llm_fill = staticmethod(lambda *args, **kwargs: 3)
            _submit_if_running = staticmethod(lambda *args, **kwargs: True)

        state = {"human_verification_required": True}
        _patch_engine(Engine, None, None, "", state)
        self.assertEqual(Engine.llm_fill(object(), {}, {}), 0)
        self.assertFalse(Engine._submit_if_running(object(), object(), {}))

    def test_unrelated_talent_redirect_interrupts_engine_retry_loop(self):
        class Engine:
            _job_agent_context = None
            _quit_requested = staticmethod(lambda: False)
            fill_scope = staticmethod(lambda *args, **kwargs: 1)
            ask_llm_answers = staticmethod(lambda *args, **kwargs: {})
            llm_fill = staticmethod(lambda *args, **kwargs: 1)
            _submit_if_running = staticmethod(lambda *args, **kwargs: True)

        state = {}
        _patch_engine(Engine, None, None, "", state)
        self.assertFalse(Engine._quit_requested())
        state["listing_mismatch"] = "Talent.com redirected to an unrelated search."
        self.assertTrue(Engine._quit_requested())
        self.assertEqual(Engine.llm_fill(object(), {}, {}), 0)
        self.assertFalse(Engine._submit_if_running(object(), object(), {}))

    def test_unrelated_stepstone_listing_is_blocked_before_form_filling(self):
        class Locator:
            def __init__(self, text="", items=None):
                self.text, self.items = text, items or []
            def inner_text(self, timeout=None): return self.text
            def all_inner_texts(self): return self.items

        class Page:
            url = "https://www.stepstone.de/job/application/authentication"
            def locator(self, selector):
                if selector == "body":
                    return Locator(text="Du bewirbst dich auf Wissenschaftliche Mitarbeiterin oder Wissenschaftlicher Mitarbeiter Robotik Steuerungssoftware und Konstruktion")
                if selector == "h1, h2, h3":
                    return Locator(items=["Wissenschaftliche Mitarbeiterin oder Wissenschaftlicher Mitarbeiter (w/m/d) Robotik – Steuerungssoftware und Konstruktion"])
                return Locator()

        class Engine:
            _job_agent_context = None
            _quit_requested = staticmethod(lambda: False)
            fill_scope = staticmethod(lambda *args, **kwargs: 3)
            ask_llm_answers = staticmethod(lambda *args, **kwargs: 3)
            _submit_if_running = staticmethod(lambda *args, **kwargs: True)

        state = {}
        _patch_engine(Engine, None, None, "", state)
        Engine._job_agent_context["expected_job"] = {"title": "Initiativbewerbung als Robotic Enthusiast"}
        filled = Engine.fill_scope(object(), {}, None, None, page=Page(), job=Engine._job_agent_context["expected_job"])

        self.assertEqual(filled, 0)
        self.assertIn("StepStone displayed", state.get("listing_mismatch", ""))
        self.assertTrue(Engine._quit_requested())

    def test_registration_without_saved_credentials_stays_pending(self):
        class Locator:
            first = None
            def count(self): return 1
            def inner_text(self, timeout=None): return "Create an account with email and password"

        class Page:
            url = "https://jobs.example.com/register"
            def locator(self, selector): return Locator()

        state = {}
        with patch("integrations.accounts_log.get_account_for_hostname", return_value=None):
            _local_account_login(None, None, {"profile": {}}, Page(), {}, state)
        self.assertTrue(state.get("account_required"))
        self.assertTrue(state.get("registration_detected"))
        self.assertEqual(state.get("account_domain"), "jobs.example.com")

    def test_generic_registration_marketing_copy_does_not_block_job_page(self):
        class Locator:
            def __init__(self, count=0, text=""):
                self._count, self.text = count, text
            def count(self): return self._count
            def inner_text(self, timeout=None): return self.text

        class Page:
            url = "https://somi.de/"
            def locator(self, selector):
                if selector == "body":
                    return Locator(text="MySOMI Account. Jetzt registrieren.")
                return Locator()

        state = {}
        with patch("integrations.accounts_log.get_account_for_hostname") as lookup:
            _local_account_login(None, None, {"profile": {}}, Page(), {}, state)

        lookup.assert_not_called()
        self.assertFalse(state.get("login_attempted"))
        self.assertFalse(state.get("account_required"))

    def test_linkedin_login_redirect_uses_saved_credentials_locally(self):
        class Locator:
            def __init__(self, page, selector="", role="", role_count=0):
                self.page, self.selector, self.role, self.role_count = page, selector, role, role_count
                self.first = self
            def count(self):
                if "password" in self.selector:
                    if any(token in self.selector for token in (
                        'autocomplete="new-password"', 'pwdConf', 'passwordConfirm',
                        'emailConf', 'emailConfirm',
                    )):
                        return 0
                    return 0 if self.page.logged_in else 1
                if 'input[type="email"]' in self.selector:
                    return 1
                if self.role == "button": return self.role_count
                return 0
            def inner_text(self, timeout=None): return "Sign in"
            def fill(self, value, timeout=None): self.page.filled[self.selector] = value
            def click(self, timeout=None): self.page.logged_in = True
            def is_visible(self, timeout=None): return True
            def is_enabled(self, timeout=None): return True
            def is_editable(self, timeout=None): return True
            def input_value(self, timeout=None): return ""

        class Page:
            url = "https://auth.linkedin.com/checkpoint/challenge"
            def __init__(self):
                self.logged_in = False
                self.filled = {}
            def locator(self, selector):
                return Locator(self, selector=selector)
            def get_by_role(self, role, name):
                try:
                    matches_sign_in = bool(name.search("Sign in"))
                except Exception:
                    matches_sign_in = str(name).casefold() == "sign in"
                return Locator(self, role=role, role_count=int(role == "button" and matches_sign_in))
            def wait_for_timeout(self, _ms): pass

        state = {}
        page = Page()
        with patch("integrations.accounts_log.get_account_for_hostname", return_value=("candidate@example.org", "local-secret")) as lookup:
            _local_account_login(None, None, {}, page, {}, state)

        lookup.assert_called_once_with(page.url)
        self.assertEqual(page.filled.get(
            'input[type="email"]:visible, input[autocomplete="username"]:visible, '
            'input[name*="email" i]:visible, input[name*="user" i]:visible, '
            'input[id*="username" i]:visible, input[name*="session_key" i]:visible'
        ), "candidate@example.org")
        self.assertTrue(state.get("login_attempted"))
        self.assertFalse(state.get("account_required"))
        self.assertEqual(state.get("account_domain"), "auth.linkedin.com")

    def test_linkedin_join_page_follows_existing_account_sign_in(self):
        class Locator:
            first = None
            def __init__(self, page, selector="", role="", href=""):
                self.page, self.selector, self.role, self.href = page, selector, role, href
                self.first = self
            def count(self):
                if self.role == "link": return 1
                if self.role == "button": return 1
                if "new-password" in self.selector or any(x in self.selector for x in ("pwdConf", "passwordConfirm", "emailConf", "emailConfirm")):
                    return 0
                if "password" in self.selector: return 0 if self.page.logged_in else 1
                if 'input[type="email"]' in self.selector: return 1
                return 0
            def inner_text(self, timeout=None): return "Join LinkedIn"
            def is_visible(self, timeout=None): return True
            def get_attribute(self, name): return self.href if name == "href" else ""
            def fill(self, value, timeout=None): self.page.filled[self.selector] = value
            def click(self, timeout=None):
                self.page.logged_in = True
                self.page.url = "https://www.linkedin.com/feed/"
            def is_enabled(self, timeout=None): return True
            def is_editable(self, timeout=None): return True
            def input_value(self, timeout=None): return ""

        class Page:
            url = "https://www.linkedin.com/signup"
            def __init__(self):
                self.logged_in = False
                self.filled = {}
            def locator(self, selector): return Locator(self, selector=selector)
            def get_by_role(self, role, name):
                if role == "link":
                    return Locator(self, role=role, href="https://www.linkedin.com/login")
                return Locator(self, role=role)
            def goto(self, url, **_kwargs): self.url = url
            def wait_for_timeout(self, _ms): pass

        page, state = Page(), {}
        with patch(
            "integrations.accounts_log.get_account_for_hostname",
            return_value=("candidate@example.org", "local-secret"),
        ) as lookup:
            _local_account_login(None, None, {}, page, {}, state)

        lookup.assert_called_once_with("https://www.linkedin.com/signup")
        self.assertTrue(page.logged_in)
        self.assertTrue(state.get("login_attempted"))
        self.assertFalse(state.get("account_required"))

    def test_visible_sign_in_lookup_skips_hidden_duplicate(self):
        class Match:
            def __init__(self, visible): self.visible = visible
            def is_visible(self, timeout=None): return self.visible

        class Matches:
            def __init__(self): self.items = [Match(False), Match(True)]
            def count(self): return len(self.items)
            def nth(self, index): return self.items[index]

        matches = Matches()
        self.assertIs(_first_visible_match(matches), matches.items[1])

    def test_german_linkedin_login_button_submits_saved_credentials_locally(self):
        class Locator:
            first = None
            def __init__(self, page, selector="", count=0):
                self.page, self.selector, self._count = page, selector, count
                self.first = self
            def count(self):
                if 'input[type="password"]' in self.selector:
                    if "new-password" in self.selector:
                        return 0
                    return 0 if self.page.logged_in else 1
                return self._count
            def inner_text(self, timeout=None): return "Einloggen"
            def fill(self, value, timeout=None): self.page.filled[self.selector] = value
            def click(self, timeout=None):
                self.page.login_clicks += 1
                self.page.logged_in = True
            def is_visible(self, timeout=None): return True
            def is_enabled(self, timeout=None): return True
            def is_editable(self, timeout=None): return True
            def input_value(self, timeout=None): return ""

        class Page:
            url = "https://auth.linkedin.com/checkpoint/challenge"
            def __init__(self):
                self.logged_in = False
                self.login_clicks = 0
                self.filled = {}
            def locator(self, selector):
                count = 1 if 'input[type="email"]' in selector else 0
                if selector == 'input[type="password"]' and not self.logged_in:
                    count = 1
                return Locator(self, selector, count=count)
            def get_by_role(self, role, name):
                label_matches = bool(name.search("Einloggen")) if hasattr(name, "search") else name == "Einloggen"
                return Locator(self, count=1 if role == "button" and label_matches else 0)
            def wait_for_timeout(self, _ms): pass

        page, state = Page(), {}
        with patch(
            "integrations.accounts_log.get_account_for_hostname",
            return_value=("candidate@example.org", "local-secret"),
        ):
            _local_account_login(None, None, {}, page, {}, state)

        self.assertFalse(state.get("account_required"), state)
        self.assertEqual(page.login_clicks, 1)
        self.assertTrue(page.logged_in)
        self.assertFalse(state.get("account_required"))

    def test_linkedin_public_job_modal_opens_email_sign_in(self):
        class Locator:
            first = None
            def __init__(self, page, label):
                self.page, self.label = page, label
                self.first = self
            def count(self):
                if "mit e-mail einloggen" in self.label.casefold():
                    return int(self.page.modal_open)
                if self.label.casefold() in {"einloggen", "sign in"}:
                    return 1
                return 0
            def is_visible(self, timeout=None): return self.count() > 0
            def click(self, timeout=None):
                if "mit e-mail einloggen" in self.label.casefold():
                    self.page.email_form_open = True
                else:
                    self.page.modal_open = True

        class Page:
            def __init__(self):
                self.modal_open = False
                self.email_form_open = False
            def get_by_role(self, _role, name):
                label = str(name.pattern if hasattr(name, "pattern") else name)
                if "mit e-mail" in label.casefold():
                    label = "Mit E-Mail einloggen"
                else:
                    label = "Einloggen"
                return Locator(self, label)
            def wait_for_timeout(self, _ms): pass

        page = Page()
        self.assertTrue(_open_linkedin_email_sign_in(page))
        self.assertTrue(page.modal_open)
        self.assertTrue(page.email_form_open)

    def test_linkedin_authwall_does_not_click_empty_sign_in_submit(self):
        class Action:
            first = None
            def __init__(self, page, count):
                self.page, self._count = page, count
                self.first = self
            def count(self): return self._count
            def is_visible(self, timeout=None): return self._count > 0
            def click(self, timeout=None): self.page.clicks += 1

        class Page:
            url = "https://www.linkedin.com/authwall"
            def __init__(self): self.clicks = 0
            def locator(self, _selector): return Action(self, 1)
            def get_by_role(self, _role, name):
                label = str(name.pattern if hasattr(name, "pattern") else name).casefold()
                return Action(self, 0 if "mit e-mail" in label else 1)
            def wait_for_timeout(self, _ms): pass

        page = Page()
        self.assertFalse(_open_linkedin_email_sign_in(page))
        self.assertEqual(page.clicks, 0)

    def test_linkedin_authwall_retries_when_login_form_renders_late(self):
        class Locator:
            first = None
            def __init__(self, page, selector="", role="", role_count=0):
                self.page, self.selector, self.role, self.role_count = page, selector, role, role_count
                self.first = self
            def count(self):
                if "password" in self.selector:
                    if any(token in self.selector for token in (
                        "new-password", "pwdConf", "passwordConfirm", "emailConf", "emailConfirm",
                    )):
                        return 0
                    return int(self.page.form_ready)
                if "input[type=\"email\"]" in self.selector:
                    return int(self.page.form_ready)
                if self.role == "button": return int(self.page.form_ready and self.role_count)
                return 0
            def inner_text(self, timeout=None): return "Sign in"
            def fill(self, value, timeout=None): self.page.filled[self.selector] = value
            def click(self, timeout=None): self.page.login_clicks += 1
            def is_visible(self, timeout=None): return True
            def is_enabled(self, timeout=None): return True
            def is_editable(self, timeout=None): return True
            def input_value(self, timeout=None): return ""

        class Page:
            url = "https://www.linkedin.com/authwall"
            def __init__(self):
                self.form_ready = False
                self.filled = {}
                self.login_clicks = 0
            def locator(self, selector): return Locator(self, selector=selector)
            def get_by_role(self, role, name):
                try:
                    matches_sign_in = bool(name.search("Sign in"))
                except Exception:
                    matches_sign_in = str(name).casefold() == "sign in"
                return Locator(self, role=role, role_count=int(role == "button" and matches_sign_in))
            def wait_for_timeout(self, _ms): pass

        page, state = Page(), {}
        with patch(
            "integrations.accounts_log.get_account_for_hostname",
            return_value=("candidate@example.org", "local-secret"),
        ) as lookup:
            _local_account_login(None, None, {}, page, {}, state)
            self.assertFalse(state.get("login_attempted"))
            self.assertTrue(state.get("login_form_pending"))
            page.form_ready = True
            _local_account_login(None, None, {}, page, {}, state)

        lookup.assert_called_once_with(page.url)
        self.assertTrue(state.get("login_attempted"))
        self.assertEqual(page.login_clicks, 1)

    def test_passwordless_registration_without_saved_credentials_stays_pending(self):
        class Locator:
            first = None
            def __init__(self, count=0, text=""):
                self._count, self.text = count, text
                self.values = []
            def count(self): return self._count
            def inner_text(self, timeout=None): return self.text
            def fill(self, value, timeout=None): self.values.append(value)

        class Page:
            url = "https://jobs.example.com/register"
            def __init__(self):
                self.body = Locator(text="Create an account using your email")
                self.email = Locator(count=1)
            def locator(self, selector):
                if selector == "body": return self.body
                if selector == 'input[type="password"]': return Locator()
                if selector.startswith('input[type="email"]'): return self.email
                return Locator()

        page, state = Page(), {}
        with patch("integrations.accounts_log.get_account_for_hostname", return_value=None):
            _local_account_login(None, None, {"profile": {}}, page, {}, state)
        self.assertIn("Account registration needs", state.get("account_required", ""))
        self.assertEqual(page.email.values, [])

    def test_german_successfactors_registration_is_gated_before_form_filling(self):
        class Locator:
            def __init__(self, count=0, text=""):
                self._count, self.text, self.values = count, text, []
            def count(self): return self._count
            def inner_text(self, timeout=None): return self.text
            def fill(self, value, timeout=None): self.values.append(value)

        class Page:
            url = "https://career5.successfactors.eu/careers?company=HOEProd"
            def __init__(self):
                self.body = Locator(text=(
                    "Sie sind bereits als Benutzer registriert? "
                    "Bitte melden Sie sich hier an."
                ))
                self.passwords = Locator(count=2)
                self.confirmation_fields = Locator(count=2)
            def locator(self, selector):
                if selector == "body": return self.body
                if selector == 'input[type="password"]:visible': return self.passwords
                if selector == 'input[type="password"][autocomplete="new-password"]:visible': return Locator()
                if 'pwdConf' in selector or 'emailConf' in selector: return self.confirmation_fields
                return Locator()

        page, state = Page(), {}
        with patch("integrations.accounts_log.get_account_for_hostname", return_value=None):
            _local_account_login(None, None, {"profile": {}}, page, {}, state)
        self.assertTrue(state.get("registration_detected"))
        self.assertIn("Account registration needs", state.get("account_required", ""))
        self.assertEqual(page.passwords.values, [])

    def test_engine_uses_standard_browser_and_leaves_captchas_manual(self):
        engine, _db = _load_engine()
        self.assertFalse(engine.USING_PATCHRIGHT)
        self.assertFalse(engine.try_solve_turnstile(None))
        self.assertFalse(engine.try_solve_recaptcha_audio(None))
        self.assertFalse(engine._solve_hcaptcha_local(None))
        self.assertFalse(engine.try_solve_turnstile_or_captcha(None))


if __name__ == "__main__":
    unittest.main()
