"""Shared persistence helpers for user-confirmed profile additions."""
import json
import logging
from pathlib import Path

logger = logging.getLogger("profile_settings")
_PROFILE_FILE = Path(__file__).resolve().parents[1] / "profile_extra.json"


def save_profile_extra(key: str, value) -> None:
    """Update one key in the local supplemental profile JSON."""
    try:
        try:
            data = json.loads(_PROFILE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        if key.startswith("_"):
            return
        if key == "additional_notes":
            notes = data.get("additional_notes", [])
            if not isinstance(notes, list):
                notes = []
            if value not in notes:
                notes.append(value)
            data[key] = notes
        else:
            data[key] = value
        _PROFILE_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except Exception as exc:
        logger.warning("Could not save supplemental profile value %s: %s", key, exc)
