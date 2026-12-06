# Job Applier

The applier reads the same Google Sheet used by the seeker. It attempts supported, mature rows that meet the match cutoff, unless the user selected manual application or the row already has a confirmed automatic application. The `pending action` and `reject_failure` checkbox columns stay unchecked and do not affect eligibility or progress. The goal denominator counts every unique listing older than the configured delay unless `manual_apply` is checked, including listings the agent cannot submit. Discord and CLI commands use the same `!` command syntax.

## Application engine

When a posting explicitly requests email applications and has one unambiguous recipient, the email adapter sends the CV and template-based letter through Gmail API. It sends from the authorized `candidate@example.com` mailbox and sets the confirmed `candidate+jobs@example.com` address as Reply-To. Email wording follows `COVER_LETTER_STYLE.md` with a warmer, polite tone. Gmail API also reads narrowly searched application verification and confirmation messages locally. Passwords and one-time codes stay local and never enter AI prompts. Other applications route direct Greenhouse and Lever forms through the MIT-licensed [autoapply](https://github.com/Sraote/autoapply) engine, pinned in `vendor/autoapply/`. XING job pages use a rendered-form fallback adapted from the MIT-licensed [Yaima/agent-apply](https://github.com/Yaima/agent-apply) project, pinned in `vendor/job_agent_vendor/`; it follows XING's explicit application button and supports German field labels. Other supported pages use the MIT-licensed [ApplyPilot](https://github.com/madnessbrainsbl/applypilot) engine, pinned in `vendor/applypilot/`. Each route handles one already-selected sheet row and reports success only after a confirmed form submission or outgoing email acceptance. The Job Agent retains eligibility, scheduling, sheet writes, notifications, credentials, documents, and progress toward the 60% target.

### Connect Gmail for mail and verification

1. In Google Cloud Console, enable the Gmail API for a project and create an OAuth client ID of type Desktop app. Add your Google account as a test user while the OAuth consent screen remains in testing.
2. Download the OAuth client JSON to the project root as `gmail_oauth_client.json`, or set `GMAIL_OAUTH_CREDENTIALS_FILE` to its path in `.env`. Keep `EMAIL_ADDRESS=candidate@example.com`, `EMAIL_PROVIDER=gmail_api`, and `EMAIL_APPLICATIONS_ENABLED=true`.
3. Run `!email connect` in Discord or the CLI, or run `.tools\cpython311\python.exe job_applier\gmail_auth.py`, and authorize `candidate@example.com` in the browser. Check with `!email status`. Gmail API requests read `gmail.readonly` and send `gmail.send`; the separate token cache is encrypted with the current Windows user's DPAPI.
4. The Gmail API searches recent verification and application mail only. It does not pass mailbox contents, passwords, or one-time codes to DeepSeek. New site accounts use `candidate@example.com`; applications continue to use `candidate+jobs@example.com` as the candidate contact address. Existing site logins use the address saved with that site's encrypted credentials.

Until OAuth setup completes, Gmail verification and explicit email applications remain unavailable and are reported as pending actions. The email route requires an explicit email-application instruction and one unambiguous recipient. It attaches only the CV and generated template-based cover letter. Gmail's `messages.send` response must succeed before the sheet is marked applied.

For ordinary authorized runs, ApplyPilot submits only after required fields are filled and waits for page evidence of acceptance. Captchas, unresolved facts, account problems, and unsupported flows return as pending actions. The `!diligent` command enables the engine's review path before submission.

The engine runs in a visible Playwright browser with a high-contrast cursor marker. It uses a standard browser and does not solve CAPTCHA or try to conceal automation. Passwords are filled locally from the encrypted credential vault and never enter DeepSeek prompts. Missing credentials, verification challenges, and unknown required answers stop as pending actions. LinkedIn-hosted applications use the saved LinkedIn account locally; LinkedIn remains disallowed as a social-login provider on other sites.

## Form data and documents

The applier uses the CV and confirmed profile from the project, plus the application email `candidate+jobs@example.com`. CV tailoring defaults off. The cover-letter setting defaults on and fills the approved one-page DOCX template with minimal job-specific edits. If template generation fails, the applier leaves the cover-letter field empty instead of creating a replacement letter.

Supporting files live under `../application_documents/`. A transcript or certificate is uploaded only when the form explicitly asks for that document type. The residence permit is uploaded only when the form explicitly asks for ID. Passwords are looked up from the local credentials vault and filled locally. If an account or other user action is required, the applier records `Pending Action` in the status field and notifies Discord with the job URL. It does not set the `pending action` checkbox. Adding credentials triggers another application cycle. Passwords and one-time codes are never sent to DeepSeek.

Application-form AI uses only the DeepSeek endpoint, and only when the stored file-and-purpose authorization covers the currently configured application scope. The authorized form flow can send the candidate profile, CV text, form questions, document map, and browser screenshots to DeepSeek. The vendor engine's extra provider fallback is not enabled.

## Run

From the project root, start the combined bot using `start.bat` or `python main.py`. Run `!apply` in Discord or the CLI to process eligible rows. Use `!diligent` to make the browser wait for a human review before submitting. Use `!credential add <domain> <email> <password>` to store credentials for a recurring job site. See the parent project README for credentials, Sheet connection, AI authorization, schedules, and the full command reference.
