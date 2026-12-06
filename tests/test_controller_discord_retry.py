import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import controller


class DiscordRetryTests(unittest.TestCase):
    def test_transient_gateway_failure_retries_until_connected(self):
        class Bot:
            def __init__(self):
                self.login_calls = 0
                self.connect_calls = 0

            async def login(self, _token):
                self.login_calls += 1

            async def connect(self, reconnect=True):
                self.connect_calls += 1
                if self.connect_calls == 1:
                    raise RuntimeError("temporary gateway failure")

            def is_closed(self):
                return False

        bot = Bot()
        with patch.object(controller.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            asyncio.run(controller._run_discord(bot, "test-token"))

        self.assertEqual(bot.login_calls, 1)
        self.assertEqual(bot.connect_calls, 2)
        sleep.assert_awaited_once_with(5)


if __name__ == "__main__":
    unittest.main()
