"""Console interaction adapter used when Discord is not configured."""
import asyncio
from pathlib import Path


class ConsoleJobAgent:
    def __init__(self, config, state):
        self.config = config
        self.state = state
        self._user_instructions: asyncio.Queue[str] = asyncio.Queue()
        self._pending_question: asyncio.Future | None = None

    async def notify(self, message: str, screenshot_path: Path | None = None) -> None:
        print(message)
        if screenshot_path and Path(screenshot_path).exists():
            print(f"Screenshot: {screenshot_path}")

    async def ask_user(self, question: str, screenshot_path: Path | None = None) -> str:
        if self.state.afk:
            await self.notify("AFK mode is on. Skipping this application prompt.", screenshot_path)
            return "skip"
        await self.notify(f"Input needed: {question}", screenshot_path)
        loop = asyncio.get_running_loop()
        self._pending_question = loop.create_future()
        try:
            return await asyncio.wait_for(self._pending_question, timeout=600)
        except asyncio.TimeoutError:
            self.state.unanswered_prompts += 1
            if self.state.unanswered_prompts >= 3:
                self.state.afk = True
            return "skip"
        finally:
            self._pending_question = None

    def submit_cli_answer(self, answer: str) -> bool:
        if self._pending_question and not self._pending_question.done():
            self._pending_question.set_result(answer)
            self.state.unanswered_prompts = 0
            return True
        return False

    def pop_instruction(self) -> str | None:
        try:
            return self._user_instructions.get_nowait()
        except asyncio.QueueEmpty:
            return None

    async def close(self) -> None:
        self.state.shutdown_event.set()
