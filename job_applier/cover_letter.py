"""Fill the user's DOCX cover-letter template with job-specific fields."""
import json
import logging
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from docx import Document

logger = logging.getLogger("cover_letter")
_BANNED_WORDS = {
    "can", "may", "just", "that", "very", "really", "literally", "actually",
    "certainly", "probably", "basically", "could", "maybe", "delve", "embark",
    "enlightening", "esteemed", "craft", "crafting", "imagine", "realm", "skyrocket",
    "unlock", "discover", "abyss", "revolutionize", "disruptive", "utilize", "utilizing",
    "tapestry", "illuminate", "unveil", "pivotal", "intricate",
    "elucidate", "hence", "furthermore", "however", "harness", "exciting",
    "groundbreaking", "remarkable", "it", "moreover", "boost", "skyrocketing",
    "powerful", "inquiries",
    "navigating", "landscape", "stark", "testament",
}
_BANNED_PHRASES = {"shed light", "game changer", "not alone", "in a world where", "dive deep", "cutting edge",
                   "remains to be seen", "glimpse into", "in summary", "in conclusion", "ever evolving",
                   "opened up"}


def _style_violations(text: str) -> list[str]:
    """Find every prohibited token/phrase and punctuation in final letter text."""
    normalized = text.casefold()
    violations = []
    if "—" in text:
        violations.append("em dash")
    for punctuation, name in ((";", "semicolon"), ("*", "asterisk"), ("#", "hashtag marker"), ("?", "question mark")):
        if punctuation in text:
            violations.append(name)
    for phrase in _BANNED_PHRASES:
        if phrase in normalized:
            violations.append(phrase)
    # Check single-word rules as whole words. Multiword rules are checked above.
    for word in _BANNED_WORDS:
        if re.search(rf"\b{re.escape(word)}\b", normalized):
            violations.append(word)
    return sorted(set(violations))


def _tailored_point(job_title: str, company: str, description: str,
                    profile: dict, api_key: str, model: str) -> str:
    """Choose one relevant fact from locally parsed CV experience or projects."""
    stop_words = {"about", "after", "also", "been", "from", "have", "into", "more", "over", "that", "their", "them", "then", "there", "this", "with", "work"}
    terms = {
        word for word in re.findall(r"[a-z][a-z0-9+#.-]{2,}", f"{job_title} {description}".casefold())
        if word not in stop_words
    }
    evidence: list[str] = []
    for section in ("projects", "experience"):
        values = profile.get(section) or []
        if isinstance(values, str):
            values = [values]
        for item in values if isinstance(values, (list, tuple)) else []:
            if isinstance(item, dict):
                parts = [
                    str(item.get(key) or "")
                    for key in ("title", "role", "name", "summary", "description", "highlights", "achievements", "details")
                ]
                text = " ".join(part for part in parts if part)
            else:
                text = str(item or "")
            for line in text.splitlines():
                candidate = re.sub(r"^\s*(?:[-*•]+\s*)", "", line).strip()
                if candidate and candidate not in evidence:
                    evidence.append(candidate)
    if not evidence:
        return ""
    ranked = sorted(
        evidence,
        key=lambda item: sum(1 for word in terms if word in item.casefold()),
        reverse=True,
    )
    selected = ranked[0].strip().rstrip(".;")
    return selected[:320].rstrip()


def _replace_paragraph(paragraph, old: str, new: str) -> bool:
    changed = False
    while True:
        runs = paragraph.runs
        full_text = "".join(run.text for run in runs)
        start = full_text.find(old)
        if start < 0:
            return changed
        end = start + len(old)
        spans = []
        cursor = 0
        for index, run in enumerate(runs):
            spans.append((cursor, cursor + len(run.text), index))
            cursor += len(run.text)
        first = next((span for span in spans if span[0] <= start < span[1]), None)
        last = next((span for span in spans if span[0] < end <= span[1]), None)
        if first is None or last is None:
            return changed
        first_start, _first_end, first_index = first
        last_start, _last_end, last_index = last
        if first_index == last_index:
            text = runs[first_index].text
            local_start = start - first_start
            runs[first_index].text = text[:local_start] + new + text[local_start + len(old):]
        else:
            first_text = runs[first_index].text
            last_text = runs[last_index].text
            runs[first_index].text = first_text[:start - first_start] + new
            for run_index in range(first_index + 1, last_index):
                runs[run_index].text = ""
            runs[last_index].text = last_text[end - last_start:]
        changed = True


