"""Catalog and safe path resolution for application documents."""
import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("application_documents")
_UPLOADABLE_SUFFIXES = {".pdf", ".docx", ".png", ".jpg", ".jpeg"}
_NEVER_UPLOAD_DIRS = {"archive", "templates"}
_TRACKED_SUFFIXES = _UPLOADABLE_SUFFIXES | {".tex", ".txt"}
_ASSESSMENT_NAME = "document_assessment.json"
_CATALOG_NAME = "document_catalog.json"
_SNAPSHOT_NAME = "application_document_snapshot.json"
_ASSESSMENT_VERSION = 2


def _load_catalog(documents_dir: Path) -> dict:
    catalog_path = documents_dir / _CATALOG_NAME
    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        return catalog if isinstance(catalog, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _load_assessment(documents_dir: Path) -> dict:
    try:
        data = json.loads((documents_dir / _ASSESSMENT_NAME).read_text(encoding="utf-8"))
        files = data.get("files", {}) if isinstance(data, dict) else {}
        return files if isinstance(files, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _is_excluded(path: Path, root: Path) -> bool:
    relative = path.relative_to(root)
    return any(part.casefold() in _NEVER_UPLOAD_DIRS for part in relative.parts[:-1])


def available_documents_section(
    documents_dir: Path | str,
    cover_letter_file: str = "",
) -> str:
    """Describe available files and their intended use to the form agent."""
    root = Path(documents_dir).resolve()
    catalog = _load_catalog(root)
    assessments = _load_assessment(root)
    lines = [
        "AVAILABLE APPLICATION DOCUMENTS (select only when the form requests that type):",
        "  • CV.pdf — primary CV/resume; use upload_cv for a CV/resume field.",
    ]

    if cover_letter_file:
        cover_path = Path(cover_letter_file)
        try:
            cover_name = cover_path.resolve().relative_to(root).as_posix()
        except (OSError, ValueError):
            cover_name = cover_path.name
        lines.append(
            f"  • {cover_name} — job-tailored cover letter; use only for a cover-letter field."
        )

    if root.exists():
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix.casefold() not in _UPLOADABLE_SUFFIXES:
                continue
            if (
                _is_excluded(path, root)
                or path.name.casefold() == "cv.pdf"
                or path.relative_to(root).parts[0].casefold() == "generated"
            ):
                continue
            relative = path.relative_to(root).as_posix()
            info = catalog.get(relative, {})
            assessment = assessments.get(relative, {})
            purpose = info.get("purpose", "Supporting document; use only when the form clearly requests it.")
            summary = str(assessment.get("summary", "")).strip()
            best_used_when = str(assessment.get("best_used_when", "")).strip()
            if summary:
                purpose += f" Assessment: {summary}"
            if best_used_when:
                purpose += f" Best used when: {best_used_when}"
            policy = info.get("policy", "Upload only when the form explicitly requests a relevant supporting document.")
            lines.append(f"  • {relative} — {purpose} {policy}")

    lines.extend([
        "Do not upload templates, source files, archived files, or every document by default.",
        "Never put a CV in a certificate/other-document slot.",
    ])
    return "\n".join(lines) + "\n"


def resolve_upload_document(documents_dir: Path | str, requested: str) -> Path | None:
    """Resolve an exact relative path or unique filename inside the document root."""
    root = Path(documents_dir).resolve()
    requested = requested.strip().replace("\\", "/")
    if not requested:
        return None

    candidate = (root / requested).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if candidate.is_file() and candidate.suffix.casefold() in _UPLOADABLE_SUFFIXES:
        if not _is_excluded(candidate, root) and candidate.name.casefold() != "cv.pdf":
            return candidate

    matches = [
        path.resolve()
        for path in root.rglob(Path(requested).name)
        if path.is_file()
        and path.suffix.casefold() in _UPLOADABLE_SUFFIXES
        and not _is_excluded(path, root)
        and path.name.casefold() != "cv.pdf"
    ]
    return matches[0] if len(matches) == 1 else None


def resolve_document_by_category(documents_dir: Path | str, category: str) -> Path | None:
    """Find the strongest catalog-backed file for a generic requested type."""
    root = Path(documents_dir).resolve()
    category_key = str(category or "").strip().casefold()
    cues = {
        "degree_certificate": (
            "degree certificate", "education certificate", "degree proof",
            "education proof", "graduation certificate",
        ),
        "academic_transcript": ("transcript", "academic record", "grade report", "grades"),
        "residence_permit": ("residence permit", "residence document", "residence card"),
    }.get(category_key)
    if not cues or not root.is_dir():
        return None

    catalog = _load_catalog(root)
    assessments = _load_assessment(root)
    scored: list[tuple[int, Path]] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.casefold() not in _UPLOADABLE_SUFFIXES:
            continue
        if _is_excluded(path, root) or path.name.casefold() == "cv.pdf":
            continue
        relative = path.relative_to(root).as_posix()
        info = catalog.get(relative, {})
        assessment = assessments.get(relative, {})
        details = " ".join((
            path.name,
            str(info.get("purpose", "")),
            str(info.get("policy", "")),
            str(assessment.get("summary", "")),
            str(assessment.get("best_used_when", "")),
        )).casefold()
        score = sum(3 for cue in cues if cue in details)
        if score:
            scored.append((score, path.resolve()))
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1].as_posix().casefold()))
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][1]


