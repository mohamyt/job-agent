import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from job_applier.aihawk_adapter import SYSTEM, _PolicySession
from job_applier.applier import _aihawk_retry_if_empty, _retryable_empty_form
from aihawk.apply import _Watch, _required_field_gaps, fill_form


class AIHawkFallbackTests(unittest.TestCase):
    def test_loop_watch_ignores_changing_screenshot_bytes(self):
        watch = _Watch()
        watch.saw("browser_take_screenshot", {}, "Done", "frame-one")
        watch.saw("browser_take_screenshot", {}, "Done", "frame-two")

        self.assertEqual(watch._repeats(2), 1)

    def test_required_field_audit_reads_missing_fields(self):
        class Session:
            async def call_tool(self, name, arguments):
                self.name, self.arguments = name, arguments
                return SimpleNamespace(isError=False, content=[SimpleNamespace(text='["Email *"]')])

        session = Session()
        self.assertEqual(asyncio.run(_required_field_gaps(session)), ["Email *"])
        self.assertEqual(session.name, "browser_evaluate")
        self.assertIn("aria-required", session.arguments["expression"])
        self.assertIn("required", session.arguments["expression"])

    def test_ready_form_loops_back_to_fill_required_audit_gaps(self):
        class ToolCall:
            def __init__(self, call_id, name, arguments):
                self.id = call_id
                self.function = SimpleNamespace(name=name, arguments=json.dumps(arguments))

        class Message:
            def __init__(self, calls): self.tool_calls = calls
            def model_dump(self, exclude_none=True): return {"role": "assistant", "content": None}

        class Session:
            def __init__(self): self.field_filled = False
            async def call_tool(self, name, arguments):
                if name == "browser_evaluate":
                    value = "1" if "#submit" in arguments["expression"] else (
                        "[]" if self.field_filled else '["Email *"]'
                    )
                elif name == "browser_type":
                    self.field_filled = True
                    value = "Email entered"
                else:
                    value = "ok"
                return SimpleNamespace(isError=False, content=[SimpleNamespace(text=value)])

        ready = {"status": "ready", "blocked_by": "none", "summary": "Form filled", "submit_selector": "#submit", "made_account": False}
        responses = [
            Message([ToolCall("finish-1", "finish_form", ready)]),
            Message([ToolCall("type-1", "browser_type", {"selector": "#email", "text": "candidate@example.org"})]),
            Message([ToolCall("finish-2", "finish_form", ready)]),
        ]

        async def fake_chat(*args, **kwargs):
            return SimpleNamespace(choices=[SimpleNamespace(message=responses.pop(0))], usage=None), "test-request"

        with patch("aihawk.apply.chat", side_effect=fake_chat):
            session = Session()
            report = asyncio.run(fill_form(session, [], object(), "test-model", "job brief"))

        self.assertEqual(report.status, "ready")
        self.assertTrue(session.field_filled)
        self.assertEqual(report.steps, 3)

    def test_safety_prompt_keeps_account_credentials_local(self):
        self.assertIn("Do not infer or guess", SYSTEM)
        self.assertIn("Never create, enter, or disclose passwords", SYSTEM)
        self.assertIn("Job Agent handles", SYSTEM)
        self.assertIn("Never open a browser mailbox", SYSTEM)
        self.assertIn("Gmail API adapter", SYSTEM)
        self.assertIn("Do not solve or bypass", SYSTEM)
        self.assertIn("every optional category as 0/N accepted", SYSTEM)
        self.assertIn("Never click accept-all", SYSTEM)
        self.assertIn("residence permit only when the form explicitly asks for identity documentation", SYSTEM)

    def test_policy_blocks_outlook_and_mailto_navigation(self):
        class Session:
            def __init__(self): self.calls = []
            async def call_tool(self, name, arguments):
                self.calls.append(name)
                if name == "browser_evaluate":
                    return SimpleNamespace(content=[SimpleNamespace(text="mailto:apply@example.com")])
                return SimpleNamespace(content=[])

        async def page_reader(_session):
            return "https://jobs.example.com/apply"

        async def scenario():
            session = Session()
            policy = _PolicySession(session, "candidate+ajob@example.com", page_reader)
            outlook = await policy.call_tool("browser_navigate", {"url":"https://outlook.live.com/mail/"})
            self.assertTrue(outlook.isError)
            self.assertEqual(session.calls, [])
            mailto = await policy.call_tool("browser_click", {"selector":"a.apply-by-email"})
            self.assertTrue(mailto.isError)
            self.assertEqual(session.calls, ["browser_read_text", "browser_evaluate"])

        asyncio.run(scenario())

    def test_policy_blocks_browser_actions_on_human_verification(self):
        class Session:
            def __init__(self): self.calls = []
            async def call_tool(self, name, arguments):
                self.calls.append(name)
                if name == "browser_read_text":
                    return SimpleNamespace(content=[SimpleNamespace(
                        text="Additional Verification Required. Verify you are human.",
                    )])
                return SimpleNamespace(content=[])

        async def page_reader(_session):
            return "https://jobs.example.com/apply"

        async def scenario():
            session = Session()
            policy = _PolicySession(session, "candidate+ajob@example.com", page_reader)
            result = await policy.call_tool("browser_click", {"selector": "button.apply"})
            self.assertTrue(result.isError)
            self.assertTrue(policy.human_verification_required)
            self.assertEqual(session.calls, ["browser_read_text"])

        asyncio.run(scenario())

    def test_hidden_upload_input_retries_with_visible_chooser_control(self):
        class Session:
            def __init__(self): self.calls = []
            async def call_tool(self, name, arguments):
                self.calls.append((name, arguments))
                if name == "browser_upload_files" and len([c for c in self.calls if c[0] == name]) == 1:
                    return SimpleNamespace(isError=True, content=[SimpleNamespace(
                        text="The file input is hidden and no label on the page opens it.",
                    )])
                if name == "browser_evaluate":
                    return SimpleNamespace(isError=False, content=[SimpleNamespace(text="form button.upload-files")])
                return SimpleNamespace(isError=False, content=[SimpleNamespace(text="File attached")])

        async def page_reader(_session):
            return "https://jobs.example.com/apply"

        async def scenario():
            session = Session()
            policy = _PolicySession(session, "candidate+ajob@example.com", page_reader)
            result = await policy.call_tool("browser_upload_files", {
                "selector": "#resume-input", "paths": [r"C:\\application_documents\\CV.pdf"],
            })
            self.assertFalse(result.isError)
            uploads = [args for name, args in session.calls if name == "browser_upload_files"]
            self.assertEqual(len(uploads), 2)
            self.assertEqual(uploads[1]["selector"], "form button.upload-files")
            self.assertEqual(uploads[1]["paths"], uploads[0]["paths"])

        asyncio.run(scenario())

    def test_confirmed_salutation_is_allowed_when_option_value_differs_from_label(self):
        class Session:
            def __init__(self): self.calls = []
            async def call_tool(self, name, arguments):
                self.calls.append(name)
                if name == "browser_read_text":
                    return SimpleNamespace(isError=False, content=[SimpleNamespace(text="Application form")])
                if name == "browser_evaluate":
                    return SimpleNamespace(isError=False, content=[SimpleNamespace(text="Frau")])
                return SimpleNamespace(isError=False, content=[SimpleNamespace(text="Selected")])

        async def page_reader(_session):
            return "https://jobs.example.com/apply"

        async def scenario():
            session = Session()
            policy = _PolicySession(
                session, "candidate+ajob@example.com", page_reader,
                confirmed_salutation="Frau",
            )
            result = await policy.call_tool("browser_select_option", {
                "selector": "select#salutation", "value": "1",
            })
            self.assertFalse(result.isError)
            self.assertEqual(session.calls[-1], "browser_select_option")

        asyncio.run(scenario())

    def test_only_pre_submit_empty_form_failures_are_retryable(self):
        self.assertTrue(_retryable_empty_form("only 0 field(s) filled — form may not have loaded correctly"))
        self.assertTrue(_retryable_empty_form("only 0 fields filled — form may not have loaded correctly"))
        self.assertTrue(_retryable_empty_form("required fields incomplete: E-Mail *"))
        self.assertTrue(_retryable_empty_form("no-submit-button"))
        self.assertFalse(_retryable_empty_form("submit was clicked but no confirmation appeared"))

    def test_visual_fallback_replaces_only_empty_form_failure(self):
        primary = SimpleNamespace(status="failed", message="only 0 field(s) filled")
        fallback = SimpleNamespace(status="applied", message="Submission confirmed")

        with patch("job_applier.aihawk_adapter.apply_job", new=AsyncMock(return_value=fallback)) as apply:
            result = asyncio.run(_aihawk_retry_if_empty(
                "https://jobs.example.com/apply", {"title": "Robotics Engineer"}, primary,
            ))

        self.assertIs(result, fallback)
        apply.assert_awaited_once()

    def test_visual_fallback_retries_pending_action_only_for_zero_filled_fields(self):
        primary = SimpleNamespace(status="pending_action", message="only 0 field(s) filled")
        fallback = SimpleNamespace(status="applied", message="Submission confirmed")

        with patch("job_applier.aihawk_adapter.apply_job", new=AsyncMock(return_value=fallback)) as apply:
            result = asyncio.run(_aihawk_retry_if_empty(
                "https://jobs.example.com/apply", {"title": "Robotics Engineer"}, primary,
            ))

        self.assertIs(result, fallback)
        apply.assert_awaited_once()

    def test_visual_fallback_does_not_repeat_non_empty_failure(self):
        primary = SimpleNamespace(status="failed", message="submission could not be confirmed")

        with patch("job_applier.aihawk_adapter.apply_job", new=AsyncMock()) as apply:
            result = asyncio.run(_aihawk_retry_if_empty(
                "https://jobs.example.com/apply", {"title": "Robotics Engineer"}, primary,
            ))

        self.assertIs(result, primary)
        apply.assert_not_awaited()

    def test_visual_fallback_does_not_retry_captcha_or_login_gates(self):
        for message in (
            "A human verification challenge blocks the form",
            "The site requires account sign-in",
        ):
            with self.subTest(message=message):
                primary = SimpleNamespace(status="pending_action", message=message)
                with patch("job_applier.aihawk_adapter.apply_job", new=AsyncMock()) as apply:
                    result = asyncio.run(_aihawk_retry_if_empty(
                        "https://jobs.example.com/apply", {"title": "Robotics Engineer"}, primary,
                    ))

                self.assertIs(result, primary)
                apply.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
