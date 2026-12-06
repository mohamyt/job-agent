"""Shared command handlers for live, runtime-adjustable settings."""

MIN_SCRAPER_TIME_LIMIT_SECONDS = 30
MAX_SCRAPER_TIME_LIMIT_SECONDS = 3600
DEFAULT_SCRAPER_TIME_LIMIT_SECONDS = 120


def set_scraper_time_limit(config, argument: str = "") -> str:
    """Show or change the active per-scraper search window."""
    argument = argument.strip()
    current = int(
        getattr(config, "SCRAPER_TIME_LIMIT_SECONDS", DEFAULT_SCRAPER_TIME_LIMIT_SECONDS)
    )
    if not argument:
        return (
            f"Current scraper time limit: {current} seconds. "
            f"Use !scraper_time <seconds> to set {MIN_SCRAPER_TIME_LIMIT_SECONDS}–"
            f"{MAX_SCRAPER_TIME_LIMIT_SECONDS} seconds."
        )

    try:
        seconds = int(argument)
    except ValueError:
        return "Usage: !scraper_time <seconds> (30–3600)."

    if not MIN_SCRAPER_TIME_LIMIT_SECONDS <= seconds <= MAX_SCRAPER_TIME_LIMIT_SECONDS:
        return "Choose a scraper time limit from 30 to 3600 seconds."

    from integrations.application_settings import _save_setting
    _save_setting("scraper_time_limit_seconds", seconds)
    config.SCRAPER_TIME_LIMIT_SECONDS = seconds
    return (
        f"✅ Scraper time limit set to {seconds} seconds. "
        "It applies when a scraper starts; an active scraper keeps its current timer."
    )
