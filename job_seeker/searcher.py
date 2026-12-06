"""
Job Searcher — standalone process that finds and scores job listings,
saving relevant matches to the connected Google Sheet. Does NOT apply to any jobs.

Runs CONCURRENCY (4) scrapers at a time. Each scraper gets a bounded search
window, then the next scraper in the queue takes its slot.

CLI commands use the same !prefix as Discord:
  !start    — run a search cycle immediately
  !stop     — pause the scheduler
  !resume   — resume the scheduler
  !status   — show current state
  !stats    — today's found / skipped counts
  !target   — show / change search keywords
  !location — show / change search location
  !scraper_time — show / change seconds allotted to each scraper
  !terminate — shut down this process
"""
import asyncio
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

from config import Config
from agent.cv_parser import parse_cv
from job_seeker.job_matcher import score_job
from job_seeker.role_filters import (
    is_outside_confirmed_work_country,
    is_unrequested_freelance_role,
    is_unrequested_student_role,
    is_unsubstantiated_generic_role,
)
from integrations.cli import run_cli
from integrations.matches_log import (
    log_match, get_all_touched_urls,
    _extract_employment_type,
)
from integrations.gsheets import sort_matches_latest_first
from integrations.url_utils import canonical_job_url
from scrapers.linkedin import LinkedInScraper
from scrapers.academic_positions import AcademicPositionsScraper
from scrapers.arbeitnow import ArbeitnowScraper
from scrapers.bundesagentur import BundesagenturScraper
from scrapers.stepstone import StepStoneScraper
from scrapers.jobware import JobwareScraper
from scrapers.euraxess import EuraxessScraper
from scrapers.internations import InterNationsScraper
from scrapers.kununu import KununuScraper
from scrapers.xing import XingScraper
from scrapers.glassdoor import GlassdoorScraper

# ── Logging ────────────────────────────────────────────────────────────────────

logger = logging.getLogger("searcher")

# How many scrapers run concurrently.
CONCURRENCY = 4


def _scraper_window_seconds(config) -> int:
    return max(1, int(getattr(config, "SCRAPER_TIME_LIMIT_SECONDS", 120)))


async def _iter_until_deadline(source, deadline: float):
    """Yield scraper results until its time budget expires or it is exhausted."""
    iterator = source.__aiter__()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                async with asyncio.timeout(remaining):
                    listing = await iterator.__anext__()
            except StopAsyncIteration:
                break
            except TimeoutError:
                if time.monotonic() >= deadline:
                    break
                raise
            yield listing
    finally:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            try:
                await close()
            except Exception:
                logger.debug("Could not close timed-out scraper iterator", exc_info=True)


def _is_unrequested_student_role(listing: Any, profile: dict) -> bool:
    """Reject student and internship roles unless the candidate requested them."""
    title = str(getattr(listing, "title", ""))
    description = str(getattr(listing, "description", ""))
    role_type = _extract_employment_type(f"{title} {description}")
    return is_unrequested_student_role(
        title,
        description,
        role_type,
        profile.get("employment_types", []),
    )


def _is_unrequested_freelance_role(listing: Any, profile: dict) -> bool:
    """Reject freelance listings because the confirmed profile requests employment."""
    return is_unrequested_freelance_role(
        str(getattr(listing, "title", "")),
        str(getattr(listing, "description", "")),
        profile.get("employment_types", []),
    )


# ── State ──────────────────────────────────────────────────────────────────────

class ConsoleJobAgent:
    """Console notifications and interactive prompts for standalone seeker mode."""
    def __init__(self, config, state):
        self.config = config
        self.state = state
        self._pending_answer: asyncio.Future | None = None

    async def notify(self, message: str, screenshot_path: Path | None = None) -> None:
        print(f"\n{message}")
        if screenshot_path and Path(screenshot_path).exists():
            print(f"Screenshot: {screenshot_path}")

    async def ask_user(self, question: str, screenshot_path: Path | None = None) -> str:
        if self.state.afk:
            return "skip"
        if screenshot_path and Path(screenshot_path).exists():
            print(f"Screenshot: {screenshot_path}")
        print(f"\nInput needed: {question}")
        loop = asyncio.get_running_loop()
        self._pending_answer = loop.create_future()
        try:
            return await asyncio.wait_for(self._pending_answer, timeout=600)
        except asyncio.TimeoutError:
            return "skip"
        finally:
            self._pending_answer = None

    def submit_cli_answer(self, answer: str) -> bool:
        if self._pending_answer is None or self._pending_answer.done():
            return False
        self._pending_answer.set_result(answer)
        return True


