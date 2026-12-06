# Job Agent

Job Agent has two workflows that share candidate data, one Google Sheet, the same command interface, and (when configured) one Discord bot:

- **Job Seeker** searches supported job boards, filters and scores listings against the current CV and confirmed profile, then appends qualifying results to Google Sheets.
- **Job Applier** reads that same sheet, applies to eligible jobs after the configured age delay, and updates checkbox fields only after a site confirms submission. It can also mark rows for a user action, such as a required account or verification step.

The root controller runs both workflows, the scheduler, CLI, and Discord connection together. Run one bot-enabled process at a time because the processes share the same Discord bot token and sheet.

## Contents

- [Requirements](#requirements)
- [Installation](#installation)
- [Active Job Seeker sources](#active-job-seeker-sources)
- [Credentials and services](#credentials-and-services)
- [Candidate documents and AI authorization](#candidate-documents-and-ai-authorization)
- [Google Sheet layout](#google-sheet-layout)
- [Run the project](#run-the-project)
- [Commands](#commands)
- [How eligibility and progress work](#how-eligibility-and-progress-work)
- [Tests](#tests)
- [Architecture and supported application engines](#architecture-and-supported-application-engines)
- [Privacy and troubleshooting](#privacy-and-troubleshooting)

## Requirements

- Windows 10 or 11.
- Python 3.11. Install dependencies from `requirements.txt`.
- Chromium installed for Playwright: `python -m playwright install chromium`.
- A Google Sheet and Google API credentials.
- A DeepSeek API key for job scoring. Application form assistance also requires the separate, explicit file-and-purpose authorization described below.
- A Discord bot token and channel ID if Discord commands and notifications are wanted. The CLI works without Discord.
- An installed Chrome or Edge browser for visible application sessions. The application engines use Playwright and open the browser visibly.

## Installation

Open PowerShell in the project root. The Windows launchers use the project virtual environment when present, then a bundled interpreter, then `python` from PATH. On a fresh Windows install, create a standard Python 3.11 virtual environment:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium
```

On the original workstation, the root launcher uses the project-managed interpreter. Its dependency installation command is:

```powershell
.\.tools\cpython311\python.exe -m pip install -r requirements.txt
.\.tools\cpython311\python.exe -m playwright install chromium
```

Copy `.env.example` to `.env` and fill in the needed values. Keep `.env`, API keys, Google credentials, tokens, candidate documents, browser sessions, and generated application files private. They are excluded from Git where appropriate. Do not commit secrets or personal documents.

### Active Job Seeker sources

The scheduled search cycle currently runs these 11 adapters: LinkedIn, Academic Positions, Arbeitnow, Bundesagentur für Arbeit, StepStone, Jobware, Euraxess, InterNations, Kununu, XING, and Glassdoor. A complete cycle requires each active adapter to return at least one valid listing. This source-coverage check is separate from the number of listings that pass scoring and are written to the Sheet.

Only adapters registered in `job_seeker/searcher.py` run. `Indeed` and `Berlin Startup Jobs` are disabled after repeatable HTTP 403 blocks. `JobMESH` is disabled after a full search window returned no valid listings and its links repeatedly resolved to expired or generic pages. The adapter remains in `scrapers/` for reference. Other scraper modules left in that directory are not necessarily active; check the registration list before assuming a module participates in scheduled runs.

To run a source manually or add a new source, implement its adapter under `scrapers/` and register it in `job_seeker/searcher.py`. The cycle report shows valid listings returned by each source, matches appended to Sheets, skipped listings, and errors. Valid-post coverage does not mean the source produced a high-scoring match.

## Credentials and services

### DeepSeek

Create an API key in the DeepSeek platform and set:

```dotenv
DEEPSEEK_API_KEY=your_key
```

The seeker sends job information and candidate profile material to DeepSeek for match scoring. DeepSeek scoring authorization does not by itself authorize sending application materials or form data for another purpose. Application form AI is disabled until the exact file-and-purpose scope is saved with `!authorize_external`.

### Discord

Create a Discord application and bot, enable the Message Content intent, invite the bot to your server, and grant it permission to read and send messages in the configured channel. `Manage Messages` is also needed if you want to add a site credential through Discord, because the bot deletes the command message before it stores the password. Configure:

```dotenv
DISCORD_BOT_TOKEN=your_bot_token
DISCORD_CHANNEL_ID=your_channel_id
```

A missing or disconnected Discord configuration does not prevent CLI use. The controller logs a connection error and keeps the CLI available. Keep the controller process running to receive Discord commands and notifications.

### Google Sheets

In Google Cloud Console, create a project and enable the Google Sheets API and Google Drive API. Create either:

- **OAuth desktop credentials:** set `AUTH_MODE=oauth`, set `GOOGLE_CREDENTIALS_FILE` to the downloaded client-secret JSON path, and complete the browser consent on the first run. The OAuth token is cached locally in `token.json` by default.
- **Service account credentials:** set `AUTH_MODE=service_account`, set `GOOGLE_CREDENTIALS_FILE` to the service-account JSON path, and share the target Sheet with the service-account email as an Editor.

Set the Sheet ID from its URL in `GSHEET_ID`. The ID is the portion between `/d/` and the next slash. Optional `GOOGLE_TOKEN_FILE` sets a non-default OAuth token path.

```dotenv
GSHEET_ID=spreadsheet_id
AUTH_MODE=service_account
GOOGLE_CREDENTIALS_FILE=google_credentials.json
```

The service account or OAuth user needs edit access because the agent appends rows, updates checkbox state and writes outcomes. At startup, the project prepares the expected headers, applies checkbox validation to the first four columns, and repairs/migrates an older compatible layout. It uses the first worksheet in the spreadsheet.

The checked-in `.env.example` uses service-account authentication. To use OAuth instead, set `AUTH_MODE=oauth` and point `GOOGLE_CREDENTIALS_FILE` at the downloaded Desktop OAuth client JSON. The first startup opens Google's consent page; the token is cached locally and should not be committed.

### Job-site credentials

The applier stores reusable site logins in a Windows DPAPI-encrypted local vault under `data/`. Credentials stay on this computer and are not sent to DeepSeek. Add, list, or remove them with `!credential` commands. A credential is matched to the site host and can also cover its subdomains according to the domain-matching logic.

On Discord, `!credential add <domain> <email> <password>` is deleted before storage. If the bot cannot delete the message, it refuses to save the credentials; grant `Manage Messages` and retry. On the CLI, enter `!credential add <domain> <email>` and type the password at the hidden prompt. Do not put a password directly in shell history. Adding a credential retries eligible applications. The applier creates accounts on recognized registration forms, saves generated credentials in the encrypted vault, and reports verification or unsupported account gates with the job URL. The `pending action` and `reject_failure` checkbox columns stay false and are ignored by the applier.

The credential vault is preferred for job-site logins. Optional environment variables are also available for platform integrations: `LINKEDIN_EMAIL` and `LINKEDIN_PASSWORD`, `XING_EMAIL` and `XING_PASSWORD`, and `GLASSDOOR_EMAIL` and `GLASSDOOR_PASSWORD`. Keep these only in the ignored local `.env`. LinkedIn-hosted application flows use the saved LinkedIn account locally and keep its password out of DeepSeek prompts. LinkedIn remains disallowed as a social-login provider on other employer sites.

### Email applications and verification

Gmail OAuth handles verification inbox access and explicit email applications. In Google Cloud Console, enable Gmail API and create an OAuth client ID of type Desktop app. Add the Gmail account configured in `EMAIL_ADDRESS` as a test user if the consent screen is in testing. Save the downloaded client JSON as `gmail_oauth_client.json` in the project root (or set `GMAIL_OAUTH_CREDENTIALS_FILE`), then run `!email connect` in Discord/CLI or `.tools\cpython311\python.exe job_applier\gmail_auth.py` and authorize that account. Use `!email status` to check the connection. The project requests only Gmail read and send access, and keeps a separate DPAPI-encrypted token under `data/`. It searches application and verification messages locally. It never sends passwords or one-time codes to DeepSeek. Outlook is not needed when `EMAIL_PROVIDER=gmail_api` (the default).

The applier sends only when the posting explicitly requests an email application and exactly one recipient is identified. Gmail sends from the mailbox configured in `EMAIL_ADDRESS`, uses `APPLICATION_EMAIL` as Reply-To, and attaches the current CV and job-specific letter generated from the approved DOCX template. New site accounts use `REGISTRATION_FALLBACK_EMAIL`; application contact fields use `APPLICATION_EMAIL`. The accepted registration address is saved with the site's credentials. Set both email variables in `.env` to your own accounts. Email wording follows `job_applier/COVER_LETTER_STYLE.md` in a warmer, friendly tone.

Microsoft Graph sending is also available by setting `EMAIL_PROVIDER=outlook`, configuring `OUTLOOK_CLIENT_ID`, and authorizing the account with `.tools\cpython311\python.exe job_applier\outlook_auth.py`. The app registration must allow delegated `Mail.Send`. The Outlook account must match `OUTLOOK_SENDER_EMAIL`. Gmail remains the provider for verification-mail reading; Outlook is an optional sending route.

## Candidate documents and AI authorization

All application materials belong under `application_documents/`. The project uses the current CV files and the approved cover-letter template in that folder. Supporting certificates and the residence permit are available to the applier only for matching form requests. The residence permit is only uploaded when a form explicitly asks for ID. A transcript or certificate is only uploaded when that document type is explicitly requested. The agent does not upload every file by default.

At each startup, the applier checks the document inventory and file hashes. If an application document is added, changed, or removed, it refreshes the descriptive document assessment and map used to select uploads efficiently. Archived files and templates are excluded from the upload list.

Current document alteration defaults are:

- CV tailoring: **off**.
- Cover-letter tailoring: **on**. It uses the supplied one-page DOCX template and minimal job-specific edits. The style rules are in `job_applier/COVER_LETTER_STYLE.md`.

Change these at runtime using `!alter_cv on|off` and `!alter_cover_letter on|off`. Runtime settings are stored locally in `data/application_settings.json`. CV tailoring should remain off unless you want job-specific CV edits.

Application-form AI must use the configured DeepSeek service and an authorized scope. The current form flow can send the candidate profile, CV text, document map, requested form fields, and browser screenshots to DeepSeek for job application form filling. Passwords and one-time codes are excluded. Do not authorize additional documents or purposes unless you intend to share them with that service.

To see the stored scope, enter `!authorize_external` with no arguments. To set the application-form scope, use the exact project-relative paths and purpose below (adjust only if the current documents/template have changed):

```text
!authorize_external application_documents/CV.tex,user_confirmed_profile.json,application_documents/templates/cover_letter_template_revised.docx,application_documents/document_catalog.json,application_documents/document_assessment.json | DeepSeek: job application form filling, including browser screenshots and application profile fields
```

Use `!revoke_external` to revoke the scope. This authorization file is local and excluded from Git. User-profile facts confirmed for the application workflow are stored in `user_confirmed_profile.json`; keep it private.

## Google Sheet layout

The first four columns are checkbox columns, in this order:

1. `manual_apply`
2. `automatic_apply`
3. `reject_failure`
4. `pending action`

The remaining columns store seeker data, including `date_saved`, `platform`, `title`, `company`, `location`, `url`, `score`, `easy_apply`, `posted`, `german_level`, `work_type`, `employment_type`, `salary`, `status`, `reasoning`, and `description_snippet`.

New seeker rows begin with all checkbox values unchecked. `automatic_apply` is checked only after the site confirms an application. When the site needs user involvement, the bot records `Pending Action` in the status field and sends a Discord notification with the job URL when Discord is online. The `pending action` and `reject_failure` columns remain unchecked; the applier does not read or write them.

## Run the project

### Combined controller (recommended)

```powershell
python main.py
```

Or run `start.bat` after correcting its interpreter path for your clone. The combined controller starts the scheduled seeker/apply sequence, the CLI, and Discord when configured. At each time listed in `SEARCH_SCHEDULE`, it completes one seeker cycle and then runs one application pass over unique, eligible, non-stale Sheet URLs. Schedule preferences are stored in `.env` and included in a private profile bundle. It does not apply automatically on process startup. It also refreshes the application-document map and connects the Google Sheet at startup. Keep the terminal open for the CLI and scheduled work. If launched without an interactive terminal, Discord may remain connected while console input is unavailable.

### Separate workflows

- `job_seeker/start.bat` starts the seeker-only CLI.
- `job_applier/start.bat` starts the applier-only workflow, CLI, and Discord when configured.

These standalone batch files also contain workstation-specific interpreter paths and may need edits in a clone. Do not start a second Discord-enabled process at the same time. The standalone seeker follows its configured search schedule. The standalone applier waits for `!apply`; the combined controller owns the daily seek-then-apply sequence.

### CLI and Discord

Both interfaces use the same `!` prefix and command style. For example, type `!status`, `!apply`, or `!help` in the console or Discord. When no Discord token is configured, the CLI remains available. Use `!terminate` to stop the process cleanly.

## Commands

| Command | Purpose |
|---|---|
| `!help` | List available commands. |
| `!start` | Start a seeker search cycle now. |
| `!apply` | Check the Google Sheet and apply to eligible jobs. |
| `!apply_delay [hours]` | Show or change the minimum age of sheet entries before application. Default: 24 hours. |
| `!alter_cv [on\|off]` | Show or set CV tailoring. Default: off. |
| `!alter_cover_letter [on\|off]` | Show or set cover-letter tailoring. Default: on. |
| `!pause` / `!stop` | Pause scheduled work. |
| `!resume` | Resume scheduled work. |
| `!status` | Show current process state. |
| `!stats` | Show daily and total counts. |
| `!target [keywords]` | Show or set comma-separated job search keywords. |
| `!location [place]` | Show or set the search location. |
| `!scraper_time [seconds]` | Show or set the time budget per scraper. Range: 30–3600 seconds. Default: 120. |
| `!credential add <domain> <email> <password>` | Store a reusable site login. On the CLI, omit the password and enter it at the hidden prompt. |
| `!credential list` | List stored domains and usernames, never passwords. |
| `!credential remove <domain>` | Remove a saved login. |
| `!email status` / `!email connect` | Check Gmail authorization or connect inbox reading and email sending. |
| `!authorize_external` | Show the current external AI authorization scope. |
| `!authorize_external <files> \| <service: purpose>` | Set file- and purpose-scoped application-form AI authorization. |
| `!revoke_external` | Revoke application-form AI authorization. |
| `!diligent` | Toggle review before form submission. |
| `!afk` / `!back` | Skip or resume application prompts that need attention. |
| `!do <instruction>` | Send an instruction during a running application. |
| `!remember key: value` | Save an extra profile answer locally. |
| `!screenshot` | Show the path to the latest browser screenshot. |
| `!clear [n]` | Discord only. Clear channel messages. |
| `!terminate` | Stop the agent. |

Runtime command changes to the delay, scraper time limit, or document-alteration switches are persisted locally where supported. Edit `.env` for startup defaults and schedules.

## How eligibility and progress work

The applier checks all sheet entries during its scheduled cycle and when `!apply` is used. It does not require the user to preselect each ordinary job. By default, a row becomes eligible when it is at least 24 hours old. Change the delay with `!apply_delay <hours>`.

A job needs a valid, active listing, a unique URL, a match score at or above `MIN_MATCH_SCORE` (default `0.65`), and a supported application flow before the applier attempts it. Rows with `manual_apply` checked are excluded from automatic application, and rows with `automatic_apply` checked are not repeated. The applier ignores both `pending action` and `reject_failure` completely. The goal denominator follows the user's rule: every unique seeker listing older than `APPLY_DELAY_HOURS` counts unless `manual_apply` is checked. This denominator includes closed, unsupported, below-cutoff, and other listings the agent cannot submit, so the reported goal measures performance against the whole mature sheet population. Jobs requiring user action remain in the denominator.

The application goal is at least 60% confirmed applications among the applicable sheet jobs. Only a confirmed submission checks `automatic_apply`; opening a form or clicking a submit button without site confirmation does not count as success. Rows requiring user action remain pending until that action is resolved. The progress report is based on a timestamped, URL-deduplicated sheet snapshot saved under `data/application_snapshots/`.

Unsubmitted listings older than `MAX_JOB_AGE_HOURS` (default 144 hours, or six days) are stale and leave the goal denominator. Confirmed `automatic_apply` successes remain in the progress history after their listings age out, so the reported success count cannot fall when an applied posting becomes stale.

The seeker time setting is a per-scraper search window, not a cap on the number of posts. Each scraper runs until it uses its time budget or exhausts available results. `!scraper_time` accepts 30–3600 seconds. The default schedule uses local machine time:

- At `06:00`, the combined controller runs the seeker once, then runs the applier once after seeking finishes.

Set `SEARCH_SCHEDULE` in `.env` as comma-separated `HH:MM` values. The default runs daily at 09:00 local machine time. Keep `APPLY_SCHEDULE` blank to disable independent application times. The applier deduplicates canonical URLs within each cycle and skips stale listings.

## Encrypted profile backup and restore

Keep the source repository free of personal profile files. The profile-bundle tool exports local configuration and secrets into a password-encrypted `.japrofile` archive. The archive is ignored by Git and should be stored separately from this repository.

Create a bundle from the project root:

```powershell
python profile_bundle.py export
```

The tool asks for a new passphrase twice. It does not save the passphrase. The default archive is written under `profile_exports/`, which Git ignores. Move the encrypted archive to a private backup location and keep the passphrase in a password manager.

Restore on a new Job Agent checkout:

```powershell
python profile_bundle.py import "D:\path\to\job-agent-profile.japrofile"
```

The tool asks for the passphrase, authenticates the complete archive, and asks before overwriting matching files. It merges the saved profile into the project. During import, authenticated files are staged in the operating system's temporary directory and removed after restore or cancellation. Encrypted Gmail, Outlook, and site-account vaults are re-encrypted for the Windows user performing the import, so the bundle can move to another Windows computer. OAuth grants may still need reconnecting if the provider revokes them.

The bundle includes `.env` and other local environment files, Google and OAuth credential files, confirmed profile settings, search URLs, the complete `application_documents`, `cv`, `certificates`, `work`, and `.claude` folders, account and application state under `data`, `logs`, `sessions`, `applied`, and `screenshots`, and root-level private notes and debug output. DPAPI-protected account and mail token caches are unwrapped only in memory and stored inside the encrypted archive; the restored copies are protected again with DPAPI. The archive uses scrypt-derived encryption keys and authenticated AES-GCM blocks. Do not commit or share the bundle or its passphrase.

The GitHub version contains the application source and generic setup examples only. Keep `.env`, OAuth clients, Google service-account JSON, browser sessions, candidate documents, logs, and profile JSON out of Git. Configure a new installation from `.env.example`, then use a private profile bundle to restore personal setup.

## Tests

The `tests/` directory contains automated checks for seeker filters, scraper coverage, command handling, application eligibility, document generation, Sheets behavior, and the form adapters. Run them from the project root after installing dependencies:

```powershell
python -m pip install pytest
python -m pytest
```

The tests do not submit real job applications. A live seeker run or `!apply` cycle uses the configured APIs, Sheet, and browser sessions, so use those commands only when you intend the agent to access those services.

## Architecture and supported application engines

- `controller.py` and `main.py`: combined scheduler and process entry point.
- `job_seeker/`: discovery and job-match scoring.
- `job_applier/`: application selection, form handling, document mapping, and outcome updates.
- `scrapers/`: job-board search adapters.
- `integrations/`: CLI/Discord commands, Google Sheets, credentials, settings, logging, and shared services.
- `agent/`: CV parsing and candidate profile helpers.
- `application_documents/`: CV, supporting documents, cover-letter template, assessment/map, and generated letters.
- `tests/`: automated unit and integration checks.
- `job_applier/vendor/`: pinned third-party application engines and their notices/licenses.
- `data/`, `logs/`, `sessions/`, `screenshots/`, and `applied/`: local runtime state and diagnostics. Treat these as private.

The applier first checks for an explicit email-application instruction, then routes Greenhouse and Lever forms through the vendored `autoapply` engine, XING pages through a project-adapted AgentApply fallback, and other supported pages through the vendored ApplyPilot engine. Job Agent controls which sheet row is selected, eligibility, credentials, document selection, checkbox updates, notifications, and progress. LinkedIn-hosted applications use locally stored credentials. Captchas, human verification, unavailable listings, unknown required answers, and account gates are handled as stops or pending actions instead of being treated as successful applications.

## Privacy and troubleshooting

- Never commit `.env`, Google credential JSON, OAuth tokens, `data/`, browser profiles, or candidate materials.
- Site passwords are kept in a Windows DPAPI-protected local vault. Do not paste passwords into logs, issue trackers, or normal chat messages.
- A Discord credential command requires `Manage Messages`; without it, the bot refuses to save the password.
- Browser sessions live in `sessions/`. Remove a session only when you intend to sign out and re-authenticate.
- Check `logs/agent.log`, `logs/applier.log`, and `logs/seeker.log` for process errors. Check `screenshots/` for the latest form state and `data/application_snapshots/` for the progress audit.
- If Google Sheets connection fails, confirm `GSHEET_ID`, credential path, API enablement, and Editor access. For service accounts, confirm the Sheet is shared with the service-account email.
- If Discord is offline, confirm the token, channel ID, bot intents, and channel permissions. Restart the process after changing `.env`.
- If a site asks for an account, add its credentials with `!credential add` and then retry using `!apply`. The agent will not claim an application succeeded unless it sees confirmation from the site.

For workflow-specific notes, see `job_seeker/README.md`, `job_applier/README.md`, and `job_applier/COVER_LETTER_STYLE.md`.
