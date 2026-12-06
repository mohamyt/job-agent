"""Standalone controller for the job application workflow."""
import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

from config import Config
from agent.cv_parser import parse_cv_local
from integrations.console_bot import ConsoleJobAgent
from integrations.cli import run_cli
from integrations.sheets import SheetsManager
from job_applier.applier import run_application_cycle

logger = logging.getLogger("job_applier.main")


async def _run_discord(bot, token: str) -> None:
    try:
        await bot.start(token)
    except Exception:
        logger.exception("Discord connection failed; the CLI applier remains available")
        print("Discord is offline. Continue using the CLI; fix the Discord token or permissions to restore notifications.")


@dataclass
class ApplierState:
    mode: str = "applier"
    is_searching: bool = False
    paused: bool = False
    afk: bool = False
    unanswered_prompts: int = 0
    diligent: bool = False
    current_platform: str = ""
    current_job: str = ""
    jobs_found_today: int = 0
    jobs_skipped_today: int = 0
    jobs_found_total: int = 0
    jobs_applied_today: int = 0
    jobs_applied_total: int = 0
    errors_today: int = 0
    last_search: str = ""
    trigger_apply: asyncio.Event = field(default_factory=asyncio.Event)
    shutdown_event: asyncio.Event = field(default_factory=asyncio.Event)

    def summary(self) -> dict:
        return {
            "mode": self.mode,
            "is_searching": self.is_searching,
            "paused": self.paused,
            "afk": self.afk,
            "diligent": self.diligent,
            "current_platform": self.current_platform,
            "current_job": self.current_job,
            "jobs_found_today": self.jobs_found_today,
            "jobs_skipped_today": self.jobs_skipped_today,
            "jobs_found_total": self.jobs_found_total,
            "jobs_applied_today": self.jobs_applied_today,
            "jobs_applied_total": self.jobs_applied_total,
            "errors_today": self.errors_today,
            "last_search": self.last_search,
        }


async def application_loop(config: Config, state: ApplierState, profile: dict, bot) -> None:
    last_date = datetime.now().date()
    fired_today: set[str] = set()
    while not state.shutdown_event.is_set():
        today = datetime.now().date()
        if today != last_date:
            state.jobs_applied_today = 0
            state.jobs_skipped_today = 0
            state.errors_today = 0
            fired_today.clear()
            last_date = today
        now_hhmm = datetime.now().strftime("%H:%M")
        if not state.paused:
            if state.trigger_apply.is_set():
                state.trigger_apply.clear()
                await run_application_cycle(config, state, profile, bot)
            elif now_hhmm in config.APPLY_SCHEDULE and now_hhmm not in fired_today:
                fired_today.add(now_hhmm)
                await run_application_cycle(config, state, profile, bot)
        await asyncio.sleep(2)


async def main() -> None:
    Path("logs").mkdir(exist_ok=True)
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            handlers=[
                logging.StreamHandler(sys.stdout),
                logging.FileHandler("logs/applier.log", encoding="utf-8"),
            ],
        )

    config = Config()
    discord_enabled = bool(config.DISCORD_BOT_TOKEN)
    missing = config.validate(require_discord=discord_enabled)
    if missing:
        print(f"[ERROR] Missing required settings: {', '.join(missing)}")
        print("Copy .env.example to .env and fill in the values.")
        sys.exit(1)

    for directory in (config.SESSIONS_DIR, config.LOGS_DIR, config.SCREENSHOTS_DIR, config.APPLIED_DIR):
        directory.mkdir(exist_ok=True)
    from job_applier.documents import refresh_document_assessments
    try:
        refresh_document_assessments(config)
    except Exception:
        logging.getLogger("job_applier").exception("Could not refresh the local application-document map")

    from integrations.accounts_log import sanitize_legacy_account_log
    sanitize_legacy_account_log(config.ACCOUNTS_LOG_FILE)

    SheetsManager(config).setup()
    profile = parse_cv_local(config.CV_TEX)
    from agent.profile import apply_confirmed_profile
    profile = apply_confirmed_profile(profile, PROJECT_ROOT / "user_confirmed_profile.json")

    state = ApplierState()
    if discord_enabled:
        from integrations.discord_bot import JobAgentBot
        bot = JobAgentBot(config, state)
    else:
        bot = ConsoleJobAgent(config, state)
    tasks = [application_loop(config, state, profile, bot), run_cli(config, state, bot)]
    if discord_enabled:
        tasks.append(_run_discord(bot, config.DISCORD_BOT_TOKEN))
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
