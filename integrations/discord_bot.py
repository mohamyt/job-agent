"""
Discord bot for the job agent.

Commands (prefix !):
  !start      – trigger an immediate job search cycle
  !apply      – apply to LinkedIn jobs checked in the Google Sheet
  !stop       – pause the scheduler
  !resume     – resume the scheduler
  !status     – print current agent status
  !stats      – today's application counts
  !target     – show / change search keywords  (!target Werkstudent Python)
  !location   – show / change search location  (!location Munich)
  !screenshot – send the latest screenshot

Any other message is forwarded to DeepSeek as a conversational question.
"""
import asyncio
import json
import logging
import re
from pathlib import Path

import openai
import discord
from discord.ext import commands
from integrations.command_settings import set_scraper_time_limit
from integrations.accounts_log import (
    list_account_domains, remove_account_for_domain, save_account_json,
)
from integrations.application_settings import set_apply_delay, set_document_alteration
from integrations.profile_settings import save_profile_extra
from integrations.external_ai_authorization import (
    application_forms_authorized, authorization_summary,
    authorize_external_ai, revoke_external_ai,
)

logger = logging.getLogger("discord_bot")

SYSTEM_PROMPT = (
    "You are a job-search assistant agent running on the user's desktop. You find and score "
    "engineering jobs in Germany. The applier processes eligible LinkedIn matches from the shared "
    "Google Sheet after the configured delay. The !apply command starts an immediate eligibility cycle.\n"
    "When the user tells you something — a preference, a personal fact, an instruction — "
    "ALWAYS echo back a one-sentence confirmation so they know you understood correctly. "
    "For example: 'Got it — I'll skip roles that require more than 20% travel.'\n"
    "Remember everything the user tells you across this conversation and apply it going forward. "
    "Keep replies concise (under 150 words) unless more detail is asked for.\n\n"
    "PERSONAL INFO SAVING: When the user explicitly states a concrete personal fact "
    "(home address, date of birth, phone, driver licence, etc.), embed a save marker in "
    "your reply using this exact syntax: [SAVE: key=value] — for example "
    "[SAVE: home_address=Musterstraße 1, 80331 München]. "
    "Use snake_case keys. Only save what the user explicitly states — never save inferences. "
    "The marker will be stripped before the reply is shown to the user."
)

_PROFILE_EXTRA_PATH = Path("profile_extra.json")

HISTORY_FILE = Path("logs/discord_history.json")


def _save_profile_extra(key: str, value) -> None:
    """Update a single key in profile_extra.json, creating the file if absent."""
    save_profile_extra(key, value)


class CommandsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="help")
    async def help_cmd(self, ctx):
        await ctx.send(
            "**Job Agent commands**\n"
            "`!start` — search for and score jobs now\n"
            "`!apply` — run an application cycle for eligible jobs in the Google Sheet\n"
            "`!apply_delay [hours]` — show or set the minimum job age before applying (default 24 hours)\n"
            "`!alter_cv [on|off]` — toggle CV tailoring (default off)\n"
            "`!alter_cover_letter [on|off]` — toggle cover-letter tailoring (default on)\n"
            "`!pause` — pause after the current job finishes\n"
            "`!resume` — resume the scheduler\n"
            "`!stop` — pause the scheduler (alias for !pause)\n"
            "`!afk` — AFK mode: skip any job requiring your input\n"
            "`!back` — turn off AFK mode\n"
            "`!diligent` — toggle diligent mode (review answers before each submit)\n"
            "`!status` — current agent status\n"
            "`!stats` — today's application stats\n"
            "`!target [keywords]` — show or change search keywords\n"
            "`!location [place]` — show or change search location\n"
            "`!scraper_time [seconds]` — show or set each scraper's search window (30–3600 seconds)\n"
            "`!credential add <domain> <email> <password>` — securely store a site account (command deleted)\n"
            "`!credential list` — list stored domains and usernames\n"
            "`!credential remove <domain>` — remove a stored site account\n"
            "`!email status` — show Gmail connection state\n"
            "`!email connect` — authorize Gmail inbox reading and email sending\n"
            "`!authorize_external <files> | <service: purpose>` — authorize exact files, service, and purpose for application-form AI\n"
            "`!revoke_external` — revoke application-form AI authorization\n"
            "`!screenshot` — send the latest screenshot\n"
            "`!do <instruction>` — queue a live instruction for the agent mid-application\n"
            "`!remember key: value` — save a personal detail to profile_extra.json\n"
            "`!clear [n]` — delete last N messages (default 100)\n"
            "`!terminate` — shut down the agent process\n\n"
            "**Replying to the agent:**\n"
            "• When the agent posts **Input needed** → reply directly (just type your answer)\n"
            "• `!do` is for proactive instructions while the agent is running a search cycle\n\n"
            "Or just type a message to chat — the agent remembers what you tell it."
        )

    @commands.command(name="do")
    async def do_cmd(self, ctx, *, instruction: str = ""):
        if not instruction:
            await ctx.send("Usage: `!do <instruction>` — e.g. `!do scroll down and click Submit`")
            return
        await self.bot._user_instructions.put(instruction)
        await self.bot._chat(ctx.channel, f"[User sent a live instruction to the agent: {instruction}]")

    @commands.command(name="start")
    async def start_cmd(self, ctx):
        if getattr(self.bot.state, "mode", "controller") == "applier":
            await ctx.send("This is the applier-only process. Start the combined controller or Job Seeker to search.")
            return
        if self.bot.state.is_searching:
            await ctx.send("A search cycle is already running.")
            return
        await ctx.send("▶️ Triggering a job search cycle now…")
        self.bot.state.trigger_search.set()

    @commands.command(name="apply")
    async def apply_cmd(self, ctx):
        if getattr(self.bot.state, "mode", "seeker") not in ("controller", "applier"):
            await ctx.send("This process is running in seeker-only mode. Start the Job Applier or combined controller to apply to selected jobs.")
            return
        if self.bot.state.is_searching:
            await ctx.send("A job cycle is already running. Try `!apply` when it finishes.")
            return
        await ctx.send("📨 Checking the Google Sheet for eligible jobs…")
        self.bot.state.trigger_apply.set()

    @commands.command(name="apply_delay", aliases=["apply-delay"])
    async def apply_delay_cmd(self, ctx, hours: str = ""):
        await ctx.send(set_apply_delay(self.bot.config, hours))

    @commands.command(name="alter_cv", aliases=["alter-cv"])
    async def alter_cv_cmd(self, ctx, setting: str = ""):
        await ctx.send(set_document_alteration(self.bot.config, "cv", setting))

    @commands.command(name="alter_cover_letter", aliases=["alter-cover-letter"])
    async def alter_cover_letter_cmd(self, ctx, setting: str = ""):
        await ctx.send(set_document_alteration(self.bot.config, "cover_letter", setting))

    @commands.command(name="diligent")
    async def diligent_cmd(self, ctx):
        self.bot.state.diligent = not self.bot.state.diligent
        if self.bot.state.diligent:
            await ctx.send(
                "🔍 **Diligent mode ON** — before clicking Submit/Apply on any form, "
                "the agent will scroll to the top and review all answers first."
            )
        else:
            await ctx.send("🔍 **Diligent mode OFF** — back to normal apply speed.")

    @commands.command(name="afk")
    async def afk_cmd(self, ctx):
        self.bot.state.afk = True
        self.bot.state.unanswered_prompts = 0
        await ctx.send(
            "🌙 AFK mode on — agent will skip any job that needs your input. "
            "Type `!back` to return."
        )

    @commands.command(name="back")
    async def back_cmd(self, ctx):
        self.bot.state.afk = False
        self.bot.state.unanswered_prompts = 0
        await ctx.send("👋 Welcome back — AFK mode off, prompts will wait for your reply again.")

    @commands.command(name="pause")
    async def pause_cmd(self, ctx):
        self.bot.state.paused = True
        if self.bot.state.is_searching:
            await ctx.send(
                "⏸️ Pause requested — current job will finish, then the cycle stops. "
                "Type `!resume` then `!start` to continue."
            )
        else:
            await ctx.send("⏸️ Scheduler paused. Type `!resume` to restart.")

    @commands.command(name="stop")
    async def stop_cmd(self, ctx):
        self.bot.state.paused = True
        await ctx.send("⏸️ Scheduler paused. Type `!resume` to restart.")

    @commands.command(name="resume")
    async def resume_cmd(self, ctx):
        self.bot.state.paused = False
        await ctx.send("▶️ Scheduler resumed.")

    @commands.command(name="status")
    async def status_cmd(self, ctx):
        await ctx.send(f"```\n{json.dumps(self.bot.state.summary(), indent=2)}\n```")

    @commands.command(name="stats")
    async def stats_cmd(self, ctx):
        s = self.bot.state.summary()
        await ctx.send(
            f"**Today's stats**\n"
            f"Applied: {s['jobs_applied_today']}\n"
            f"Found: {s.get('jobs_found_today', 0)}\n"
            f"Skipped: {s['jobs_skipped_today']}\n"
            f"Errors: {s['errors_today']}\n"
            f"Total applied (all time): {s['jobs_applied_total']}\n"
            f"Total found (all time): {s.get('jobs_found_total', 0)}"
        )

    @commands.command(name="target")
    async def target_cmd(self, ctx, *, keywords: str = ""):
        if keywords:
            self.bot.config.SEARCH_KEYWORDS = [k.strip() for k in keywords.split(",")]
            await ctx.send(f"✅ Keywords updated: {self.bot.config.SEARCH_KEYWORDS}")
        else:
            await ctx.send(f"Current keywords: {self.bot.config.SEARCH_KEYWORDS}")

    @commands.command(name="location")
    async def location_cmd(self, ctx, *, location: str = ""):
        if location:
            self.bot.config.SEARCH_LOCATION = location
            await ctx.send(f"✅ Location updated: **{location}**")
        else:
            await ctx.send(f"Current location: **{self.bot.config.SEARCH_LOCATION}**")

    @commands.command(name="scraper_time", aliases=["scraper-time", "time_limit"])
    async def scraper_time_cmd(self, ctx, seconds: str = ""):
        if getattr(self.bot.state, "mode", "controller") == "applier":
            await ctx.send("This is an applier-only process. The scraper time setting is available in the seeker or controller.")
            return
        await ctx.send(set_scraper_time_limit(self.bot.config, seconds))

    @commands.command(name="credential")
    async def credential_cmd(self, ctx, *, arguments: str = ""):
        """Manage reusable site credentials. Add messages are deleted before storage."""
        parts = arguments.split(maxsplit=3)
        if not parts or parts[0].lower() == "list":
            accounts = await asyncio.to_thread(list_account_domains)
            if not accounts:
                await ctx.send("No site credentials are stored.")
            else:
                await ctx.send("Stored site accounts:\n" + "\n".join(
                    f"• `{host}` ({email})" for host, email in accounts
                ))
            return

        operation = parts[0].lower()
        if operation == "add":
            if len(parts) != 4:
                await ctx.send("Usage: `!credential add <domain> <email> <password>`")
                return
            domain, email, password = parts[1:]
            try:
                await ctx.message.delete()
            except (discord.Forbidden, discord.HTTPException):
                await ctx.send(
                    "Credentials were not saved. Give the bot Manage Messages permission, "
                    "then retry so Discord removes the password message."
                )
                return
            await asyncio.to_thread(save_account_json, domain, email, password)
            await ctx.send(
                f"Saved credentials for `{domain}`. Retrying eligible applications now."
            )
            if hasattr(self.bot.state, "trigger_apply"):
                self.bot.state.cli_command_pending = True
                self.bot.state.trigger_apply.set()
            return

        if operation == "remove" and len(parts) == 2:
            removed = await asyncio.to_thread(remove_account_for_domain, parts[1])
            await ctx.send(
                f"Removed credentials for `{parts[1]}`." if removed
                else f"No stored credentials found for `{parts[1]}`."
            )
            return
        await ctx.send(
            "Usage: `!credential add <domain> <email> <password>`, "
            "`!credential list`, or `!credential remove <domain>`."
        )

    @commands.command(name="email")
    async def email_cmd(self, ctx, operation: str = "status"):
        from integrations.gmail_api import connect_gmail, gmail_connection_status

        operation = operation.casefold().strip()
        if operation in ("", "status"):
            await ctx.send(gmail_connection_status(self.bot.config))
            return
        if operation != "connect":
            await ctx.send("Usage: `!email status` or `!email connect`")
            return
        await ctx.send(
            f"Opening Google sign-in to connect Gmail. Use `{self.bot.config.EMAIL_ADDRESS}` and grant Gmail read/send access."
        )
        try:
            account = await asyncio.to_thread(connect_gmail, self.bot.config)
        except Exception as exc:
            await ctx.send(f"Gmail connection was not completed: {exc}")
            return
        await ctx.send(
            f"Gmail connected for `{account}`. The encrypted local token is ready for inbox checks and email sending."
        )

    @commands.command(name="authorize_external", aliases=["authorize-external"])
    async def authorize_external_cmd(self, ctx, *, arguments: str = ""):
        if not arguments.strip():
            await ctx.send(authorization_summary())
            return
        if "|" not in arguments:
            await ctx.send("Usage: `!authorize_external <file1,file2,...> | <service: specific purpose>`")
            return
        files_text, purpose = arguments.split("|", 1)
        files = [item.strip() for item in files_text.split(",") if item.strip()]
        if not files or not purpose.strip():
            await ctx.send("Provide exact project files, the external service, and a specific purpose.")
            return
        await asyncio.to_thread(authorize_external_ai, files, purpose)
        response = authorization_summary()
        if not application_forms_authorized():
            response += "\nThis scope does not authorize application-form runs. Include CV.tex, user_confirmed_profile.json, the current DOCX template, document_catalog.json, document_assessment.json, and a purpose such as 'DeepSeek: job application form filling, including browser screenshots and application profile fields'."
        await ctx.send(response)

    @commands.command(name="revoke_external", aliases=["revoke-external"])
    async def revoke_external_cmd(self, ctx):
        await asyncio.to_thread(revoke_external_ai)
        await ctx.send("External application-form AI authorization revoked.")

    @commands.command(name="screenshot")
    async def screenshot_cmd(self, ctx):
        screenshots = sorted(
            Path(self.bot.config.SCREENSHOTS_DIR).glob("*.png"),
            key=lambda p: p.stat().st_mtime,
        )
        if screenshots:
            await ctx.send("Latest screenshot:", file=discord.File(str(screenshots[-1])))
        else:
            await ctx.send("No screenshots yet.")

    @commands.command(name="clear")
    async def clear_cmd(self, ctx, limit: int = 100):
        """Delete the last N messages in the channel (default 100)."""
        try:
            await ctx.message.delete()
        except Exception:
            pass
        try:
            deleted = await ctx.channel.purge(limit=limit)
            msg = await ctx.send(f"🗑️ Cleared {len(deleted)} messages.")
            await asyncio.sleep(3)
            try:
                await msg.delete()
            except Exception:
                pass
        except discord.Forbidden:
            await ctx.send(
                "⚠️ Missing **Manage Messages** permission.\n"
                "Fix: Discord server → your channel → Edit Channel → Permissions → "
                "add the bot role and enable **Manage Messages**."
            )

    @commands.command(name="remember")
    async def remember_cmd(self, ctx, *, info: str = ""):
        """Save a personal detail to profile_extra.json.
        Usage: !remember key: value   e.g.  !remember home_address: Musterstraße 1, 80331 München
        """
        if not info:
            await ctx.send(
                "Usage: `!remember key: value`\n"
                "Example: `!remember home_address: Musterstraße 1, 80331 München`\n"
                "Example: `!remember date_of_birth: 1999-03-15`"
            )
            return
        sep = info.find(":")
        if sep == -1:
            await ctx.send("⚠️ Format: `!remember key: value` (colon required between key and value)")
            return
        key = info[:sep].strip().replace(" ", "_").lower()
        val = info[sep + 1:].strip()
        if not key or not val:
            await ctx.send("⚠️ Both key and value must be non-empty.")
            return
        _save_profile_extra(key, val)
        await ctx.send(f"✅ Saved `{key}` = `{val}` to profile_extra.json")

    @commands.command(name="terminate")
    async def terminate_cmd(self, ctx):
        """Shut down the job agent process."""
        await ctx.send("🛑 Job agent shutting down…")
        await asyncio.sleep(1)
        self.bot.state.shutdown_event.set()
        await self.bot.close()


