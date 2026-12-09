from __future__ import annotations

import argparse
import asyncio
import ctypes
from ctypes import wintypes
import os
import re
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import discord
from discord import app_commands

from .app import (
    ROOT, add_user_context, approval_hash, build_context, current_plan, load_config,
    migrate_agent_evidence, poll, read_plan,
)
from .integrations import AGENT_EVIDENCE_PROTOCOL, IntegrationError, SECRET_VARS, run_agent
from .metrics import calculate_metrics, metrics_text, prediction_text
from .reactions import reaction_embed
from .presentation import format_analysis, format_coach, message_chunks
from .storage import Store, process_lock

CATEGORIES = {"fatigue", "soreness", "illness", "schedule", "other"}
ROLES = {"coach": "adaptive-coach", "analyst": "workout-analyst"}


def watch_launcher(parent_pid: int) -> None:
    if sys.platform != "win32" or parent_pid <= 0:
        raise ValueError("Launcher monitoring requires a positive Windows process ID")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x00100000, False, parent_pid)
    if not handle:
        raise OSError(ctypes.get_last_error(), "Cannot monitor bot launcher")

    def wait() -> None:
        result = kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
        kernel.CloseHandle(handle)
        try:
            print(
                "Bot launcher exited; stopping its child process." if result == 0 else
                "Bot launcher monitoring failed; stopping to avoid an orphan bot.",
                file=sys.stderr, flush=True,
            )
        finally:
            # Task termination must release the gateway/lock even if a worker is blocked.
            os._exit(1)

    threading.Thread(target=wait, name="bot-launcher-monitor", daemon=True).start()


@dataclass(frozen=True)
class Access:
    guild_id: int
    channel_id: int
    user_id: int

    @classmethod
    def from_environment(cls) -> Access:
        values = []
        for key in ("DISCORD_GUILD_ID", "DISCORD_CHANNEL_ID", "DISCORD_USER_ID"):
            raw = os.environ.get(key, "")
            if not re.fullmatch(r"[1-9]\d{14,21}", raw):
                raise ValueError(f"Configure {key} locally using Discord Copy ID")
            values.append(int(raw))
        return cls(*values)

    def permits(self, guild_id: int | None, channel_id: int | None, user_id: int) -> bool:
        return (guild_id, channel_id, user_id) == (self.guild_id, self.channel_id, self.user_id)


def validate_text(text: str) -> str:
    text = text.strip()
    if not 1 <= len(text) <= 1500:
        raise ValueError("Enter 1-1500 characters.")
    if re.search(
        r"https?://|[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
        r"-?\d{1,3}\.\d{4,}\s*,\s*-?\d{1,3}\.\d{4,}|"
        r"\b(?:ghp_|github_pat_|mfa\.)[\w.-]+|"
        r"\b[\w-]{20,}\.[\w-]{6,}\.[\w-]{20,}\b",
        text, re.I,
    ):
        raise ValueError("Do not include URLs, email addresses, GPS coordinates, or credentials.")
    if any(
        os.environ.get(key) and len(os.environ[key]) >= 8 and os.environ[key] in text
        for key in SECRET_VARS
    ):
        raise ValueError("The message contains a configured credential or identifier; remove it.")
    return text


