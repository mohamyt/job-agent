"""
CSV-based job application tracker.
Writes to logs/applications.csv — open it in Excel any time to review.
"""
import csv
from datetime import datetime
from pathlib import Path

HEADERS = [
    "Timestamp",
    "Platform",
    "Job Title",
    "Company",
    "Location",
    "URL",
    "Match Score",
    "Status",
    "Notes",
]

STATUS_APPLIED = "Applied"
STATUS_ALREADY_APPLIED = "Already Applied"
STATUS_SKIPPED = "Skipped"
STATUS_ERROR = "Error"
STATUS_MANUAL = "Needs Manual Apply"
STATUS_PENDING_ACTION = "Pending Action"


class SheetsManager:
    def __init__(self, config):
        self._path: Path = config.LOGS_DIR / "applications.csv"

    def setup(self) -> bool:
        self._path.parent.mkdir(exist_ok=True)
        if not self._path.exists():
            with open(self._path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(HEADERS)
        return True

    def log_job(
        self,
        platform: str,
        title: str,
        company: str,
        location: str,
        url: str,
        score: float,
        status: str,
        notes: str = "",
    ) -> None:
        with open(self._path, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([
                datetime.now().strftime("%Y-%m-%d %H:%M"),
                platform,
                title,
                company,
                location,
                url,
                f"{score:.2f}",
                status,
                notes,
            ])

    def update_status(self, url: str, status: str, notes: str = "") -> None:
        """Rewrite the CSV updating the row that matches the given URL."""
        if not self._path.exists():
            return
        rows = []
        with open(self._path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row["URL"] == url:
                    row["Status"] = status
                    if notes:
                        row["Notes"] = notes
                rows.append(row)
        with open(self._path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=HEADERS)
            writer.writeheader()
            writer.writerows(rows)

    def get_all_urls(self) -> set[str]:
        if not self._path.exists():
            return set()
        with open(self._path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            return {row["URL"] for row in reader if row.get("URL")}

    def get_all_applied_company_title(self) -> set[tuple[str, str]]:
        """Return (company_lower, title_lower) pairs for every Applied row."""
        if not self._path.exists():
            return set()
        with open(self._path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            return {
                (row["Company"].strip().lower(), row["Job Title"].strip().lower())
                for row in reader
                if row.get("Status") == STATUS_APPLIED
                and row.get("Company") and row.get("Job Title")
            }
