"""Merge only candidate details explicitly confirmed by the user."""
import json
import re
from pathlib import Path

CONFIRMED_KEYS = {
    "education_completion",
    "visa_status",
    "employment_types",
    "salary_expectation",
    "work_authorization",
    "work_authorization_country",
    "work_authorization_notes",
    "relocation_preference",
    "robot_imitation_learning_years",
    "home_address",
    "street",
    "city",
    "zip_code",
    "country",
    "date_of_birth",
    "birthplace",
    "driver_license",
    "gender",
    "salutation",
    "house_number",
    "professional_pytorch_experience_years",
    "largest_training_job_gpu_count",
}


def apply_confirmed_profile(profile: dict, path: Path) -> dict:
    if not path.exists():
        return profile
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    profile.update({key: data[key] for key in CONFIRMED_KEYS if key in data})

    # CV parsing is instructed not to infer degree completion. Where the user
    # has explicitly confirmed completion, carry that fact into the education
    # entry itself so scoring prompts cannot keep treating the candidate as
    # currently enrolled.
    completions = data.get("education_completion", [])
    for completion in completions:
        if not isinstance(completion, dict):
            continue
        degree = str(completion.get("degree", "")).strip().casefold()
        if not degree:
            continue
        degree_terms = set(re.findall(r"[a-z]+", degree)) - {"msc", "m", "sc", "the", "of", "in"}
        for education in profile.get("education", []):
            parsed_degree = (
                str(education.get("degree", ""))
                if isinstance(education, dict) else str(education)
            ).strip().casefold()
            parsed_terms = set(re.findall(r"[a-z]+", parsed_degree)) - {"msc", "m", "sc", "the", "of", "in"}
            overlap = degree_terms & parsed_terms
            if isinstance(education, dict) and (degree in parsed_degree or parsed_degree in degree or len(overlap) >= 2):
                education["status"] = completion.get("status", "")
                education["completion_date"] = completion.get("completion_date", "")
    return profile