class BotService:
    def __init__(self, root: Path, access: Access) -> None:
        self.root = root
        self.access = access

    def handle(
        self, action: str, *, guild_id: int | None, channel_id: int | None, user_id: int,
        request_id: str, text: str = "", role: str = "coach", category: str = "other",
        days: int = 7, feedback_id: str = "", now: datetime | None = None,
    ) -> str:
        if not self.access.permits(guild_id, channel_id, user_id):
            raise PermissionError("This bot only accepts your configured account and private channel.")
        if action not in {"ask", "feedback", "feedback_list", "forget_feedback", "review", "status", "metrics", "prediction"}:
            raise ValueError("Unknown bot command.")
        if not request_id.isdecimal():
            raise ValueError("Invalid Discord interaction ID.")
        if action in {"ask", "feedback"}:
            text = validate_text(text)
        if role not in ROLES or category not in CATEGORIES or type(days) is not int or not 1 <= days <= 30:
            raise ValueError("Invalid role, feedback category, or duration.")
        config = load_config(self.root)
        now = now or datetime.now(ZoneInfo(config["timezone"]))
        state = self.root / config["state_directory"]
        with process_lock(state / "runner.lock"):
            store = Store(state / "workflow.sqlite")
            try:
                migrate_agent_evidence(store)
                requests = store.get("discord_requests", {})
                if request_id in requests:
                    old = requests[request_id]
                    if old.get("evidence_superseded"):
                        return (
                            "That earlier AI reply used superseded Garmin weather-unit evidence. "
                            "Submit a new /ask for a corrected answer. This interaction was not executed again."
                        )
                    return old.get("reply") or (
                        "This request was already started but did not complete. "
                        "Check /status, then submit a new command if needed; it was not run twice."
                    )
                if action in {"ask", "review"}:
                    previous = store.get("discord_last_ai_request")
                    if previous and (now - datetime.fromisoformat(previous)).total_seconds() < 15:
                        raise ValueError("Wait 15 seconds between AI commands.")
                    store.put("discord_last_ai_request", now.isoformat())
                requests = dict(list(requests.items())[-199:])
                requests[request_id] = {"at": now.isoformat(), "action": action}
                store.put("discord_requests", requests)
                try:
                    reply = self.execute(
                        store, config, now, action, request_id, text, role, category, days, feedback_id,
                    )
                except Exception as exc:
                    detail = str(exc) if isinstance(exc, (ValueError, IntegrationError)) else type(exc).__name__
                    store.audit("discord_command_failed", {"action": action, "error": detail})
                    if action == "review":
                        store.put("last_error", {"at": now.isoformat(), "detail": detail})
                    requests[request_id]["reply"] = (
                        f"Command failed: {detail}. Check /status before retrying. "
                        "Any interrupted calendar writes will be reconciled by the guarded workflow."
                    )
                    store.put("discord_requests", requests)
                    raise
                # Poll/review can update other state, but command execution is serialized by the lock.
                requests[request_id]["reply"] = reply
                if action in {"ask", "review"}:
                    requests[request_id]["reaction"] = store.next_reaction("support")
                store.put("discord_requests", requests)
                store.audit("discord_command", {"action": action, "request_id": request_id})
                return reply
            finally:
                store.close()

    def reaction_for(self, request_id: str) -> str | None:
        config = load_config(self.root)
        store = Store(self.root / config["state_directory"] / "workflow.sqlite")
        try:
            request = store.get("discord_requests", {}).get(request_id)
            if request is None:
                raise IntegrationError("Missing persisted Discord reply reaction")
            if (
                request.get("evidence_superseded") or not request.get("reply")
                or request["reply"].startswith("Command failed:")
            ):
                return None
            if not request.get("reaction"):
                raise IntegrationError("Missing persisted Discord reply reaction")
            reaction_embed(request["reaction"])
            return request["reaction"]
        finally:
            store.close()

    def execute(
        self, store: Store, config: dict[str, Any], now: datetime, action: str,
        request_id: str, text: str, role: str, category: str, days: int, feedback_id: str,
    ) -> str:
        if action in {"metrics", "prediction"}:
            metrics = calculate_metrics(
                store.get("activities", {}), store.get("recovery", {}), config, now.date(),
            )
            text = metrics_text(metrics) if action == "metrics" else prediction_text(metrics["race_prediction"])
            return text + f"\nCached Garmin refresh: {store.get('last_metrics_refresh') or store.get('last_success') or 'never'}. No AI calls or calendar changes."
        if action == "status":
            raw, _ = read_plan(self.root, config)
            approved = store.get("approved_hash") == approval_hash(raw, config)
            last_error = store.get("last_error")
            coach = store.get("last_coach") or {}
            return (
                f"Plan approved: {approved}; guarded publishing enabled: {approved and bool(store.get('published'))}.\n"
                f"Last successful refresh: {store.get('last_success') or 'never'}.\n"
                f"Last coach review: {coach.get('at', 'none')}.\n"
                f"AI reports use current evidence transport: {store.get('agent_evidence_protocol') == AGENT_EVIDENCE_PROTOCOL}.\n"
                f"Last error: {last_error.get('detail') if last_error else 'none'}.\n"
                "Automatic polls: 6 AM-8 PM Pacific. Bot commands are available whenever the PC/bot is online."
            )
        if action == "feedback":
            feedback = store.get("athlete_feedback", [])
            active = [item for item in feedback if datetime.fromisoformat(item["expires_at"]) > now]
            if len(active) >= 30:
                raise ValueError("30 active feedback items already exist; remove obsolete items first.")
            item = {
                "id": request_id, "reported_at": now.isoformat(),
                "expires_at": (now + timedelta(days=days)).isoformat(),
                "category": category, "text": text,
            }
            store.put_many({"athlete_feedback": [*active, item], "coach_due": True})
            return (
                f"Saved feedback {request_id} ({category}) until {item['expires_at']}.\n"
                "No AI was called and no workouts changed. It will inform the next scheduled coach "
                "review; use /review for an immediate guarded review. Expiry is not proof of recovery."
            )
        if action == "feedback_list":
            context: dict[str, Any] = {}
            add_user_context(store, context, now)
            return "\n".join(
                f"{item['id']} | {item['category']} | expires {item['expires_at']}\n{item['text']}"
                for item in context["athlete_feedback"]
            ) or "No active feedback."
        if action == "forget_feedback":
            feedback = store.get("athlete_feedback", [])
            if feedback_id != "all" and not any(item["id"] == feedback_id for item in feedback):
                raise ValueError("Unknown feedback ID. Use /feedback_list.")
            store.put_many({
                "athlete_feedback": [] if feedback_id == "all" else [
                    item for item in feedback if item["id"] != feedback_id
                ],
                "coach_due": True,
            })
            return (
                "Feedback removed from future coaching context. This does not undo calendar changes "
                "or imply recovery; previously generated reports or Discord messages are not erased."
            )
        if action == "review":
            raw, _ = read_plan(self.root, config)
            if store.get("approved_hash") != approval_hash(raw, config) or not store.get("published"):
                raise ValueError("An approved, published plan is required. Discord cannot approve or publish a new plan.")
            poll(store, self.root, config, now, force_review=True)
            report = store.get("last_coach") or {}
            return (
                format_coach(report, "Coaching review")
                + "\n\n**Execution details**\n"
                "- Garmin/calendar evidence was refreshed for this guarded review.\n"
                "- Any applied changes are reported separately by the workflow.\n"
                "- Your next automatic poll remains in the daytime schedule."
            )
        _, draft = read_plan(self.root, config)
        context = build_context(
            store.get("activities", {}), store.get("recovery", {}),
            current_plan(store, draft, config), config, now, baseline_plan=draft,
        )
        add_user_context(store, context, now)
        context.update({
            "interaction_mode": "question", "question": text,
            "conversation": store.get("discord_conversation", [])[-8:] if context["agent_reports_current"] else [],
            "analyst_reports": sorted(
                store.get("analyses", {}).values(), key=lambda item: item["at"], reverse=True,
            )[:5] if context["agent_reports_current"] else [],
            "last_coach_report": store.get("last_coach") if context["agent_reports_current"] else None,
            "calendar_notice": "Cached plan only; no live Garmin/calendar refresh or write is authorized for questions.",
        })
        answer = run_agent(ROLES[role], context, self.root, config)
        if answer.get("changes"):
            raise IntegrationError("Question-only response proposed changes; rejected without calendar writes")
        # Refuse accidental secret leakage even if a future agent/prompt regression occurs.
        summary = answer["summary"]
        reply = format_analysis(answer, "Analyst's answer") if role == "analyst" else format_coach(answer, "Coach's answer")
        if any(os.environ.get(key) and os.environ[key] in reply for key in SECRET_VARS):
            raise IntegrationError("Reply contained a configured secret/identifier and was withheld")
        history = context["conversation"][-7:] + [
            {"at": now.isoformat(), "question": text, "answer": summary, "role": role}
        ]
        store.put("discord_conversation", history)
        return reply + (
            f"\n\n**Data & scope**\n- Cached evidence refreshed: {context['evidence_last_refreshed'] or 'never'}."
            "\n- No workouts changed; this was a question only."
        )


