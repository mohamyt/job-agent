import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from integrations.discord_bot import JobAgentBot


class DiscordNotificationTests(unittest.TestCase):
    def test_long_diagnostics_are_clipped_before_discord_send(self):
        channel = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(
            config=SimpleNamespace(DISCORD_CHANNEL_ID=123),
            state=SimpleNamespace(cli_command_pending=False),
            get_channel=lambda _channel_id: channel,
        )

        asyncio.run(JobAgentBot.notify(bot, "x" * 5000))

        message = channel.send.await_args.args[0]
        self.assertLessEqual(len(message), 1900)
        self.assertTrue(message.endswith("… [message clipped]"))

    def test_cli_started_cycle_notifications_are_also_printed(self):
        channel = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(
            config=SimpleNamespace(DISCORD_CHANNEL_ID=123),
            state=SimpleNamespace(cli_command_pending=True),
            get_channel=lambda _channel_id: channel,
        )

        with patch("builtins.print") as console:
            asyncio.run(JobAgentBot.notify(bot, "No jobs are eligible."))

        console.assert_called_once_with("No jobs are eligible.")
        channel.send.assert_awaited_once_with("No jobs are eligible.")

    def test_notification_fetches_channel_when_cache_misses(self):
        channel = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(
            config=SimpleNamespace(DISCORD_CHANNEL_ID=123),
            state=SimpleNamespace(cli_command_pending=False),
            get_channel=lambda _channel_id: None,
            fetch_channel=AsyncMock(return_value=channel),
        )

        asyncio.run(JobAgentBot.notify(bot, "Account action needed."))

        bot.fetch_channel.assert_awaited_once_with(123)
        channel.send.assert_awaited_once_with("Account action needed.")

    def test_discord_send_failure_does_not_escape_notification(self):
        channel = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("offline")))
        bot = SimpleNamespace(
            config=SimpleNamespace(DISCORD_CHANNEL_ID=123),
            state=SimpleNamespace(cli_command_pending=False),
            get_channel=lambda _channel_id: channel,
        )

        asyncio.run(JobAgentBot.notify(bot, "Application paused."))

        channel.send.assert_awaited_once_with("Application paused.")


if __name__ == "__main__":
    unittest.main()