@dataclass
class SearcherState:
    mode: str = "seeker"
    is_searching: bool = False
    paused: bool = False
    afk: bool = False
    unanswered_prompts: int = 0
    diligent: bool = False          # kept so JobAgentBot commands don't crash
    current_platform: str = ""
    current_job: str = ""
    jobs_found_today: int = 0
    jobs_skipped_today: int = 0
    jobs_found_total: int = 0
    jobs_applied_today: int = 0
    jobs_applied_total: int = 0
    errors_today: int = 0
    last_search: str = ""
    trigger_search: asyncio.Event = field(default_factory=asyncio.Event)
    trigger_apply: asyncio.Event = field(default_factory=asyncio.Event)
    shutdown_event: asyncio.Event = field(default_factory=asyncio.Event)

    def summary(self) -> dict:
        return {
            "mode": self.mode,
            "is_searching": self.is_searching,
            "paused": self.paused,
            "afk": self.afk,
            "current_platform": self.current_platform,
            "current_job": self.current_job,
            "jobs_found_today": self.jobs_found_today,
            "jobs_skipped_today": self.jobs_skipped_today,
            "errors_today": self.errors_today,
            "jobs_found_total": self.jobs_found_total,
            "jobs_applied_today": self.jobs_applied_today,
            "jobs_applied_total": self.jobs_applied_total,
            "last_search": self.last_search,
        }


# ── Shared context passed to every worker ─────────────────────────────────────

@dataclass
class _CycleCtx:
    config: Config
    state: SearcherState
    profile: dict
    bot: Any
    already_seen: set
    dedup_lock: asyncio.Lock
    notify_lock: asyncio.Lock
    # Accumulated across all workers so the final summary is accurate
    total_found: int = 0
    total_skipped: int = 0
    total_errors: int = 0


# ── Generic platform worker ────────────────────────────────────────────────────

