"""File-and-purpose scoped authorization for external application-form AI."""
import json
import os
from pathlib import Path

_AUTH_FILE = Path(__file__).resolve().parent.parent / "data" / "external_ai_authorization.json"


def _load() -> dict:
    try:
        data = json.loads(_AUTH_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def authorize_external_ai(files: list[str], purpose: str) -> None:
    canonical = sorted({item.strip().replace("\\", "/").lstrip("./") for item in files if item.strip()})
    _AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = _AUTH_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"files": canonical, "purpose": purpose.strip()}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, _AUTH_FILE)


def revoke_external_ai() -> None:
    try:
        _AUTH_FILE.unlink()
    except FileNotFoundError:
        pass


def application_forms_authorized() -> bool:
    data = _load()
    files = {str(value).casefold() for value in data.get("files", [])}
    purpose = str(data.get("purpose", "")).casefold()
    required = {
        "application_documents/cv.tex",
        "user_confirmed_profile.json",
        "application_documents/templates/cover_letter_template_revised.docx",
        "application_documents/document_catalog.json",
        "application_documents/document_assessment.json",
    }
    return (
        required.issubset(files)
        and "deepseek" in purpose
        and "job application" in purpose
        and "form" in purpose
    )


def authorization_summary() -> str:
    data = _load()
    if not data:
        return "No external application-form AI authorization is stored."
    return "External application-form AI authorization: files=" + ", ".join(data.get("files", [])) + "; purpose=" + str(data.get("purpose", ""))
