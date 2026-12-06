import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).parent


class Config:
    # DeepSeek API
    DEEPSEEK_API_KEY: str = os.getenv("DEEPSEEK_API_KEY", "")
    AI_MODEL: str = "deepseek-chat"
    AIHAWK_FALLBACK_TIMEOUT_SECONDS: float = float(os.getenv("AIHAWK_FALLBACK_TIMEOUT_SECONDS", "1800"))
    APPLICATION_FORM_TIMEOUT_SECONDS: float = float(os.getenv("APPLICATION_FORM_TIMEOUT_SECONDS", "1800"))

    # Discord
    DISCORD_BOT_TOKEN: str = os.getenv("DISCORD_BOT_TOKEN", "")
    DISCORD_CHANNEL_ID: int = int(os.getenv("DISCORD_CHANNEL_ID", "0"))

    # LinkedIn
    LINKEDIN_EMAIL: str = os.getenv("LINKEDIN_EMAIL", "")
    LINKEDIN_PASSWORD: str = os.getenv("LINKEDIN_PASSWORD", "")

    # Optional: XING (also used by Kununu)
    XING_EMAIL: str = os.getenv("XING_EMAIL", "")
    XING_PASSWORD: str = os.getenv("XING_PASSWORD", "")

    # Optional: Glassdoor
    GLASSDOOR_EMAIL: str = os.getenv("GLASSDOOR_EMAIL", "")
    GLASSDOOR_PASSWORD: str = os.getenv("GLASSDOOR_PASSWORD", "")

    # Candidate materials live under one application-document root.
    DOCUMENTS_DIR = BASE_DIR / "application_documents"
    CV_TEX = DOCUMENTS_DIR / "CV.tex"
    CV_PDF = DOCUMENTS_DIR / "CV.pdf"
    COVER_LETTER_TEMPLATE = DOCUMENTS_DIR / "templates" / "cover_letter_template_revised.docx"
    PHD_COVER_LETTER_TEMPLATE = DOCUMENTS_DIR / "templates" / "cover_letter_phd_reference.docx"
    GENERATED_DOCUMENTS_DIR = DOCUMENTS_DIR / "generated" / "cover_letters"
    APPLIED_DIR = BASE_DIR / "applied"
    SESSIONS_DIR = BASE_DIR / "sessions"
    LOGS_DIR = BASE_DIR / "logs"
    SCREENSHOTS_DIR = BASE_DIR / "screenshots"

    # Search
    SEARCH_LOCATION: str = os.getenv("SEARCH_LOCATION", "Example City")
    SEARCH_KEYWORDS: list[str] = [
        k.strip()
        for k in os.getenv(
            "SEARCH_KEYWORDS",
            "software engineer,data scientist,machine learning engineer,project manager",
        ).split(",")
        if k.strip()
    ]
    MIN_MATCH_SCORE: float = float(os.getenv("MIN_MATCH_SCORE", "0.65"))
    SCRAPER_TIME_LIMIT_SECONDS: int = min(
        3600, max(30, int(os.getenv("SCRAPER_TIME_LIMIT_SECONDS", "120")))
    )
    SEARCH_SCHEDULE: list[str] = [
        t.strip()
        for t in os.getenv("SEARCH_SCHEDULE", "09:00").split(",")
        if t.strip()
    ]
    APPLY_SCHEDULE: list[str] = [
        t.strip()
        for t in os.getenv("APPLY_SCHEDULE", "").split(",")
        if t.strip()
    ]
    APPLY_DELAY_HOURS: float = float(os.getenv("APPLY_DELAY_HOURS", "24"))
    # Listings older than this age are stale and are excluded from automatic
    # application as well as the application-goal denominator.
    MAX_JOB_AGE_HOURS: float = float(os.getenv("MAX_JOB_AGE_HOURS", "144"))
    ALTER_CV_BEFORE_APPLY: bool = os.getenv("ALTER_CV_BEFORE_APPLY", "false").lower() in ("true", "1", "yes")
    ALTER_COVER_LETTER_BEFORE_APPLY: bool = os.getenv("ALTER_COVER_LETTER_BEFORE_APPLY", "true").lower() in ("true", "1", "yes")

    # Account creation
    DEFAULT_PASSWORD: str = os.getenv("DEFAULT_PASSWORD", "")
    APPLICATION_EMAIL: str = os.getenv("APPLICATION_EMAIL", "candidate+jobs@example.com")
    ACCOUNTS_LOG_FILE: Path = BASE_DIR / "logs" / "accounts.csv"

    MATCHES_CSV: Path = BASE_DIR / "logs" / "matches.csv"

    # Google Sheets (replaces matches.csv)
    GSHEET_ID: str = os.getenv("GSHEET_ID", "")
    GOOGLE_CREDENTIALS_FILE: str = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")

    # Gmail OAuth handles verification-mail reading and explicit email applications.
    EMAIL_ADDRESS: str = os.getenv("EMAIL_ADDRESS", "candidate@example.com").strip()
    EMAIL_PROVIDER: str = os.getenv("EMAIL_PROVIDER", "gmail_api").strip().lower()
    GMAIL_OAUTH_CREDENTIALS_FILE: Path = Path(os.getenv("GMAIL_OAUTH_CREDENTIALS_FILE", "gmail_oauth_client.json"))
    GMAIL_TOKEN_FILE: Path = Path(os.getenv("GMAIL_TOKEN_FILE", "data/gmail_token_cache.dpapi"))
    REGISTRATION_FALLBACK_EMAIL: str = os.getenv("REGISTRATION_FALLBACK_EMAIL", "candidate@example.com").strip()
    EMAIL_APP_PASSWORD: str = os.getenv("EMAIL_APP_PASSWORD", "")  # legacy IMAP/SMTP only; Gmail OAuth is preferred.
    OUTLOOK_SENDER_EMAIL: str = os.getenv("OUTLOOK_SENDER_EMAIL", "candidate@example.com").strip()
    OUTLOOK_CLIENT_ID: str = os.getenv("OUTLOOK_CLIENT_ID", "").strip()
    OUTLOOK_AUTHORITY: str = os.getenv("OUTLOOK_AUTHORITY", "https://login.microsoftonline.com/common").strip()
    # Explicitly enabled for Outlook. Sending still requires its delegated login.
    EMAIL_APPLICATIONS_ENABLED: bool = os.getenv("EMAIL_APPLICATIONS_ENABLED", "true").lower() in ("true", "1", "yes")
    # One-shot trial: auto-verify once, then flip to false automatically.
    # Re-enable manually in .env to try again.
    EMAIL_AUTO_VERIFY: bool = os.getenv("EMAIL_AUTO_VERIFY", "true").lower() in ("true", "1", "yes")

    def __init__(self):
        from integrations.application_settings import load_application_settings
        load_application_settings(self)

    # Browser
    HEADLESS: bool = False          # visible so you can watch it work
    BROWSER_EXECUTABLE_PATH: str = os.getenv(
        "BROWSER_EXECUTABLE_PATH",
        next((str(candidate) for candidate in (
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ) if candidate.is_file()), ""),
    )
    ACTION_DELAY_MIN: float = 1.5   # human-like pacing (seconds)
    ACTION_DELAY_MAX: float = 3.5

    def validate(self, require_discord: bool = True, require_linkedin: bool = True) -> list[str]:
        """Return missing settings for the selected runtime mode."""
        missing = []
        if not self.DEEPSEEK_API_KEY:
            missing.append("DEEPSEEK_API_KEY")
        if require_discord and not self.DISCORD_BOT_TOKEN:
            missing.append("DISCORD_BOT_TOKEN")
        if require_discord and not self.DISCORD_CHANNEL_ID:
            missing.append("DISCORD_CHANNEL_ID")
        if require_linkedin and not self.LINKEDIN_EMAIL:
            missing.append("LINKEDIN_EMAIL")
        if require_linkedin and not self.LINKEDIN_PASSWORD:
            missing.append("LINKEDIN_PASSWORD")
        return missing