class JobAgentBot(commands.Bot):
    def __init__(self, config, state):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents, help_command=None)
        self.config = config
        self.state = state
        self._history: list[dict] = self._load_history()
        self._pending_question: asyncio.Future | None = None
        self._user_instructions: asyncio.Queue = asyncio.Queue()

    def _load_history(self) -> list[dict]:
        try:
            if HISTORY_FILE.exists():
                data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
                if not isinstance(data, list):
                    return []
                converted = []
                for msg in data[-40:]:
                    if "parts" in msg:
                        # Convert old Gemini format to OpenAI format
                        role = "user" if msg.get("role") == "user" else "assistant"
                        text = msg["parts"][0].get("text", "") if msg["parts"] else ""
                        converted.append({"role": role, "content": text})
                    else:
                        converted.append(msg)
                return converted
        except Exception:
            pass
        return []

    def _save_history(self) -> None:
        try:
            HISTORY_FILE.write_text(
                json.dumps(self._history[-40:], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def pop_instruction(self) -> str | None:
        try:
            return self._user_instructions.get_nowait()
        except asyncio.QueueEmpty:
            return None

    def submit_cli_answer(self, answer: str) -> bool:
        """Resolve a prompt from the shared CLI input loop, if one is waiting."""
        if self._pending_question and not self._pending_question.done():
            self._pending_question.set_result(answer)
            return True
        return False

    async def setup_hook(self):
        if self.get_cog("CommandsCog") is None:
            await self.add_cog(CommandsCog(self))

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def on_ready(self):
        logger.info("Discord bot ready as %s", self.user)
        await self.change_presence(
            status=discord.Status.online,
            activity=discord.Activity(
                type=discord.ActivityType.watching,
                name="for jobs in Germany 🇩🇪",
            ),
        )
        channel = self.get_channel(self.config.DISCORD_CHANNEL_ID)
        if channel and getattr(self.state, "mode", "controller") == "applier":
            await channel.send(
                "**Job Applier online.** Select LinkedIn rows in the Google Sheet, "
                "then use `!apply`. Type `!help` for commands."
            )
        elif channel:
            await channel.send(
                "**Job Agent online.** Type `!help` for commands. "
                "Scheduler armed — searches run at "
                + ", ".join(self.config.SEARCH_SCHEDULE)
                + "."
            )

    # ── Notifications (called by the main loop) ───────────────────────────────

    async def _notification_channel(self):
        """Resolve the configured channel, including after reconnect/cache loss."""
        channel_id = self.config.DISCORD_CHANNEL_ID
        try:
            channel = self.get_channel(channel_id)
            if channel is not None:
                return channel
            fetch_channel = getattr(self, "fetch_channel", None)
            if fetch_channel is None:
                logger.warning("Discord notification channel is not cached or fetchable.")
                return None
            return await fetch_channel(channel_id)
        except Exception as exc:
            # A Discord outage must not turn a real application result into an
            # application failure or hide the original form outcome.
            logger.warning(
                "Could not resolve the Discord notification channel (%s).",
                type(exc).__name__,
            )
            return None

    async def notify(self, message: str, screenshot_path: Path | None = None) -> None:
        if getattr(self.state, "cli_command_pending", False):
            print(message)
            if screenshot_path and Path(screenshot_path).exists():
                print(f"Screenshot: {screenshot_path}")
        channel = await JobAgentBot._notification_channel(self)
        if not channel:
            return
        # Discord rejects messages over 2,000 characters. Long page diagnostics
        # should be clipped so one notification cannot abort an application.
        if len(message) > 1900:
            message = message[:1880].rstrip() + "\n… [message clipped]"
        try:
            if screenshot_path and Path(screenshot_path).exists():
                await channel.send(message, file=discord.File(str(screenshot_path)))
            else:
                await channel.send(message)
        except Exception as exc:
            # Notifications are best-effort and must never override the sheet
            # status written for a completed, failed, or paused application.
            logger.warning(
                "Could not send a Discord notification (%s).",
                type(exc).__name__,
            )

    async def ask_user(self, question: str, screenshot_path: Path | None = None) -> str:
        channel = await JobAgentBot._notification_channel(self)
        if not channel:
            return "skip"

        # AFK mode: skip immediately without waiting
        if self.state.afk:
            await self.notify(f"🌙 **AFK** — skipping (input needed: _{question[:120]}_)")
            return "skip"

        msg = f"🤔 **Input needed:** {question}\n_Reply directly here — no `!do` needed._"
        try:
            if screenshot_path and Path(screenshot_path).exists():
                await channel.send(msg, file=discord.File(str(screenshot_path)))
            else:
                await channel.send(msg)
        except Exception as exc:
            logger.warning(
                "Could not send a Discord input request (%s).",
                type(exc).__name__,
            )
            return "skip"
        loop = asyncio.get_event_loop()
        self._pending_question = loop.create_future()
        try:
            reply = await asyncio.wait_for(self._pending_question, timeout=600)
            self.state.unanswered_prompts = 0  # reset on successful reply
            return reply
        except asyncio.TimeoutError:
            self.state.unanswered_prompts += 1
            if self.state.unanswered_prompts >= 3:
                self.state.afk = True
                await self.notify(
                    f"⏱️ No response to {self.state.unanswered_prompts} prompts in a row — "
                    "switching to **AFK mode** 🌙. Skipping jobs that need input. "
                    "Type `!back` when you return."
                )
            else:
                await self.notify(
                    f"⏱️ No response in 10 minutes — skipping this job posting. "
                    f"({self.state.unanswered_prompts}/3 unanswered prompts before AFK mode)"
                )
            return "skip"
        finally:
            self._pending_question = None

    # ── Message handling ──────────────────────────────────────────────────────

    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        if message.channel.id != self.config.DISCORD_CHANNEL_ID:
            return

        if message.content.startswith("!"):
            await self.process_commands(message)
            return

        if self._pending_question and not self._pending_question.done():
            self._pending_question.set_result(message.content)
            return
        await self._chat(message.channel, message.content)

    async def _chat(self, channel, user_text: str) -> None:
        async with channel.typing():
            full_msg = user_text + f"\n\n[Agent state: {json.dumps(self.state.summary())}]"
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                *self._history,
                {"role": "user", "content": full_msg},
            ]
            client = openai.OpenAI(
                api_key=self.config.DEEPSEEK_API_KEY,
                base_url="https://api.deepseek.com",
            )
            resp = await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: client.chat.completions.create(
                    model=self.config.AI_MODEL,
                    messages=messages,
                ),
            )
            reply = resp.choices[0].message.content

            # Persist any [SAVE: key=value] markers, then strip them from the reply
            for key, val in re.findall(r'\[SAVE:\s*([^=\]\s]+)\s*=\s*([^\]]+)\]', reply):
                _save_profile_extra(key.strip(), val.strip())
            reply = re.sub(r'\[SAVE:[^\]]+\]', '', reply).strip()

            self._history.append({"role": "user", "content": user_text})
            self._history.append({"role": "assistant", "content": reply})
            if len(self._history) > 40:
                self._history = self._history[-40:]
            self._save_history()
            await channel.send(reply[:2000])
