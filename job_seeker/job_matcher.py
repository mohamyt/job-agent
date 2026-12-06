"""
Scores a job listing against the candidate's CV profile using Gemini API.
Returns (score: float, reasoning: str, should_apply: bool).
"""
import json
import math
import re

from agent import llm
from integrations.matches_log import _extract_employment_type
from job_seeker.role_filters import (
    conflicts_with_confirmed_work_authorization,
    is_outside_confirmed_work_country,
    is_unrequested_freelance_role,
    is_unrequested_student_role,
    is_unsubstantiated_generic_role,
)


def score_job(
    job_title: str,
    company: str,
    description: str,
    profile: dict,
    threshold: float,
    api_key: str,
    model: str,
    job_location: str = "",
) -> tuple[float, str, bool]:
    role_type = _extract_employment_type(f"{job_title} {description}")
    if is_unrequested_student_role(
        job_title,
        description,
        role_type,
        profile.get("employment_types", []),
    ):
        return 0.0, "Skipped: student-only roles are outside the confirmed employment preferences.", False
    if is_unrequested_freelance_role(
        job_title, description, profile.get("employment_types", [])
    ):
        return 0.0, "Skipped: freelance work is outside the confirmed employment preferences.", False
    if is_unsubstantiated_generic_role(job_title, description):
        return 0.0, "Skipped: the listing lacks enough role detail to establish a match.", False
    if is_outside_confirmed_work_country(job_location, profile.get("work_authorization_country", "Germany")):
        return 0.0, "Skipped: the job location is outside the confirmed work-authorization country.", False

    # Send CV evidence plus the small set of preferences/status facts the user
    # explicitly confirmed. Contact details and unconfirmed fields stay excluded.
    cv_profile = {
        key: profile[key]
        for key in ("education", "experience", "projects", "skills", "languages")
        if profile.get(key)
    }
    confirmed_context = {
        key: profile[key]
        for key in (
            "education_completion", "employment_types", "work_authorization",
            "work_authorization_country", "relocation_preference", "salary_expectation",
            "professional_pytorch_experience_years", "largest_training_job_gpu_count",
        )
        if profile.get(key)
    }
    system = (
        "You are evaluating whether a job is a good match for a candidate.\n\n"
        "Use only the candidate facts provided below. Treat fields in confirmed_context as user-confirmed. "
        "Do not infer current enrollment, degree completion, work authorization, relocation preferences, "
        "employment preferences, or salary when the profile does not state them. Apply work authorization "
        "only to its stated country and conditions. Do not infer any start date or notice period. "
        "Compare each stated job requirement with the CV evidence, distinguish required "
        "from preferred qualifications, and identify unknowns as unknown. A job written "
        "in German does not by itself establish its working language.\n\n"
        "CANDIDATE PROFILE (JSON):\n"
        f"{json.dumps({'cv_evidence': cv_profile, 'confirmed_context': confirmed_context}, indent=2, ensure_ascii=False)}\n\n"
        "Return ONLY valid JSON (no markdown, no commentary):\n"
        "{{\n"
        '  "score": 0.0,\n'
        '  "reasoning": "one or two sentences",\n'
        '  "key_matches": ["skill or experience that matches"],\n'
        '  "key_gaps": ["important missing requirement"]\n'
        "}}\n\n"
        "score is 0.0–1.0 where 1.0 = perfect match. "
        "Consider required skills, degree level, stated location compatibility, and "
        "explicitly stated working-language requirements. Treat a clearly stated student-only "
        "or internship-only role as outside the candidate's stated employment preferences. "
        "Use the stated relocation preference for full-time roles only; do not assume ability "
        "to work in any language environment. If the job location is outside Germany, explain "
        "that the candidate's confirmed work authorization does not cover it and score the job 0.0."
    )
    # User message: only the per-job content — the small dynamic part.
    user = (
        f"JOB TITLE: {job_title}\n"
        f"COMPANY: {company}\n"
        f"JOB LOCATION: {job_location or 'Not stated'}\n"
        f"DESCRIPTION:\n{description[:3000]}"
    )

    raw = llm.call_text_system(system, user, api_key, model)
    raw = re.sub(r"^```[a-z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw)

    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        # A malformed model response must never become a match or abort a
        # platform's run. Keep it for manual visibility in logs as a rejection.
        return 0.0, "Scoring response was not valid JSON; rejected safely.", False
    if not isinstance(data, dict):
        return 0.0, "Scoring response was not an object; rejected safely.", False
    try:
        raw_score = data.get("score")
        if isinstance(raw_score, bool):
            raise ValueError("boolean is not a match score")
        score = float(raw_score)
        if not math.isfinite(score) or not 0.0 <= score <= 1.0:
            raise ValueError("score outside 0–1")
    except (TypeError, ValueError, OverflowError):
        return 0.0, "Scoring response contained an invalid score; rejected safely.", False
    reasoning = data.get("reasoning", "")
    if conflicts_with_confirmed_work_authorization(reasoning):
        return 0.0, reasoning or "The job is outside the confirmed work-authorization scope.", False
    return score, reasoning, score >= threshold
