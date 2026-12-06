import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from job_applier.form_filler import _optional_consent_scope, execute_action


class OptionalConsentTests(unittest.IsolatedAsyncioTestCase):
    def test_scope_matches_future_role_and_marketing_consent(self):
        self.assertTrue(_optional_consent_scope("TALENTPOOL: contact me about future roles"))
        self.assertTrue(_optional_consent_scope("Newsletter and marketing updates"))
        self.assertFalse(_optional_consent_scope("I confirm the privacy notice for this application"))

    async def test_affirmative_talent_pool_action_selects_decline_option(self):
        class Mouse:
            def __init__(self):
                self.clicks = []

            async def click(self, x, y):
                self.clicks.append((x, y))

        class Page:
            url = "https://careers.example.org/apply"

            def __init__(self):
                self.mouse = Mouse()
                self.evaluated = False

            async def evaluate(self, _script, label):
                self.evaluated = True
                self.asserted_label = label
                return {
                    "status": "decline",
                    "bbox": {"x": 100, "y": 200, "width": 80, "height": 24},
                    "text": "Ich stimme nicht zu",
                }

        page = Page()
        with patch("job_applier.form_filler._get_screen_offset", new=AsyncMock(return_value=(0, 0))), \
             patch("job_applier.form_filler.pyautogui.moveTo"), \
             patch("job_applier.form_filler.asyncio.sleep", new=AsyncMock()):
            result = await execute_action(page, {"action": "click", "element": "Ich stimme zu"})

        self.assertTrue(result)
        self.assertTrue(page.evaluated)
        self.assertEqual(page.asserted_label, "Ich stimme zu")
        self.assertEqual(page.mouse.clicks, [(140.0, 212.0)])

    async def test_affirmative_talent_pool_is_blocked_without_decline_choice(self):
        class Page:
            url = "https://careers.example.org/apply"

            async def evaluate(self, _script, _label):
                return {"status": "no-negative-option"}

        with patch("job_applier.form_filler.asyncio.sleep", new=AsyncMock()):
            result = await execute_action(Page(), {"action": "click", "element": "I agree"})

        self.assertFalse(result)


if __name__ == "__main__":
    unittest.main()