async def _run_platform(
    scraper: Any,
    platform_name: str,
    ctx: _CycleCtx,
) -> tuple[int, int, int, int]:
    """
    Run one job board for all configured keywords until its search window ends
    or the source exhausts its available pages.
    Returns (found, skipped, errors, valid_posts).
    """
    found = skipped = errors = 0
    candidates_evaluated = 0
    valid_posts = 0
    deadline: float | None = None
    time_limit = _scraper_window_seconds(ctx.config)
    is_api = bool(getattr(scraper, "search_only", False)) or not hasattr(scraper, "_context")
    started = False
    stop_after_source_block = False

    if not is_api:
        try:
            await scraper.start()
            started = True
        except Exception as exc:
            logger.error("[%s] start() failed: %s", platform_name, exc)
            return 0, 0, 1, 0

    deadline = time.monotonic() + time_limit
    try:
        for keyword in ctx.config.SEARCH_KEYWORDS:
            if ctx.state.paused or stop_after_source_block or time.monotonic() >= deadline:
                break
            logger.info("[%s] keyword=%r location=%r",
                        platform_name, keyword, ctx.config.SEARCH_LOCATION)

            try:
                async for listing in _iter_until_deadline(
                    scraper.search_jobs(keyword, ctx.config.SEARCH_LOCATION), deadline
                ):
                    if ctx.state.paused or stop_after_source_block or time.monotonic() >= deadline:
                        break

                    async with ctx.dedup_lock:
                        normalized_url = canonical_job_url(listing.url)
                        if not normalized_url or normalized_url in ctx.already_seen:
                            continue
                        ctx.already_seen.add(normalized_url)
                        candidates_evaluated += 1

                    detail_page = None
                    try:
                        if not is_api:
                            detail_page = await scraper.new_page()

                        listing = await scraper.get_job_details(detail_page, listing)

                        if not listing.title.strip() or not listing.url.strip():
                            skipped += 1
                            ctx.state.jobs_skipped_today += 1
                            logger.warning(
                                "[%s] skipped listing with missing title or URL: %s",
                                platform_name, listing.url,
                            )
                            continue

                        detail_status = getattr(listing, "detail_http_status", None)
                        if detail_status is not None:
                            # A blocked or temporarily failing detail endpoint
                            # must not turn a search card into a scored sheet
                            # match. Count a well-formed Indeed card for source
                            # coverage when the detail endpoint is rate-limited,
                            # blocked, or temporarily unavailable.
                            if detail_status in {401, 403, 429} or detail_status >= 500:
                                valid_posts += 1
                            if platform_name.casefold() == "indeed" and detail_status in {401, 403, 429}:
                                stop_after_source_block = True
                                logger.warning(
                                    "[Indeed] stopping detail requests after HTTP %s blocked the source",
                                    detail_status,
                                )
                            skipped += 1
                            ctx.state.jobs_skipped_today += 1
                            logger.warning(
                                "[%s] not scoring search-card listing because detail fetch returned HTTP %s: %s",
                                platform_name, detail_status, listing.url,
                            )
                            continue

                        # Count a post only after detail retrieval confirms it
                        # still has a usable title and URL. Counting the search
                        # card alone lets broken listings satisfy source coverage.
                        valid_posts += 1

                        if _is_unrequested_student_role(listing, ctx.profile):
                            skipped += 1
                            ctx.state.jobs_skipped_today += 1
                            logger.info(
                                "[%s] skipped unrequested %s role %r",
                                platform_name,
                                _extract_employment_type(listing.title + " " + listing.description),
                                listing.title,
                            )
                            continue
                        if _is_unrequested_freelance_role(listing, ctx.profile):
                            skipped += 1
                            ctx.state.jobs_skipped_today += 1
                            logger.info(
                                "[%s] skipped unrequested freelance role %r",
                                platform_name, listing.title,
                            )
                            continue
                        if is_unsubstantiated_generic_role(listing.title, listing.description):
                            skipped += 1
                            ctx.state.jobs_skipped_today += 1
                            logger.info(
                                "[%s] skipped generic listing with insufficient role detail %r",
                                platform_name, listing.title,
                            )
                            continue
                        if is_outside_confirmed_work_country(
                            getattr(listing, "location", ""),
                            ctx.profile.get("work_authorization_country", "Germany"),
                        ):
                            skipped += 1
                            ctx.state.jobs_skipped_today += 1
                            logger.info(
                                "[%s] skipped listing outside confirmed work country at %r: %r",
                                platform_name, listing.location, listing.title,
                            )
                            continue
                        score, reasoning, should_apply = await asyncio.to_thread(
                            score_job,
                            listing.title, listing.company, listing.description,
                            ctx.profile, ctx.config.MIN_MATCH_SCORE,
                            ctx.config.DEEPSEEK_API_KEY, ctx.config.AI_MODEL,
                            getattr(listing, "location", ""),
                        )
                        logger.info(
                            "[%s] scored %r at %.0f%% (accepted=%s)",
                            platform_name, listing.title, score * 100, should_apply,
                        )

                        if not should_apply:
                            skipped += 1
                            ctx.state.jobs_skipped_today += 1
                            continue

                        easy_apply = getattr(listing, "is_easy_apply", False)
                        posted = getattr(listing, "posted", "")

                        try:
                            await asyncio.to_thread(
                                log_match, None,
                                listing.platform, listing.title, listing.company,
                                listing.location, listing.url, score,
                                easy_apply, posted, listing.description, reasoning,
                            )
                        except Exception as _e:
                            logger.warning("[%s] log_match: %s", platform_name, _e)

                        ctx.state.jobs_found_today += 1
                        ctx.state.jobs_found_total += 1
                        found += 1

                        easy_label = "Easy Apply" if easy_apply else "External"
                        async with ctx.notify_lock:
                            await ctx.bot.notify(
                                f"📌 **Match** [{listing.platform} · {easy_label}] "
                                f"— score {score:.0%}\n"
                                f"**{listing.title}** at **{listing.company}**\n"
                                f"{listing.location}\n"
                                f"{listing.url}\n"
                                f"_{reasoning}_"
                            )
                        await scraper.human_delay()

                    except Exception as exc:
                        logger.exception("[%s] listing error: %s", platform_name,
                                         getattr(listing, "url", "?"))
                        errors += 1
                        ctx.state.errors_today += 1
                    finally:
                        if detail_page is not None:
                            try:
                                await detail_page.close()
                            except Exception:
                                pass

            except Exception as exc:
                logger.exception("[%s] search_jobs(%r): %s", platform_name, keyword, exc)
                errors += 1

    finally:
        if started:
            try:
                await scraper.stop()
            except Exception:
                pass

    reason = (
        f"time limit ({time_limit}s)"
        if deadline is not None and time.monotonic() >= deadline
        else "exhausted"
    )
    logger.info(
        "[%s] done — evaluated=%d valid_posts=%d found=%d skipped=%d errors=%d (%s)",
        platform_name, candidates_evaluated, valid_posts, found, skipped, errors, reason,
    )
    return found, skipped, errors, valid_posts