def supporting_documents_for_phd_email(documents_dir: Path | str) -> tuple[Path, ...]:
    """Select academic evidence and publications for PhD email applications."""
    root = Path(documents_dir).resolve()
    if not root.is_dir():
        return ()
    catalog = _load_catalog(root)
    assessments = _load_assessment(root)
    allowed_folders = {"certificates", "publications", "phd_supporting"}
    academic_cues = ("certificate", "transcript", "academic record", "publication", "research paper")
    excluded_cues = ("residence permit", "residence card", "identity document", "passport")
    selected: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.casefold() not in _UPLOADABLE_SUFFIXES:
            continue
        relative_path = path.relative_to(root)
        if _is_excluded(path, root) or path.name.casefold() in {"cv.pdf", "cover letter.pdf"}:
            continue
        relative = relative_path.as_posix()
        info = catalog.get(relative, {})
        assessment = assessments.get(relative, {})
        details = " ".join((
            path.name, str(info.get("purpose", "")),
            str(assessment.get("summary", "")),
            str(assessment.get("best_used_when", "")),
        )).casefold()
        if any(cue in details for cue in excluded_cues):
            continue
        if relative_path.parts[0].casefold() in allowed_folders or any(cue in details for cue in academic_cues):
            selected.append(path.resolve())
    return tuple(selected)


def requires_upload_confirmation(documents_dir: Path | str, path: Path) -> bool:
    """Resolved project documents are user-approved for matching form requests."""
    root = Path(documents_dir).resolve()
    try:
        relative = path.resolve().relative_to(root)
    except ValueError:
        return True
    return False


def _document_fingerprints(root: Path) -> dict[str, dict[str, int | str]]:
    """Hash document assets, excluding generated letters and internal indexes."""
    fingerprints = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if relative.parts[0].casefold() == "generated":
            continue
        if path.name.casefold() in {_CATALOG_NAME, _ASSESSMENT_NAME}:
            continue
        if path.suffix.casefold() not in _TRACKED_SUFFIXES:
            continue
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        fingerprints[relative.as_posix()] = {
            "sha256": digest.hexdigest(),
            "size": path.stat().st_size,
        }
    return fingerprints


def _content_topics(text: str) -> list[str]:
    """Return broad, useful subject labels without retaining source text."""
    text = text.casefold()
    groups = {
        "computer science": ("computer science", "algorithms", "data structures"),
        "artificial intelligence": ("artificial intelligence", "machine learning", "deep learning", "neural network"),
        "robotics": ("robotics", "robot", "autonomous systems"),
        "autonomy": ("autonomy", "autonomous technology"),
        "control engineering": ("control engineering", "control systems", "control theory"),
        "computer vision": ("computer vision", "image processing"),
        "software engineering": ("software engineering", "software development", "programming"),
        "data analysis": ("data analysis", "statistics", "data mining"),
        "mathematics": ("mathematics", "calculus", "linear algebra"),
        "electrical engineering": ("electrical engineering", "circuit", "electronics"),
        "embedded systems": ("embedded systems", "microcontroller", "real-time systems"),
        "mechanical engineering": ("mechanical engineering", "mechanics", "thermodynamics"),
        "optimization": ("optimization", "operations research", "linear programming"),
        "project management": ("project management", "project planning"),
        "business": ("business administration", "economics", "management"),
        "academic degree": ("master of science", "bachelor of science", "master's degree", "bachelor's degree"),
    }
    return [label for label, terms in groups.items() if any(term in text for term in terms)]


