"""Single-process controller for job discovery, applications, and Discord."""
import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

from config import Config
from agent.cv_parser import parse_cv
from job_applier.applier import run_application_cycle
from integrations.cli import run_cli
from integrations.console_bot import ConsoleJobAgent
from job_seeker.searcher import SearcherState, run_search_cycle

logger = logging.getLogger("main")


def _scheduled_events_between(
    start_exclusive: datetime,
    end_inclusive: datetime,
    search_schedule: list[str],
    apply_schedule: list[str],
) -> list[tuple[datetime, str, str]]:
    """Return scheduled events whose minute passed between controller checks."""
    events: list[tuple[datetime, str, str]] = []
    day = start_exclusive.date()
    while day <= end_inclusive.date():
        for kind, schedule in (("search", search_schedule), ("apply", apply_schedule)):
            for label in schedule:
                try:
                    hour, minute = (int(part) for part in label.split(":", 1))
                    if not (0 <= hour <= 23 and 0 <= minute <= 59):
                        continue
                    scheduled_at = datetime.combine(day, datetime.min.time()).replace(
                        hour=hour, minute=minute,
                    )
                except (TypeError, ValueError):
                    continue
                if start_exclusive < scheduled_at <= end_inclusive:
                    events.append((scheduled_at, kind, label))
        day += timedelta(days=1)
    return sorted(events)


async def _run_discord(bot, token: str) -> None:
    failures = 0
    while True:
        try:
            # Keep login/setup separate from gateway retries. Re-running
            # Client.start() after a gateway handshake failure repeats
            # setup_hook and can reload already-registered command cogs.
            await bot.login(token)
            break
        except Exception:
            failures += 1
            delay = min(5 * (2 ** min(failures - 1, 4)), 60)
            logger.exception("Discord login failed; CLI controller remains available")
            print(f"Discord is offline. Retrying login in {delay} seconds; continue using the CLI meanwhile.")
            await asyncio.sleep(delay)

    failures = 0
    while not bot.is_closed():
        try:
            await bot.connect(reconnect=True)
            return
        except Exception:
            failures += 1
            delay = min(5 * (2 ** min(failures - 1, 4)), 60)
            logger.exception("Discord connection failed; CLI controller remains available")
            print(f"Discord is offline. Retrying in {delay} seconds; continue using the CLI meanwhile.")
            await asyncio.sleep(delay)


async def scheduler_loop(config: Config, state: SearcherState, profile: dict, bot) -> None:
    """Run scheduled searches/applications and accept CLI/Discord triggers."""
    last_date = datetime.now().date()
    last_schedule_check = datetime.now()
    pending_schedules: list[tuple[datetime, str, str]] = []

    while not state.shutdown_event.is_set():
        now = datetime.now()
        pending_schedules.extend(_scheduled_events_between(
            last_schedule_check,
            now,
            config.SEARCH_SCHEDULE,
            config.APPLY_SCHEDULE,
        ))
        last_schedule_check = now

        today = datetime.now().date()
        if today != last_date:
            state.jobs_applied_today = 0
            state.jobs_found_today = 0
            state.jobs_skipped_today = 0
            state.errors_today = 0
            last_date = today

        if state.paused:
            # A user pause cancels missed scheduled work. It will resume at
            # the next scheduled time after the user explicitly resumes.
            pending_schedules.clear()
        else:
            if state.trigger_apply.is_set():
                state.trigger_apply.clear()
                try:
                    await run_application_cycle(config, state, profile, bot)
                finally:
                    state.cli_command_pending = False
            elif state.trigger_search.is_set():
                state.trigger_search.clear()
                try:
                    await run_search_cycle(config, state, profile, bot)
                finally:
                    state.cli_command_pending = False
            elif pending_schedules:
                _scheduled_at, kind, label = pending_schedules.pop(0)
                if kind == "apply":
                    await run_application_cycle(config, state, profile, bot)
                else:
                    await run_search_cycle(config, state, profile, bot)
                    if not state.paused and not state.shutdown_event.is_set():
                        logger.info(
                            "Scheduled seeker cycle %s finished; starting its single application pass",
                            label,
                        )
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
                logging.FileHandler("logs/agent.log", encoding="utf-8"),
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
        logger.exception("Could not refresh the local application-document map")

    from integrations.accounts_log import sanitize_legacy_account_log
    sanitize_legacy_account_log(config.ACCOUNTS_LOG_FILE)

    from integrations.sheets import SheetsManager

    SheetsManager(config).setup()

    logger.info("Parsing CV…")
    profile = parse_cv(config.CV_TEX, config.DEEPSEEK_API_KEY, config.AI_MODEL)
    from agent.profile import apply_confirmed_profile
    profile = apply_confirmed_profile(profile, PROJECT_ROOT / "user_confirmed_profile.json")
    logger.info("CV parsed: %s", profile.get("name"))

    state = SearcherState(mode="controller")
    if discord_enabled:
        from integrations.discord_bot import JobAgentBot
        bot = JobAgentBot(config, state)
    else:
        bot = ConsoleJobAgent(config, state)
    tasks = [scheduler_loop(config, state, profile, bot), run_cli(config, state, bot)]
    if discord_enabled:
        tasks.append(_run_discord(bot, config.DISCORD_BOT_TOKEN))
    try:
        await asyncio.gather(*tasks)
    finally:
        if discord_enabled and not bot.is_closed():
            await bot.close()


if __name__ == "__main__":
    asyncio.run(main())
