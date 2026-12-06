import asyncio
import json
import tempfile
import unittest
from unittest import mock
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from integrations.cli import _prepare_cli_line, dispatch_command
from integrations import application_settings


def run_immediate(coroutine):
    """Run a command coroutine that is expected to complete without blocking."""
    try:
        coroutine.send(None)
    except StopIteration as result:
        return result.value
    raise AssertionError("Command unexpectedly waited for an external event")


@dataclass
class FakeState:
    mode: str = "controller"
    is_searching: bool = False
    paused: bool = False
    afk: bool = False
    unanswered_prompts: int = 0
    diligent: bool = False
    cli_command_pending: bool = False
    jobs_found_today: int = 0
    jobs_skipped_today: int = 0
    jobs_found_total: int = 0
    jobs_applied_today: int = 0
    jobs_applied_total: int = 0
    errors_today: int = 0
    trigger_search: asyncio.Event = field(default_factory=asyncio.Event)
    trigger_apply: asyncio.Event = field(default_factory=asyncio.Event)
    shutdown_event: asyncio.Event = field(default_factory=asyncio.Event)

    def summary(self):
        return {
            "mode": self.mode,
            "jobs_found_today": self.jobs_found_today,
            "jobs_applied_today": self.jobs_applied_today,
            "jobs_skipped_today": self.jobs_skipped_today,
            "errors_today": self.errors_today,
        }


class FakeBot:
    def __init__(self):
        self._user_instructions = asyncio.Queue()
        self.closed = False

    async def close(self):
        self.closed = True


class CliCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self._old_settings_file = application_settings._SETTINGS_FILE
        application_settings._SETTINGS_FILE = Path(self.temp_dir.name) / "application_settings.json"
        self.state = FakeState()
        self.bot = FakeBot()
        self.config = SimpleNamespace(
            SEARCH_KEYWORDS=["Python"],
            SEARCH_LOCATION="Example City",
            SCREENSHOTS_DIR=Path("screenshots"),
            APPLY_DELAY_HOURS=24.0,
            SCRAPER_TIME_LIMIT_SECONDS=120,
            ALTER_CV_BEFORE_APPLY=False,
            ALTER_COVER_LETTER_BEFORE_APPLY=True,
        )
        self.messages = []

    def tearDown(self):
        application_settings._SETTINGS_FILE = self._old_settings_file
        self.temp_dir.cleanup()

    def command(self, line):
        return run_immediate(dispatch_command(line, self.config, self.state, self.bot, self.messages.append))

    def test_start_and_apply_trigger_their_workflows(self):
        self.command("!start")
        self.command("!apply")
        self.assertTrue(self.state.trigger_search.is_set())
        self.assertTrue(self.state.trigger_apply.is_set())
        self.assertTrue(self.state.cli_command_pending)

    def test_mode_specific_commands_are_rejected(self):
        self.state.mode = "seeker"
        self.command("!apply")
        self.assertFalse(self.state.trigger_apply.is_set())
        self.assertFalse(self.state.cli_command_pending)

        self.state.mode = "applier"
        self.command("!start")
        self.assertFalse(self.state.trigger_search.is_set())

    def test_target_location_and_run_controls(self):
        self.command("!target Robotics, Python")
        self.command("!location Munich")
        self.command("!pause")
        self.assertEqual(self.config.SEARCH_KEYWORDS, ["Robotics", "Python"])
        self.assertEqual(self.config.SEARCH_LOCATION, "Munich")
        self.assertTrue(self.state.paused)

        self.command("!resume")
        self.assertFalse(self.state.paused)

    def test_afk_diligent_and_live_instruction_commands(self):
        self.command("!afk")
        self.command("!diligent")
        self.command("!do review the location field")
        self.assertTrue(self.state.afk)
        self.assertTrue(self.state.diligent)
        self.assertEqual(self.bot._user_instructions.get_nowait(), "review the location field")

        self.command("!back")
        self.assertFalse(self.state.afk)

    def test_help_status_stats_and_unknown_commands(self):
        self.command("!help")
        self.command("!status")
        self.command("!stats")
        self.command("!not-a-command")
        self.assertIn("!start", self.messages[0])
        self.assertIn('"mode": "controller"', self.messages[1])
        self.assertIn("Applied: 0", self.messages[2])
        self.assertIn("Unknown command", self.messages[3])

    def test_terminate_requests_clean_shutdown(self):
        should_continue = self.command("!terminate")
        self.assertFalse(should_continue)
        self.assertTrue(self.state.shutdown_event.is_set())
        self.assertTrue(self.bot.closed)

    def test_application_delay_and_document_toggles_persist_via_cli(self):
        self.command("!apply_delay 36")
        self.command("!alter_cv on")
        self.command("!alter_cover_letter off")
        self.assertEqual(self.config.APPLY_DELAY_HOURS, 36.0)
        self.assertTrue(self.config.ALTER_CV_BEFORE_APPLY)
        self.assertFalse(self.config.ALTER_COVER_LETTER_BEFORE_APPLY)
        stored = json.loads(application_settings._SETTINGS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(stored, {
            "apply_delay_hours": 36.0,
            "alter_cv": True,
            "alter_cover_letter": False,
        })

    def test_scraper_time_limit_persists_via_cli_and_reload(self):
        self.command("!scraper_time 300")
        self.assertEqual(self.config.SCRAPER_TIME_LIMIT_SECONDS, 300)
        self.assertIn("300 seconds", self.messages[-1])

        from config import Config
        reloaded = Config()
        self.assertEqual(reloaded.SCRAPER_TIME_LIMIT_SECONDS, 300)

        self.command("!scraper_time 3601")
        self.assertEqual(self.config.SCRAPER_TIME_LIMIT_SECONDS, 300)

    def test_credential_commands_never_echo_password(self):
        secret = "TestPassword-OnlyForTest"
        with mock.patch("integrations.cli.save_account_json") as save:
            self.command(f"!credential add example.com applicant@example.com {secret}")
            save.assert_called_once_with("example.com", "applicant@example.com", secret)
        self.assertTrue(self.state.trigger_apply.is_set())
        self.assertTrue(self.state.cli_command_pending)
        self.assertIn("Retrying eligible applications now.", self.messages[-1])
        with mock.patch("integrations.cli.list_account_domains", return_value=[("example.com", "applicant@example.com")]):
            self.command("!credential list")
        self.assertTrue(all(secret not in message for message in self.messages))
        self.assertIn("applicant@example.com", self.messages[-1])

    def test_cli_credential_add_prompts_for_hidden_password(self):
        prompts = []

        def password_prompt(message):
            prompts.append(message)
            return "secret-value"

        command = _prepare_cli_line(
            "!credential add jobs.example.com applicant@example.com",
            password_prompt=password_prompt,
        )

        self.assertEqual(
            command,
            "!credential add jobs.example.com applicant@example.com secret-value",
        )
        self.assertEqual(prompts, ["Password (hidden): "])

    def test_cli_noncredential_commands_never_prompt(self):
        command = _prepare_cli_line(
            "!apply",
            password_prompt=lambda _message: self.fail("unexpected password prompt"),
        )
        self.assertEqual(command, "!apply")

    def test_cli_rejects_inline_credential_password(self):
        with self.assertRaisesRegex(ValueError, "Do not type a password"):
            _prepare_cli_line(
                "!credential add jobs.example.com applicant@example.com secret-value",
                password_prompt=lambda _message: self.fail("unexpected password prompt"),
            )


if __name__ == "__main__":
    unittest.main()
