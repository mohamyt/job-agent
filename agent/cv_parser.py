"""
Parses CV.tex into a structured profile dict using Gemini API.
"""
import json
import re
from pathlib import Path

_profile_cache: dict | None = None


def parse_cv_local(tex_path: Path) -> dict:
    """Extract a conservative, local-only profile from the LaTeX CV."""
    tex = Path(tex_path).read_text(encoding="utf-8")
    stripped_comments = re.sub(r"(?<!\\)%[^\n]*", "", tex)

    def clean(value: str) -> str:
        value = re.sub(r"\\href\{([^}]+)\}\{([^}]+)\}", r"\2 (\1)", value)
        value = re.sub(r"\\url\{([^}]+)\}", r"\1", value)
        value = re.sub(r"\\(?:textbf|textit|emph|underline|small|large|Large|Huge|footnotesize)\b\s*", "", value)
        value = re.sub(r"\\(?:begin|end)\{[^}]+\}", " ", value)
        value = re.sub(r"\\(?:item|\\|&|%|_|#|\$)", " ", value)
        value = re.sub(r"\\[a-zA-Z@]+\*?(?:\[[^]]*\])?", " ", value)
        value = value.replace("{", " ").replace("}", " ")
        value = re.sub(r"\s+", " ", value)
        return value.strip(" ,;:-")

    section_matches = list(re.finditer(r"\\section\*?\{([^}]+)\}", stripped_comments))
    sections: dict[str, str] = {}
    for index, match in enumerate(section_matches):
        end = section_matches[index + 1].start() if index + 1 < len(section_matches) else len(stripped_comments)
        sections[clean(match.group(1)).casefold()] = stripped_comments[match.end():end]

    raw_links = re.findall(r"\\href\{([^}]+)\}\{([^}]+)\}", stripped_comments)
    email_match = re.search(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", stripped_comments, re.I)
    # Exclude reference contacts. Prefer the CV's own header/contact block;
    # the last \faPhone in a document often belongs to a referee, not the applicant.
    references = re.search(r"\\section\*?\{\s*references\s*\}", stripped_comments, re.I)
    candidate_contact = stripped_comments[:references.start()] if references else stripped_comments
    phone_match = re.search(r"\\href\{tel:([^}]+)\}", candidate_contact, re.I)
    if not phone_match:
        phone_match = re.search(
            r"\\faPhone\s*~?\s*([+()\d][+()\d\s./-]{6,}\d)",
            candidate_contact,
            re.I,
        )
    if not phone_match:
        # Some CV templates put the applicant's contact number inside a
        # location macro such as \cvloc rather than using a phone icon.
        contact_macro = re.search(
            r"\\newcommand\{\\cvloc\}\{([^}]+)\}", candidate_contact, re.I,
        )
        if contact_macro:
            phone_match = re.search(
                r"((?:\+|00)\s*\d[+()\d\s./-]{6,}\d)",
                contact_macro.group(1),
            )
    phone = re.sub(r"\s+", " ", phone_match.group(1)).strip() if phone_match else ""
    url_values = [target for target, _label in raw_links if target.startswith(("https://", "http://"))]
    linkedin = next((url for url in url_values if "linkedin.com" in url.casefold()), "")
    github = next((url for url in url_values if "github.com" in url.casefold()), "")
    bold_values = re.findall(r"\\textbf\{([^}]+)\}", stripped_comments)
    name = clean(bold_values[0]) if bold_values else ""
    all_plain = clean(stripped_comments)

    def lines_for(section_name: str) -> list[str]:
        raw = sections.get(section_name, "")
        values = []
        for item in re.split(r"\\item|\\\\|\n", raw):
            line = clean(item)
            if line and line.casefold() not in values:
                values.append(line)
        return values

    education = lines_for("education")
    experience = lines_for("experience")
    projects = lines_for("selected projects") or lines_for("projects")
    skills = lines_for("skills")
    languages = lines_for("languages")
    if not skills and "soft skills" in sections:
        skills = lines_for("soft skills")

    return {
        "name": name,
        "email": email_match.group(0) if email_match else "",
        "phone": phone,
        "location": "",
        "linkedin": linkedin,
        "github": github,
        "education": education,
        "experience": experience,
        "projects": projects,
        "skills": {"other": skills},
        "languages": languages,
        "cv_local_text": all_plain[:12000],
    }


def parse_cv(tex_path: Path, api_key: str, model: str) -> dict:
    global _profile_cache
    if _profile_cache is not None:
        return _profile_cache

    tex = tex_path.read_text(encoding="utf-8")

    prompt = (
        "Extract only facts explicitly written in this LaTeX CV and return ONLY valid JSON "
        "(no markdown fences, no commentary). Do not infer, extrapolate, or fill gaps. "
        "Use empty strings or empty arrays for information the CV does not state. "
        "Keep degree dates as written; do not infer that a degree is completed. "
        "Do not infer work authorization, availability, salary, relocation preferences, "
        "or language ability beyond the stated levels. Preserve skill proficiency labels.\n\n"
        "{\n"
        '  "name": "",\n'
        '  "email": "",\n'
        '  "phone": "",\n'
        '  "location": "",\n'
        '  "linkedin": "",\n'
        '  "github": "",\n'
        '  "education": [\n'
        '    {"degree": "", "institution": "", "period": "", "notes": ""}\n'
        "  ],\n"
        '  "experience": [\n'
        '    {"title": "", "company": "", "location": "", "period": "", "bullets": []}\n'
        "  ],\n"
        '  "projects": [\n'
        '    {"title": "", "context": "", "period": "", "description": ""}\n'
        "  ],\n"
        '  "skills": {"programming": [], "cad": [], "electronics": [], "machine_learning": [], "other": []},\n'
        '  "languages": [{"language": "", "level": ""}],\n'
        '  "interests": []\n'
        "}\n\n"
        f"LaTeX CV:\n{tex}"
    )

    from agent import llm
    raw = llm.call_text(prompt, api_key, model)
    raw = re.sub(r"^```[a-z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw)

    _profile_cache = json.loads(raw)
    # Keep explicit contact facts from the local CV parser when the external
    # model omits them. The CV is the source of truth for these fields.
    local_profile = parse_cv_local(tex_path)
    for field in ("email", "phone"):
        if not _profile_cache.get(field) and local_profile.get(field):
            _profile_cache[field] = local_profile[field]
    return _profile_cache
