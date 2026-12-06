"""Interactive terminal command interface using Discord's !command syntax."""
import asyncio
import getpass
import json
import threading
import sys
from pathlib import Path

from integrations.profile_settings import save_profile_extra
from integrations.command_settings import set_scraper_time_limit
from integrations.accounts_log import (
    list_account_domains, remove_account_for_domain, save_account_json,
)
from integrations.application_settings import set_apply_delay, set_document_alteration
from integrations.external_ai_authorization import (
    application_forms_authorized, authorization_summary,
    authorize_external_ai, revoke_external_ai,
)


HELP_TEXT = """Job Agent CLI commands
!start              search and score jobs now (seeker/controller)
!apply              run an application cycle for every eligible job in Google Sheets
!apply_delay [h]    show or set the minimum job age before applying (default 24 hours)
!alter_cv [on|off]  toggle CV tailoring (default off)
!alter_cover_letter [on|off]  toggle cover-letter tailoring (default on)
!pause / !stop      pause scheduled work
!resume             resume scheduled work
!status             show process state
!stats              show today's and total counts
!target [keywords]  show or change search keywords (comma-separated)
!location [place]   show or change search location
!scraper_time [s]   show or set the per-scraper search window (30–3600 seconds)
!credential add <domain> <email>  store a reusable site account (password is entered hidden)
!credential list    list stored site domains and usernames
!credential remove <domain>  remove a stored site account
!email status       show Gmail connection state
!email connect      authorize Gmail inbox reading and email sending
!authorize_external <files> | <service: purpose>  authorize exact files/service/purpose for application-form AI
!revoke_external    remove external application-form AI authorization
!diligent           toggle review before form submission
!afk / !back        skip or resume application prompts
!do <instruction>   queue a live application instruction
!remember key: val  save a personal detail for application forms
!screenshot         show the latest screenshot path
!clear [n]          Discord only; clears channel messages
!terminate          shut down the agent
"""


def _prepare_cli_line(line: str, password_prompt=None) -> str:
    """Prompt for a site credential without echoing its password."""
    parts = line.strip().split()
    is_credential_add = len(parts) >= 2 and parts[0].lower() == "!credential" and parts[1].lower() == "add"
    if is_credential_add and len(parts) > 4:
        raise ValueError("Do not type a password into the command line. Use the hidden password prompt.")
    if (
        len(parts) == 4
        and is_credential_add
    ):
        prompt = password_prompt or getpass.getpass
        return f"{line} {prompt('Password (hidden): ')}"
    return line