def _plain_text(document) -> str:
    """Return the letter text once, including its header/signature but deduplicating section furniture."""
    paragraphs = list(document.paragraphs)
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                paragraphs.extend(cell.paragraphs)
    for section in document.sections:
        paragraphs.extend(section.header.paragraphs)
        paragraphs.extend(section.footer.paragraphs)
    lines = list(dict.fromkeys(p.text.strip() for p in paragraphs if p.text.strip()))
    return "\n".join(lines)


def _document_page_count(path: Path) -> int | None:
    """Ask Word to paginate the DOCX; return None when no local renderer exists."""
    if os.name != "nt":
        return None
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not powershell:
        return None
    script = r"""
$ErrorActionPreference = 'Stop'
$word = $null
$document = $null
try {
  $word = New-Object -ComObject Word.Application
  $word.Visible = $false
  $word.DisplayAlerts = 0
  $document = $word.Documents.Open($env:JOB_AGENT_DOCX, $false, $true)
  [Console]::Out.WriteLine($document.ComputeStatistics(2))
} finally {
  if ($document) { $document.Close(0) }
  if ($word) { $word.Quit() }
}
"""
    env = os.environ.copy()
    for key in tuple(env):
        if any(secret in key.upper() for secret in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")):
            env.pop(key, None)
    env["JOB_AGENT_DOCX"] = str(path.resolve())
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=90,
        env=env,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("Microsoft Word could not paginate the generated cover letter.")
    output_lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not output_lines or not output_lines[-1].isdigit():
        raise RuntimeError("Microsoft Word did not return a cover-letter page count.")
    return int(output_lines[-1])


def _export_pdf(path: Path) -> Path | None:
    """Export the validated DOCX letter as a PDF using the installed Word renderer."""
    if os.name != "nt":
        return None
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not powershell:
        return None
    pdf_path = path.with_suffix(".pdf")
    script = r"""
$ErrorActionPreference = 'Stop'
$word = $null
$document = $null
try {
  $word = New-Object -ComObject Word.Application
  $word.Visible = $false
  $word.DisplayAlerts = 0
  $document = $word.Documents.Open($env:JOB_AGENT_DOCX, $false, $true)
  $document.ExportAsFixedFormat($env:JOB_AGENT_PDF, 17)
} finally {
  if ($document) { $document.Close(0) }
  if ($word) { $word.Quit() }
}
"""
    env = os.environ.copy()
    for key in tuple(env):
        if any(secret in key.upper() for secret in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")):
            env.pop(key, None)
    env["JOB_AGENT_DOCX"] = str(path.resolve())
    env["JOB_AGENT_PDF"] = str(pdf_path.resolve())
    try:
        result = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=90,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.exception("Could not export the tailored cover letter as PDF")
        return None
    if result.returncode != 0 or not pdf_path.is_file() or pdf_path.stat().st_size == 0:
        logger.warning("Word did not produce a usable PDF copy of the tailored cover letter")
        pdf_path.unlink(missing_ok=True)
        return None
    return pdf_path


def _style_safe_identifier(value: str) -> str:
    """Keep job/company labels readable without forbidden styling punctuation."""
    text = str(value or "")
    text = text.replace("—", ",").replace(";", ",").replace("#", "")
    text = text.replace("*", "").replace("?", "")
    # Glassdoor scrapers sometimes append the review score to the company cell.
    text = re.sub(r"\s*\r?\n\s*\d{1,2}[,.]\d\s*$", "", text)
    text = re.sub(r"\s*,\s*", ", ", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def generate_cover_letter(
    job_title: str,
    company: str,
    job_description: str,
    profile: dict,
    template_path: Path,
    output_dir: Path,
    api_key: str = "",
    model: str = "",
) -> tuple[Path | None, str]:
    """Fill the retained DOCX template and return its path and plain text."""
    try:
        if not template_path.exists():
            logger.error("Cover letter template is missing: %s", template_path)
            return None, ""

        document = Document(str(template_path))
        letter_company = _style_safe_identifier(company)
        letter_title = _style_safe_identifier(job_title)
        company_replacements = {
            "[company]": letter_company,
            "[Company]": letter_company,
        }
        replacements = {
            "[hiring person name]": "Hiring Team",
            **company_replacements,
            "[position]": letter_title,
            "[role]": letter_title,
            "[date]": datetime.now().strftime("%m/%d/%Y"),
        }
        base_email = str(profile.get("email") or "").strip()
        application_email = str(profile.get("application_email") or "").strip()
        if base_email and application_email:
            replacements[base_email] = application_email
        tailored = _tailored_point(
            job_title, company, job_description, profile, api_key, model,
        )
        safe_company = re.sub(r"[^\w-]+", "_", company).strip("_")[:40] or "company"
        # Keep each generated application letter unique. A previously opened
        # Word document can lock the old deterministic filename and block a
        # later application run from writing its updated letter.
        date_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_title = re.sub(r"[^\w-]+", "_", job_title).strip("_")[:35] or "role"
        output_path = output_dir / f"cover_letter_{safe_company}_{safe_title}_{date_str}.docx"
        output_dir.mkdir(parents=True, exist_ok=True)

        for paragraph in document.paragraphs:
            if not letter_company:
                # A missing source-company field is common on public-sector
                # and anonymous listings. Remove only the company-specific
                # wording so the document never exposes empty placeholders.
                _replace_paragraph(
                    paragraph,
                    "[position] role at [company].",
                    "[position] role.",
                )
                _replace_paragraph(
                    paragraph,
                    "Relevant strengths for [Company]:",
                    "Relevant strengths:",
                )
                _replace_paragraph(
                    paragraph,
                    "Relevant evidence for [Company] as [role]:",
                    "Relevant evidence for the [role] role:",
                )
            for old, new in replacements.items():
                _replace_paragraph(paragraph, old, new)
            tailored_match = re.search(r"\[some\s+short\s+tailored list\]", paragraph.text)
            if tailored_match:
                if tailored:
                    _replace_paragraph(paragraph, tailored_match.group(0), tailored)
                else:
                    # Keep the template clean if no grounded tailoring can be produced.
                    paragraph._element.getparent().remove(paragraph._element)

        # The supplied template places the date in the header, which is a
        # separate document part from the body paragraphs.
        for section in document.sections:
            for part in (section.header, section.footer):
                for paragraph in part.paragraphs:
                    for old, new in replacements.items():
                        _replace_paragraph(paragraph, old, new)

        final_text = _plain_text(document)
        # Names and role labels can legitimately contain common words such as
        # "IT". Check the letter's prose independently, while the identifier
        # sanitizer above removes punctuation prohibited by the style guide.
        style_text = final_text
        for identifier in (letter_company, letter_title):
            if identifier:
                style_text = style_text.replace(identifier, " ")
        violations = _style_violations(style_text)
        if violations:
            logger.error(
                "Cover letter rejected because the locked template or inserted text violates style rules: %s",
                ", ".join(violations),
            )
            return None, ""
        document.save(str(output_path))
        try:
            page_count = _document_page_count(output_path)
        except Exception:
            output_path.unlink(missing_ok=True)
            raise
        if page_count != 1:
            logger.error("Cover letter rejected because its rendered page count is %s.", page_count)
            output_path.unlink(missing_ok=True)
            return None, ""
        # Keep the DOCX source and create a PDF sibling. Most ATS upload fields
        # accept PDF, while a smaller number accept DOCX only. The form adapter
        # chooses the sibling matching each field's declared file types.
        _export_pdf(output_path)
        return output_path, final_text
    except Exception:
        logger.exception("Template-based cover letter generation failed")
        return None, ""


def generate_phd_cover_letter(job_title: str, company: str, job_description: str,
                              profile: dict, template_path: Path, output_dir: Path,
                              *, keep_placeholders: bool = False, **kwargs) -> tuple[Path | None, str]:
    """Fill a local PhD letter template from the job and locally parsed profile."""
    try:
        document = Document(str(template_path))
        company_name = _style_safe_identifier(company) or "[institution]"
        role = _style_safe_identifier(job_title) or "[PhD position]"
        evidence = _tailored_point(job_title, company, job_description, profile, "", "")
        research_area = role
        location = _style_safe_identifier(str(kwargs.get("location") or ""))
        if evidence:
            motivation = f"Relevant experience from my CV includes: {evidence}. My interest is in research on {research_area}."
        else:
            motivation = f"I am interested in the research questions behind {research_area}."
        if keep_placeholders:
            company_name, role = "[institution]", "[PhD position]"
        if keep_placeholders:
            company_name, role = "[institution]", "[PhD position]"
            motivation = "My experience includes [relevant experience]. I am interested in research on [research area]."
        rewrite_map = Path(template_path).resolve().parent / "phd_template_replacements.json"
        try:
            rewrite_data = json.loads(rewrite_map.read_text(encoding="utf-8"))
            source_replacements = rewrite_data.get("replacements", [])
        except (OSError, ValueError):
            source_replacements = []
        for paragraph in document.paragraphs:
            for entry in source_replacements:
                if isinstance(entry, dict):
                    old, new = entry.get("from"), entry.get("to")
                elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                    old, new = entry
                else:
                    continue
                if isinstance(old, str) and isinstance(new, str):
                    _replace_paragraph(paragraph, old, new)
            replacements = {
                "[institution]": company_name,
                "[company]": company_name,
                "[position]": role,
                "[role]": role,
                "[PhD position]": role,
                "[research group]": company_name,
                "[research area]": role,
                "[motivation]": motivation,
                "[relevant experience]": evidence,
                "[hiring person name]": "Research Team",
            }
            base_email = str(profile.get("email") or "").strip()
            application_email = str(profile.get("application_email") or "").strip()
            if base_email and application_email:
                replacements[base_email] = application_email
            if location:
                replacements["[location]"] = location
            if not keep_placeholders:
                for old, new in replacements.items():
                    if new:
                        _replace_paragraph(paragraph, old, new)
            # Slightly tighter type and paragraph spacing preserves the full
            # personal account instead of cutting or summarizing it.
            for run in paragraph.runs:
                run.font.size = __import__('docx').shared.Pt(8.5)
            paragraph.paragraph_format.space_after = __import__('docx').shared.Pt(2)
            paragraph.paragraph_format.line_spacing = 1.0
        for section in document.sections:
            for part in (section.header, section.footer):
                for paragraph in part.paragraphs:
                    for run in paragraph.runs:
                        run.font.size = __import__('docx').shared.Pt(8.5)
        text = _plain_text(document)
        if not keep_placeholders and re.search(r"\[[^\]]+\]", text):
            raise RuntimeError("The PhD letter template has unresolved placeholders.")
        output_dir.mkdir(parents=True, exist_ok=True)
        safe_company = re.sub(r"[^\w-]+", "_", company_name).strip("_")[:35] or "institution_template"
        safe_title = re.sub(r"[^\w-]+", "_", role).strip("_")[:35] or "phd_position_template"
        output_path = output_dir / f"cover_letter_{safe_company}_{safe_title}_{datetime.now():%Y%m%d_%H%M%S}.docx"
        document.save(str(output_path))
        pages = _document_page_count(output_path)
        if pages != 1:
            output_path.unlink(missing_ok=True)
            raise RuntimeError(f"PhD cover letter must fit one page, rendered {pages} pages")
        _export_pdf(output_path)
        return output_path, text
    except Exception:
        logger.exception("Could not prepare the personalized PhD cover letter")
        return None, ""
