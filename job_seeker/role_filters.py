"""Shared candidate-preference gates for student-only job listings."""
from __future__ import annotations

import re


_STUDENT_PREFIX = re.compile(r"^(?:student(?:in)?|studierende[rn]?|studentische[rn]?)\b", re.I)
_THESIS_TITLE = re.compile(
    r"^(?:(?:master|bachelor)(?:'s)?\s+)?(?:thesis|dissertation)|"
    r"^(?:masterarbeit|bachelorarbeit|abschlussarbeit)\b",
    re.I,
)
_THESIS_POSITION = re.compile(
    r"\b(?:thesis|dissertation)\s+(?:position|project|placement|internship|student role)\b|"
    r"\b(?:master|bachelor)(?:'s)?\s+(?:thesis|dissertation)\s+(?:position|project|placement)\b|"
    r"\b(?:masterarbeit|bachelorarbeit|abschlussarbeit)\s+(?:stelle|position|projekt|praktikum)\b",
    re.I,
)
_DOCTORAL_ROLE = re.compile(r"\b(?:ph\.?d|doctoral|doktorand|promotion)\b", re.I)
_FREELANCE_ROLE = re.compile(
    r"\b(?:freelancer?|freelance|freiberufler(?:in)?|freiberuflich\w*|self[- ]employed)\b",
    re.I,
)
_TARGET_ROLE_SIGNAL = re.compile(
    r"\b(?:robot\w*|autonom\w*|automation|automatisierung|machine learning|\bml\b|"
    r"computer vision|slam|mechatron\w*|control systems?|embedded|software engineer|"
    r"softwareentwickler\w*|developer|perception|navigation|sensor fusion|artificial intelligence|\bai\b)\b",
    re.I,
)

# Only explicit country names are filtered. City-only or remote-only locations
# remain unknown, so the code does not guess work authorization from a city.
_FOREIGN_COUNTRY = re.compile(
    r"\b(?:netherlands|the netherlands|nederland|niederlande|holland|nl|"
    r"switzerland|schweiz|suisse|svizzera|ch|austria|österreich|osterreich|at|"
    r"france|frankreich|fr|belgium|belgien|be|luxembourg|lu|"
    r"united kingdom|great britain|england|scotland|wales|uk|ireland|eire|ie|"
    r"spain|españa|espana|es|italy|italia|it|denmark|danmark|dk|"
    r"sweden|sverige|se|norway|norge|no|finland|suomi|fi|poland|polska|pl|"
    r"czech(?:ia| republic)|česko|cz|portugal|pt|greece|ellada|gr|"
    r"romania|ro|hungary|magyarország|hu|slovakia|sk|slovenia|si|"
    r"croatia|hr|bulgaria|bg|estonia|ee|latvia|lv|lithuania|lt|"
    r"united states|usa|us|canada|ca|australia|au|new zealand|nz|"
    r"india|in|japan|jp|china|cn|singapore|sg|israel|il|turkey|türkiye|tr|"
    r"brazil|br|mexico|mx|south africa|za|united arab emirates|uae|ae)\b",
    re.I,
)
_OUTSIDE_AUTHORIZATION_REASON = re.compile(
    r"\b(?:outside|beyond|not covered by|not authorized under)\b.{0,100}"
    r"\b(?:work authorization|right to work|work permit)\b|"
    r"\b(?:work authorization|right to work|work permit)\b.{0,100}"
    r"\b(?:outside|does not cover|doesn't cover|only applies to|limited to)\b",
    re.I,
)


def is_outside_confirmed_work_country(location: str, authorized_country: str = "Germany") -> bool:
    """Return true only when a location explicitly names a foreign country.

    Germany-only authorization is confirmed. Unknown and city-only locations
    are left for review instead of being treated as foreign or authorized.
    """
    location = str(location or "").strip()
    if not location or str(authorized_country or "").casefold() != "germany":
        return False
    if re.search(r"\b(?:germany|deutschland|de)\b", location, re.I):
        return False
    # ISO codes such as IN, AT, IT and NO are also ordinary words. Scrapers
    # return German locations like "in Wuppertal"; a case-insensitive match
    # on "in" must not classify those as India. Require a standalone location
    # component for a two-letter code, while keeping full country names.
    for match in _FOREIGN_COUNTRY.finditer(location):
        country = match.group(0)
        if len(country) > 2:
            return True
        components = re.split(r"[,;/|()]", location)
        if any(part.strip().casefold() == country.casefold() for part in components):
            return True
    return False


def conflicts_with_confirmed_work_authorization(reasoning: str) -> bool:
    """Recognize an explicit scoring explanation that a job is outside authorization."""
    return bool(_OUTSIDE_AUTHORIZATION_REASON.search(str(reasoning or "")))


def is_unrequested_student_role(
    title: str,
    description: str = "",
    employment_type: str = "",
    requested_types=(),
) -> bool:
    """Reject student thesis placements and unrequested internships/student jobs."""
    title = str(title or "").strip()
    description = str(description or "")
    role_type = str(employment_type or "").strip().casefold()
    requested = {str(value).strip().casefold() for value in requested_types}

    if _STUDENT_PREFIX.search(title) and not _DOCTORAL_ROLE.search(title):
        return True
    if _THESIS_TITLE.search(title) or _THESIS_POSITION.search(f"{title}\n{description}"):
        return True
    if re.search(r"\b(werkstudent|working student|student assistant|student employee|student job)\b", title, re.I):
        if not requested.intersection({"werkstudent", "working student", "student employee", "student job"}):
            return True
    if role_type in {"werkstudent", "internship"}:
        aliases = {
            "werkstudent": {"werkstudent", "working student", "student employee"},
            "internship": {"internship", "intern", "praktikum"},
        }
        if not requested.intersection(aliases[role_type]):
            return True
    if re.search(r"\b(internship|intern|praktikum)\b", title, re.I):
        return not requested.intersection({"internship", "intern", "praktikum"})
    return False


def is_unrequested_freelance_role(
    title: str,
    description: str = "",
    requested_types=(),
) -> bool:
    """Reject explicitly freelance work unless the candidate requested it.

    Fixed-term employment contracts remain eligible when they fit the user's
    full-time or part-time preferences. This only filters freelance/self-employed
    arrangements, which are a distinct employment model.
    """
    requested = {str(value).strip().casefold() for value in requested_types}
    if requested.intersection({"freelance", "freelancer", "freiberuflich", "self-employed"}):
        return False
    return bool(_FREELANCE_ROLE.search(f"{title or ''}\n{description or ''}"))


def is_unsubstantiated_generic_role(title: str, description: str = "") -> bool:
    """Reject generic job titles when the listing supplies too little evidence.

    With less than 80 characters of description, the title itself must identify
    a technical area supported by the candidate profile. This prevents empty
    cards such as "Montierer" from receiving inflated AI match scores.
    """
    if len(str(description or "").strip()) >= 80:
        return False
    return not bool(_TARGET_ROLE_SIGNAL.search(str(title or "")))