class CoachClient(discord.Client):
    def __init__(self, service: BotService) -> None:
        super().__init__(intents=discord.Intents.none(), allowed_mentions=discord.AllowedMentions.none())
        self.service = service
        self.tree = app_commands.CommandTree(self)
        self.busy = asyncio.Lock()
        guild = discord.Object(id=service.access.guild_id)

        @self.tree.command(name="ask", description="Ask the coach or analyst; never changes workouts", guild=guild)
        @app_commands.choices(role=[
            app_commands.Choice(name="Coach", value="coach"),
            app_commands.Choice(name="Workout analyst", value="analyst"),
        ])
        async def ask(
            interaction: discord.Interaction, question: app_commands.Range[str, 1, 1500],
            role: str = "coach",
        ) -> None:
            await self.dispatch_command(interaction, "ask", text=question, role=role)

        @self.tree.command(name="feedback", description="Save training feedback for coaching; no immediate changes", guild=guild)
        @app_commands.choices(category=[
            app_commands.Choice(name=item.title(), value=item) for item in sorted(CATEGORIES)
        ])
        async def feedback(
            interaction: discord.Interaction, text: app_commands.Range[str, 1, 1500],
            category: str = "other", days: app_commands.Range[int, 1, 30] = 7,
        ) -> None:
            await self.dispatch_command(interaction, "feedback", text=text, category=category, days=days)

        @self.tree.command(name="feedback_list", description="List your active coaching feedback", guild=guild)
        async def feedback_list(interaction: discord.Interaction) -> None:
            await self.dispatch_command(interaction, "feedback_list")

        @self.tree.command(name="forget_feedback", description="Remove feedback by ID or all; does not undo changes", guild=guild)
        async def forget_feedback(interaction: discord.Interaction, feedback_id: str) -> None:
            await self.dispatch_command(interaction, "forget_feedback", feedback_id=feedback_id)

        @self.tree.command(name="review", description="Explicitly request an immediate guarded coach review", guild=guild)
        async def review(interaction: discord.Interaction) -> None:
            await self.dispatch_command(interaction, "review")

        @self.tree.command(name="status", description="Check evidence freshness, plan approval, and last error", guild=guild)
        async def status(interaction: discord.Interaction) -> None:
            await self.dispatch_command(interaction, "status")

        @self.tree.command(name="metrics", description="Show numeric load, fitness/fatigue model and Garmin recovery; no AI", guild=guild)
        async def metrics(interaction: discord.Interaction) -> None:
            await self.dispatch_command(interaction, "metrics")

        @self.tree.command(name="prediction", description="Show race-based 5K, 10K and half-marathon estimates; no AI", guild=guild)
        async def prediction(interaction: discord.Interaction) -> None:
            await self.dispatch_command(interaction, "prediction")

    async def setup_hook(self) -> None:
        await self.tree.sync(guild=discord.Object(id=self.service.access.guild_id))

    async def on_ready(self) -> None:
        print("Discord coach connected; private slash commands are ready.", flush=True)
        config = load_config(self.service.root)
        # A separate status file avoids contention with an ongoing poll's database lock.
        status = self.service.root / config["state_directory"] / "discord-bot-ready.txt"
        status.write_text(datetime.now().astimezone().isoformat(), encoding="utf-8")

    async def dispatch_command(self, interaction: discord.Interaction, action: str, **kwargs: Any) -> None:
        if not self.service.access.permits(interaction.guild_id, interaction.channel_id, interaction.user.id):
            await interaction.response.send_message("Not authorized for this account/channel.", ephemeral=True)
            return
        if self.busy.locked():
            await interaction.response.send_message("Another command is running; retry after it finishes.", ephemeral=True)
            return
        async with self.busy:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if action == "review":
                await interaction.edit_original_response(content=(
                    "Review started: refreshing Garmin/calendar evidence, then running the guarded coach. "
                    "This may take several minutes. /review has no question field; use /ask for questions. "
                    "Applied workout changes are also reported by webhook."
                ))
            worker = asyncio.create_task(asyncio.to_thread(
                self.service.handle, action, guild_id=interaction.guild_id,
                channel_id=interaction.channel_id, user_id=interaction.user.id,
                request_id=str(interaction.id), **kwargs,
            ))
            try:
                elapsed = 0
                while action == "review" and not worker.done():
                    done, _ = await asyncio.wait({worker}, timeout=30)
                    if done:
                        break
                    elapsed += 30
                    if elapsed < 12 * 60:
                        try:
                            await interaction.edit_original_response(content=(
                                f"Review still running ({elapsed // 60}m {elapsed % 60}s). "
                                "Data refresh and AI analyses may take several minutes; "
                                "please do not submit duplicate reviews."
                            ))
                        except discord.HTTPException as exc:
                            print(f"Discord review progress delivery failed: HTTP {exc.status}", file=sys.stderr, flush=True)
                reply = await worker
                selected_reaction = (
                    await asyncio.to_thread(self.service.reaction_for, str(interaction.id))
                    if action in {"ask", "review"} else None
                )
            except Exception as exc:
                detail = str(exc) if isinstance(
                    exc, (ValueError, IntegrationError, PermissionError)
                ) else (
                    "Workflow busy; try again shortly." if isinstance(exc, RuntimeError) else
                    f"Internal {type(exc).__name__}; command failed. Check local bot logs."
                )
                print(f"Discord command failure ({action}): {type(exc).__name__}", file=sys.stderr, flush=True)
                reply = f"ERROR: {detail}"
                selected_reaction = None
            chunks = message_chunks(reply)
            for index, chunk in enumerate(chunks):
                embeds = (
                    [discord.Embed.from_dict(reaction_embed(selected_reaction))]
                    if selected_reaction is not None and not reply.startswith("ERROR:") and index == len(chunks) - 1
                    else []
                )
                try:
                    if action == "review" and index == 0:
                        await interaction.edit_original_response(
                            content=chunk, allowed_mentions=discord.AllowedMentions.none(),
                            embeds=embeds,
                        )
                    else:
                        await interaction.followup.send(
                            chunk, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
                            embeds=embeds,
                        )
                except discord.HTTPException as exc:
                    print(f"Discord command reply delivery failed ({action}): HTTP {exc.status}", file=sys.stderr, flush=True)
                    raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Private Discord slash-command coaching bot")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--check", action="store_true", help="Validate local setup without connecting")
    parser.add_argument("--parent-pid", type=int, help="Stop if the Windows task launcher exits")
    args = parser.parse_args(argv)
    try:
        access = Access.from_environment()
        token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("Configure DISCORD_BOT_TOKEN locally; never paste it into chat")
        config = load_config(args.root)
        if args.check:
            print("Local bot token/allowlist configuration present. No Discord login was attempted.")
            return 0
        # Only one gateway client may operate for this local workflow.
        with process_lock(args.root / config["state_directory"] / "discord-bot.lock"):
            client = CoachClient(BotService(args.root, access))
            if args.parent_pid is not None:
                watch_launcher(args.parent_pid)
            client.run(token, log_handler=None)
        return 0
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"Discord bot stopped: {detail}. Check token, invitation, permissions, and connectivity.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