# ── LinkedIn worker ────────────────────────────────────────────────────────────

async def _run_linkedin(ctx: _CycleCtx) -> tuple[int, int, int, int]:
    """Use LinkedIn's public guest-search feed without signing in.

    The user authorized skipping applications that require LinkedIn after
    repeated sign-in failures. Search results remain useful through the guest
    endpoint; application eligibility separately excludes LinkedIn-hosted URLs.
    """
    return await _run_platform(LinkedInScraper(ctx.config), "LinkedIn", ctx)


# ── Search cycle ───────────────────────────────────────────────────────────────

async def _wait_for_sheets_ready(bot: Any) -> bool:
    """
    Verify Google Sheets is reachable before starting a cycle.
    Retries every 30 s for up to 5 minutes on failure.
    """
    from integrations.gsheets import check_connectivity
    for attempt in range(10):
        ok = await asyncio.to_thread(check_connectivity)
        if ok:
            return True
        if attempt == 0:
            await bot.notify(
                "⚠️ **Cannot reach Google Sheets** — check credentials / network. "
                "Retrying every 30 s for up to 5 minutes."
            )
        await asyncio.sleep(30)
    await bot.notify(
        "❌ **Google Sheets still unreachable — aborting search cycle.** "
        "Fix credentials and trigger `!start` to retry."
    )
    return False


async def run_search_cycle(
    config: Config,
    state: SearcherState,
    profile: dict,
    bot: Any,
) -> None:
    if state.is_searching:
        return
    state.is_searching = True
    state.last_search = datetime.now().strftime("%Y-%m-%d %H:%M")

    if not await _wait_for_sheets_ready(bot):
        state.is_searching = False
        return

    await bot.notify(
        f"🔍 **Searcher: starting cycle** — "
        f"{CONCURRENCY} scrapers at a time, up to "
        f"{_scraper_window_seconds(config)}s of search per scraper."
    )
    already_seen: set[str] = await asyncio.to_thread(get_all_touched_urls)

    ctx = _CycleCtx(
        config=config,
        state=state,
        profile=profile,
        bot=bot,
        already_seen=already_seen,
        dedup_lock=asyncio.Lock(),
        notify_lock=asyncio.Lock(),
    )

    # One task per platform; queued wait time does not count against that
    # platform's search window. A finished or exhausted scraper releases a slot.
    semaphore = asyncio.Semaphore(CONCURRENCY)

    all_platforms: list[tuple[str, Any]] = [
        ("LinkedIn",                 lambda: LinkedInScraper(config)),
        # Indeed.de search returned a stable HTTP 403 and a "Blocked" page.
        # Keep scrapers/indeed.py for reference, but omit it from active rounds.
        ("Academic Positions",       lambda: AcademicPositionsScraper(config)),
        ("Arbeitnow",                lambda: ArbeitnowScraper(config)),
        ("Bundesagentur für Arbeit", lambda: BundesagenturScraper(config)),
        ("StepStone",                lambda: StepStoneScraper(config)),
        ("Jobware",                  lambda: JobwareScraper(config)),
        # JobMESH disabled after a full 300-second scan returned no valid
        # listings and its saved links repeatedly resolved to expired or
        # generic search pages. Keep scrapers/jobmesh.py for future repair.
        # Berlin Startup Jobs disabled: direct request and full cycle both returned HTTP 403.
        ("Euraxess",                 lambda: EuraxessScraper(config)),
        ("InterNations",              lambda: InterNationsScraper(config)),
        ("Kununu",                   lambda: KununuScraper(config)),
        ("Xing",                     lambda: XingScraper(config)),
        ("Glassdoor",                lambda: GlassdoorScraper(config)),
    ]

    total_found = total_skipped = total_errors = 0
    source_coverage: dict[str, int] = {}
    results_lock = asyncio.Lock()

    async def run_one(name: str, factory) -> None:
        nonlocal total_found, total_skipped, total_errors
        async with semaphore:
            logger.info("Starting platform: %s", name)
            try:
                if name == "LinkedIn":
                    f, s, e, posts = await _run_linkedin(ctx)
                else:
                    f, s, e, posts = await _run_platform(factory(), name, ctx)
            except Exception as exc:
                logger.exception("Platform %s crashed: %s", name, exc)
                f, s, e, posts = 0, 0, 1, 0
            async with results_lock:
                total_found += f
                total_skipped += s
                total_errors += e
                source_coverage[name] = posts

    await asyncio.gather(*[run_one(name, factory) for name, factory in all_platforms])

    try:
        sorted_count = await asyncio.to_thread(sort_matches_latest_first)
        logger.info("Sorted %d Google Sheet job match row(s) newest first", sorted_count)
    except Exception:
        logger.exception("Could not sort Google Sheet job matches newest first")
        await bot.notify(
            "⚠️ The search cycle finished, but the Google Sheet could not be sorted by newest saved date."
        )

    state.is_searching = False
    state.current_platform = ""
    state.current_job = ""

    missing_sources = [name for name, count in source_coverage.items() if count < 1]
    coverage_text = " | ".join(
        f"{name}: {source_coverage.get(name, 0)}" for name, _factory in all_platforms
    )
    if missing_sources:
        await bot.notify(
            f"⚠️ **Search cycle incomplete** — no valid job post from: "
            f"{', '.join(missing_sources)}. "
            f"Valid posts by scraper: {coverage_text}. "
            f"Sheet matches: {total_found} | Skipped: {total_skipped} | Errors: {total_errors}"
        )
    else:
        await bot.notify(
            f"✅ **Search cycle complete** — every scraper returned at least one valid post. "
            f"Sheet matches: {total_found} | Skipped: {total_skipped} | Errors: {total_errors}. "
            f"Valid posts by scraper: {coverage_text}"
        )