async def dispatch_command(line: str, config, state, bot, output=print) -> bool:
    """Run one !-prefixed command. Return False when the CLI should exit."""
    line = line.strip()
    if not line:
        return True
    if not line.startswith("!"):
        submit_answer = getattr(bot, "submit_cli_answer", None)
        if submit_answer and submit_answer(line):
            return True
        output("Commands use the same !prefix as Discord. Type !help for the command list.")
        return True

    command, _, argument = line[1:].partition(" ")
    command = command.lower()
    argument = argument.strip()
    mode = getattr(state, "mode", "controller")

    if command in ("help", "commands"):
        output(HELP_TEXT)
    elif command == "start":
        if mode == "applier" or not hasattr(state, "trigger_search"):
            output("This is an applier-only process. Use the combined controller or Job Seeker to search.")
        elif state.is_searching:
            output("A job cycle is already running.")
        else:
            state.cli_command_pending = True
            state.trigger_search.set()
            output("▶️ Triggering a job search cycle now…")
    elif command == "apply":
        if not hasattr(state, "trigger_apply") or mode == "seeker":
            output("This is a seeker-only process. Use the combined controller or Job Applier to apply.")
        elif state.is_searching:
            output("A job cycle is already running. Try !apply when it finishes.")
        else:
            state.cli_command_pending = True
            state.trigger_apply.set()
            output("📨 Checking Google Sheets for eligible jobs…")
    elif command in ("apply_delay", "apply-delay"):
        output(set_apply_delay(config, argument))
    elif command in ("alter_cv", "alter-cv"):
        output(set_document_alteration(config, "cv", argument))
    elif command in ("alter_cover_letter", "alter-cover-letter"):
        output(set_document_alteration(config, "cover_letter", argument))
    elif command in ("pause", "stop"):
        state.paused = True
        output("⏸️ Scheduler paused. Type !resume to restart.")
    elif command == "resume":
        state.paused = False
        output("▶️ Scheduler resumed.")
    elif command == "status":
        output(json.dumps(state.summary(), ensure_ascii=False, indent=2))
    elif command == "stats":
        summary = state.summary()
        output(
            "Today's stats\n"
            f"Applied: {summary.get('jobs_applied_today', 0)}\n"
            f"Found: {summary.get('jobs_found_today', 0)}\n"
            f"Skipped: {summary.get('jobs_skipped_today', 0)}\n"
            f"Errors: {summary.get('errors_today', 0)}\n"
            f"Total applied: {summary.get('jobs_applied_total', 0)}\n"
            f"Total found: {summary.get('jobs_found_total', 0)}"
        )
    elif command == "target":
        if argument:
            config.SEARCH_KEYWORDS = [item.strip() for item in argument.split(",") if item.strip()]
            output(f"✅ Keywords updated: {config.SEARCH_KEYWORDS}")
        else:
            output(f"Current keywords: {config.SEARCH_KEYWORDS}")
    elif command == "location":
        if argument:
            config.SEARCH_LOCATION = argument
            output(f"✅ Location updated: {argument}")
        else:
            output(f"Current location: {config.SEARCH_LOCATION}")
    elif command in ("scraper_time", "scraper-time", "time_limit"):
        if mode == "applier":
            output("This is an applier-only process. The scraper time setting is available in the seeker or controller.")
        else:
            output(set_scraper_time_limit(config, argument))
    elif command == "credential":
        parts = argument.split(maxsplit=3)
        if not parts or parts[0].lower() == "list":
            accounts = list_account_domains()
            output("No site credentials are stored." if not accounts else "Stored site accounts:\n" + "\n".join(
                f"{domain} ({email})" for domain, email in accounts
            ))
        elif parts[0].lower() == "add" and len(parts) == 4:
            _, domain, email, password = parts
            save_account_json(domain, email, password)
            output(f"Saved credentials for {domain}.")
            if hasattr(state, "trigger_apply") and mode != "seeker":
                state.cli_command_pending = True
                state.trigger_apply.set()
                output("Retrying eligible applications now.")
        elif parts[0].lower() == "remove" and len(parts) == 2:
            removed = remove_account_for_domain(parts[1])
            output(f"Credentials {'removed' if removed else 'not found'} for {parts[1]}.")
        else:
            output("Usage: !credential add <domain> <email> <password>, !credential list, or !credential remove <domain>")
    elif command == "email":
        operation = argument.casefold()
        from integrations.gmail_api import connect_gmail, gmail_connection_status
        if operation in ("", "status"):
            output(gmail_connection_status(config))
        elif operation == "connect":
            output(f"Opening Google sign-in to connect Gmail. Use {config.EMAIL_ADDRESS} and grant Gmail read/send access.")
            try:
                account = await asyncio.to_thread(connect_gmail, config)
                output(f"Gmail connected for {account}. The encrypted local token is ready for inbox checks and email sending.")
            except Exception as exc:
                output(f"Gmail connection was not completed: {exc}")
        else:
            output("Usage: !email status or !email connect")
    elif command in ("authorize_external", "authorize-external"):
        if not argument:
            output(authorization_summary())
        elif "|" not in argument:
            output("Usage: !authorize_external <file1,file2,...> | <service: specific purpose>")
        else:
            files_text, purpose = argument.split("|", 1)
            files = [item.strip() for item in files_text.split(",") if item.strip()]
            if not files or not purpose.strip():
                output("Provide exact project files, the external service, and a specific purpose.")
            else:
                authorize_external_ai(files, purpose)
                output(authorization_summary())
                if not application_forms_authorized():
                    output("This scope does not authorize application-form runs. Include CV.tex, user_confirmed_profile.json, the current DOCX template, document_catalog.json, document_assessment.json, and a purpose such as 'DeepSeek: job application form filling, including browser screenshots and application profile fields'.")
    elif command in ("revoke_external", "revoke-external"):
        revoke_external_ai()
        output("External application-form AI authorization revoked.")
    elif command == "diligent":
        state.diligent = not state.diligent
        output(f"🔍 Diligent mode {'ON' if state.diligent else 'OFF'}.")
    elif command == "afk":
        state.afk = True
        state.unanswered_prompts = 0
        output("🌙 AFK mode on. Type !back to resume prompts.")
    elif command == "back":
        state.afk = False
        state.unanswered_prompts = 0
        output("👋 AFK mode off.")
    elif command == "do":
        if not argument:
            output("Usage: !do <instruction>")
        elif bot is None:
            output("Live instructions are unavailable without the application controller.")
        else:
            await bot._user_instructions.put(argument)
            output("✅ Instruction queued for the running application.")
    elif command == "remember":
        sep = argument.find(":")
        if sep < 1 or not argument[sep + 1:].strip():
            output("Usage: !remember key: value")
        else:
            key = argument[:sep].strip().replace(" ", "_").lower()
            value = argument[sep + 1:].strip()
            save_profile_extra(key, value)
            output(f"✅ Saved {key} to profile_extra.json")
    elif command == "screenshot":
        screenshots = sorted(
            Path(config.SCREENSHOTS_DIR).glob("*.png"),
            key=lambda path: path.stat().st_mtime,
        )
        output(f"Latest screenshot: {screenshots[-1]}" if screenshots else "No screenshots yet.")
    elif command == "clear":
        output("!clear is available in Discord only because it clears channel messages.")
    elif command == "terminate":
        output("🛑 Shutting down the job agent…")
        state.shutdown_event.set()
        if bot is not None and hasattr(bot, "close"):
            await bot.close()
        return False
    else:
        output(f"Unknown command: !{command}. Type !help for available commands.")
    return True