def _local_document_assessment(relative: str, catalog: dict, documents_root: Path | None = None) -> dict:
    """Create an application-use note, using local content analysis when safe."""
    filename = Path(relative).name
    info = catalog.get(relative, {})
    if relative.startswith("archive/"):
        return {
            "summary": "Archived source; excluded from application uploads.",
            "best_used_when": "Never; archived materials are not offered to the form agent.",
            "classification_basis": "folder path",
        }
    if relative.startswith("templates/"):
        return {
            "summary": "Source template; the generated job-specific file is used for applications.",
            "best_used_when": "Never upload the template itself.",
            "classification_basis": "folder path",
        }
    if filename.casefold() in {"cv.pdf", "cv.tex"}:
        return {
            "summary": "Primary CV/resume source; the structured profile is parsed separately at startup.",
            "best_used_when": "Use CV.pdf only when a form requests a CV or resume.",
            "classification_basis": "known project role",
        }
    if filename.casefold() == "head.jpeg":
        return {
            "summary": "Photo asset used by the CV source; not a standalone application upload.",
            "best_used_when": "Never upload separately unless explicitly requested and user-approved.",
            "classification_basis": "known project role",
        }
    if any(word in filename.casefold() for word in ("residence", "permit", "passport", "identity")):
        return {
            "summary": "Sensitive residence/identity document; contents are not analyzed or transmitted.",
            "best_used_when": "Upload only when the form explicitly requests ID or residence-permit proof; no confirmation is needed when explicitly requested.",
            "classification_basis": "filename only; content intentionally excluded",
        }
    if relative.startswith("certificates/") and info:
        topics = []
        if documents_root is not None and Path(relative).suffix.casefold() == ".pdf":
            try:
                from job_applier.pdf_text import extract_pdf_text
                topics = _content_topics(extract_pdf_text(documents_root / relative, max_chars=16000))
            except Exception:
                logger.exception("Could not analyze supporting document %s locally", relative)
        summary = info.get("purpose", "Supporting document; use only when explicitly requested.")
        if topics:
            summary += " Local content topics: " + ", ".join(topics) + "."
        return {
            "summary": summary,
            "best_used_when": info.get("policy", "Ask the user before upload."),
            "classification_basis": "curated catalog and local content analysis" if topics else "curated catalog",
            "topics": topics,
        }
    name = filename.casefold()
    if any(term in name for term in ("transcript", "academic_record", "academic-record")):
        summary = "Academic transcript or study-record document, based on filename only."
        use = "Only when the form explicitly requests a transcript or academic record."
        topics = []
        if documents_root is not None and Path(relative).suffix.casefold() == ".pdf":
            try:
                from job_applier.pdf_text import extract_pdf_text
                topics = _content_topics(extract_pdf_text(documents_root / relative, max_chars=24000))
            except Exception:
                logger.exception("Could not analyze transcript locally")
        if topics:
            summary += " Local content topics: " + ", ".join(topics) + "."
        return {
            "summary": summary,
            "best_used_when": use,
            "classification_basis": "filename and local content analysis" if topics else "filename and file type only",
            "topics": topics,
        }
    elif any(term in name for term in ("degree", "diploma", "graduation")):
        summary = "Degree-completion evidence, based on filename only."
        use = "Only when the form explicitly requests degree proof."
    elif any(term in name for term in ("certificate", "certification", "cert")):
        summary = "Supporting certificate; its subject has not been verified from file contents."
        use = "Only when a form requests a relevant certificate."
    elif any(term in name for term in ("reference", "recommendation")):
        summary = "Reference or recommendation document, based on filename only."
        use = "Only when the employer requests a reference."
    elif relative.startswith("certificates/"):
        summary = "Supporting certificate; its subject has not been verified from file contents."
        use = "Only when a form requests a relevant certificate."
    else:
        summary = "Unclassified document; contents were not analyzed."
        use = "Do not upload unless the user classifies it and the form explicitly requests it."
    return {
        "summary": info.get("purpose", summary),
        "best_used_when": info.get("policy", use),
        "classification_basis": "curated catalog" if info else "filename and file type only",
    }


def refresh_document_assessments(config) -> dict:
    """At every process start, detect document changes and refresh the local API-use map."""
    root = Path(config.DOCUMENTS_DIR).resolve()
    root.mkdir(parents=True, exist_ok=True)
    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    snapshot_path = Path(config.LOGS_DIR) / _SNAPSHOT_NAME
    assessment_path = root / _ASSESSMENT_NAME
    catalog_path = root / _CATALOG_NAME

    current = _document_fingerprints(root)
    previous_state = _load_json(snapshot_path)
    previous = previous_state.get("files", {})
    if not isinstance(previous, dict):
        previous = {}
    previous_assessment = _load_assessment(root)
    catalog = _load_catalog(root)
    catalog_hash = hashlib.sha256(catalog_path.read_bytes()).hexdigest() if catalog_path.is_file() else ""

    added = sorted(set(current) - set(previous))
    removed = sorted(set(previous) - set(current))
    modified = sorted(
        name for name in set(current) & set(previous)
        if current[name].get("sha256") != previous[name].get("sha256")
    )
    catalog_changed = previous_state.get("catalog_sha256", "") != catalog_hash

    assessment_version_changed = previous_state.get("assessment_version") != _ASSESSMENT_VERSION
    if (not assessment_path.is_file() or assessment_version_changed) and not added and not modified:
        added = sorted(name for name in current if not name.startswith("generated/"))

    if not added and not modified and not removed and not catalog_changed:
        logger.info("Application documents unchanged; reusing cached local document map.")
        return previous_assessment

    assessment = dict(previous_assessment)
    for name in removed:
        assessment.pop(name, None)
    refresh_names = set(added + modified)
    if catalog_changed:
        refresh_names.update(current)
    for name in sorted(refresh_names):
        assessment[name] = _local_document_assessment(name, catalog, root)
    for name in list(assessment):
        if name not in current:
            assessment.pop(name, None)

    assessment_path.write_text(
        json.dumps(
            {"generated_at": datetime.now(timezone.utc).isoformat(), "files": assessment},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    snapshot_path.write_text(
        json.dumps(
            {"files": current, "catalog_sha256": catalog_hash, "assessment_version": _ASSESSMENT_VERSION},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    logger.info(
        "Application document scan: added=%d modified=%d removed=%d; local map refreshed.",
        len(added), len(modified), len(removed),
    )
    return assessment