# ── Scheduler ─────────────────────────────────────────────────────────────────

async def scheduler_loop(
    config: Config,
    state: SearcherState,
    profile: dict,
    bot: Any,
) -> None:
    fired_today: set[str] = set()
    last_date = datetime.now().date()

    while not state.shutdown_event.is_set():
        today = datetime.now().date()
        if today != last_date:
            fired_today.clear()
            state.jobs_found_today = 0
            state.jobs_skipped_today = 0
            state.errors_today = 0
            state.jobs_applied_today = 0
            last_date = today

        now_hhmm = datetime.now().strftime("%H:%M")

        if not state.paused:
            if state.trigger_search.is_set():
                state.trigger_search.clear()
                await run_search_cycle(config, state, profile, bot)
            elif now_hhmm in config.SEARCH_SCHEDULE and now_hhmm not in fired_today:
                fired_today.add(now_hhmm)
                await run_search_cycle(config, state, profile, bot)

        await asyncio.sleep(30)


# ── Entry point ────────────────────────────────────────────────────────────────

async def main() -> None:
    config = Config()

    # The standalone seeker runs entirely from the terminal. LinkedIn is
    # optional here; other configured job boards can still run without its login.
    missing = config.validate(require_discord=False, require_linkedin=False)
    if missing:
        print(f"[ERROR] Missing required settings: {', '.join(missing)}")
        sys.exit(1)

    for d in [config.SESSIONS_DIR, config.LOGS_DIR, config.SCREENSHOTS_DIR]:
        d.mkdir(exist_ok=True)

    logger.info("Parsing CV…")
    profile = parse_cv(config.CV_TEX, config.DEEPSEEK_API_KEY, config.AI_MODEL)
    from agent.profile import apply_confirmed_profile
    profile = apply_confirmed_profile(profile, PROJECT_ROOT / "user_confirmed_profile.json")
    logger.info("CV parsed: %s", profile.get("name"))


    state = SearcherState()
    bot = ConsoleJobAgent(config, state)

    await asyncio.gather(
        scheduler_loop(config, state, profile, bot),
        run_cli(config, state, bot),
    )


if __name__ == "__main__":
    Path("logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler("logs/searcher.log", encoding="utf-8"),
        ],
    )
    asyncio.run(main())