async def run_cli(config, state, bot=None) -> None:
    """Read commands on a daemon thread so the Discord event loop stays live."""
    # Legacy Windows consoles (for example, CP1252) cannot encode the status
    # icons used by command responses. Keep those responses from crashing the
    # CLI when the active terminal cannot render a character.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    output_queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def read_input() -> None:
        while True:
            try:
                line = input("job-agent> ")
            except EOFError:
                loop.call_soon_threadsafe(output_queue.put_nowait, None)
                return
            try:
                line = _prepare_cli_line(line)
            except (EOFError, KeyboardInterrupt):
                print("Credential entry cancelled.")
                continue
            except ValueError as exc:
                print(str(exc))
                continue
            loop.call_soon_threadsafe(output_queue.put_nowait, line)

    threading.Thread(target=read_input, name="job-agent-cli", daemon=True).start()
    print("CLI ready. Use Discord-style commands such as !start, !apply, or !help.")
    while not state.shutdown_event.is_set():
        input_task = asyncio.create_task(output_queue.get())
        shutdown_task = asyncio.create_task(state.shutdown_event.wait())
        done, pending = await asyncio.wait(
            (input_task, shutdown_task), return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if shutdown_task in done and state.shutdown_event.is_set():
            return
        line = input_task.result()
        if line is None:
            # A background launch has no interactive stdin. Detach the CLI
            # reader while leaving the Discord bot and scheduler alive.
            if getattr(config, "DISCORD_BOT_TOKEN", ""):
                print("CLI input is unavailable; Discord commands remain active.")
                return
            print("Terminal input closed. Shutting down the seeker.")
            state.shutdown_event.set()
            return
        keep_running = await dispatch_command(line, config, state, bot)
        if not keep_running:
            return
