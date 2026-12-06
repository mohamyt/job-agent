"""Persistent runtime settings for the automatic application cycle."""
import json
import math
import os
from pathlib import Path


_SETTINGS_FILE = Path(__file__).resolve().parent.parent / "data" / "application_settings.json"
_MIN_DELAY_HOURS = 0.0
_MAX_DELAY_HOURS = 720.0
_MIN_SCRAPER_TIME_SECONDS = 30
_MAX_SCRAPER_TIME_SECONDS = 3600


def load_application_settings(config) -> None:
    """Load local overrides while keeping the environment as the default."""
    try:
        data = json.loads(_SETTINGS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        hours = float(data.get("apply_delay_hours", config.APPLY_DELAY_HOURS))
        if math.isfinite(hours) and _MIN_DELAY_HOURS <= hours <= _MAX_DELAY_HOURS:
            config.APPLY_DELAY_HOURS = hours
        if isinstance(data.get("alter_cv"), bool):
            config.ALTER_CV_BEFORE_APPLY = data["alter_cv"]
        if isinstance(data.get("alter_cover_letter"), bool):
            config.ALTER_COVER_LETTER_BEFORE_APPLY = data["alter_cover_letter"]
        try:
            seconds = int(data.get("scraper_time_limit_seconds", config.SCRAPER_TIME_LIMIT_SECONDS))
            if _MIN_SCRAPER_TIME_SECONDS <= seconds <= _MAX_SCRAPER_TIME_SECONDS:
                config.SCRAPER_TIME_LIMIT_SECONDS = seconds
        except (TypeError, ValueError):
            pass
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass


def set_apply_delay(config, argument: str = "") -> str:
    """Show or persist the minimum age, in hours, for automatic applications."""
    if not argument.strip():
        return f"Automatic application delay: {config.APPLY_DELAY_HOURS:g} hours. Use !apply_delay <hours> to change it."
    try:
        hours = float(argument.strip())
    except ValueError:
        return "Usage: !apply_delay <hours> (0–720)."
    if not math.isfinite(hours) or not _MIN_DELAY_HOURS <= hours <= _MAX_DELAY_HOURS:
        return "Application delay must be between 0 and 720 hours."

    _save_setting("apply_delay_hours", hours)
    config.APPLY_DELAY_HOURS = hours
    return f"✅ Automatic application delay set to {hours:g} hours."


def set_document_alteration(config, document: str, argument: str = "") -> str:
    """Show, toggle, or explicitly set CV/cover-letter alteration."""
    mapping = {
        "cv": ("ALTER_CV_BEFORE_APPLY", "alter_cv"),
        "cover_letter": ("ALTER_COVER_LETTER_BEFORE_APPLY", "alter_cover_letter"),
    }
    if document not in mapping:
        return "Unknown document setting. Use cv or cover_letter."
    attribute, key = mapping[document]
    current = bool(getattr(config, attribute))
    if not argument.strip():
        value = not current
    else:
        normalized = argument.strip().casefold()
        if normalized in {"on", "true", "yes", "1"}:
            value = True
        elif normalized in {"off", "false", "no", "0"}:
            value = False
        else:
            return "Use on or off."
    _save_setting(key, value)
    setattr(config, attribute, value)
    name = "CV" if document == "cv" else "Cover-letter"
    return f"✅ {name} alteration {'ON' if value else 'OFF'}."


def _save_setting(key: str, value) -> None:
    try:
        data = json.loads(_SETTINGS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, json.JSONDecodeError):
        data = {}
    data[key] = value
    _SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp_path = _SETTINGS_FILE.with_suffix(".tmp")
    temp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(temp_path, _SETTINGS_FILE)
