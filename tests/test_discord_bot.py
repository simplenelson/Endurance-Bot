from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord

from endurance_agent.app import ROOT, add_user_context, approval_hash, build_context, load_config
from endurance_agent.discord_bot import Access, BotService, CoachClient, validate_text, watch_launcher
from endurance_agent.integrations import IntegrationError, safe_environment
from endurance_agent.storage import Store
from endurance_agent.training import initial_plan


class DiscordBotTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "config.toml").write_text(
            (ROOT / "config.example.toml").read_text(encoding="utf-8"), encoding="utf-8",
        )
        self.config = load_config(self.root)
        self.raw = {"schema_version": 1, "workouts": [asdict(w) for w in initial_plan()]}
        (self.root / "training-plan.json").write_text(json.dumps(self.raw), encoding="utf-8")
        self.access = Access(123456789012345678, 223456789012345678, 323456789012345678)
        self.service = BotService(self.root, self.access)
        self.now = datetime(2026, 11, 8, 21, tzinfo=ZoneInfo(self.config["timezone"]))
        self.identity = {
            "guild_id": self.access.guild_id, "channel_id": self.access.channel_id,
            "user_id": self.access.user_id,
        }

    def tearDown(self):
        self.temp.cleanup()

    def handle(self, action, request_id="1", **kwargs):
        return self.service.handle(
            action, request_id=request_id, now=kwargs.pop("now", self.now), **self.identity, **kwargs,
        )

    def store(self):
        return Store(self.root / "state" / "workflow.sqlite")

    def test_exact_account_channel_guild_required_before_state_or_ai(self):
        for field in ("guild_id", "channel_id", "user_id"):
            identity = {**self.identity, field: None if field == "guild_id" else 999}
            with self.subTest(field=field), patch("endurance_agent.discord_bot.run_agent") as agent:
                with self.assertRaises(PermissionError):
                    self.service.handle("ask", request_id="1", text="Hello", **identity)
                agent.assert_not_called()
        self.assertFalse((self.root / "state").exists())

    def test_environment_allowlist_and_token_not_in_ai_environment(self):
        with patch.dict(os.environ, {
            "DISCORD_GUILD_ID": str(self.access.guild_id),
            "DISCORD_CHANNEL_ID": str(self.access.channel_id),
            "DISCORD_USER_ID": str(self.access.user_id), "DISCORD_BOT_TOKEN": "fake-secret-token",
        }):
            self.assertEqual(Access.from_environment(), self.access)
            self.assertNotIn("DISCORD_BOT_TOKEN", safe_environment())
            self.assertNotIn("DISCORD_USER_ID", safe_environment())
        with patch.dict(os.environ, {"DISCORD_USER_ID": "a-name"}):
            with self.assertRaises(ValueError):
                Access.from_environment()

    def test_feedback_no_ai_persists_expires_and_informs_context(self):
        with patch("endurance_agent.discord_bot.run_agent") as agent, patch("endurance_agent.discord_bot.poll") as poll:
            answer = self.handle("feedback", text="Legs feel sore after hills.", category="soreness", days=2)
            self.assertIn("No AI was called", answer)
            agent.assert_not_called()
            poll.assert_not_called()
        store = self.store()
        try:
            context = build_context({}, {}, initial_plan(), self.config, self.now)
            add_user_context(store, context, self.now)
            self.assertTrue(context["reported_caution"])
            self.assertEqual(context["athlete_feedback"][0]["text"], "Legs feel sore after hills.")
            self.assertTrue(store.get("coach_due"))
            add_user_context(store, context, self.now + timedelta(days=3))
            self.assertFalse(context["reported_caution"])
            self.assertEqual(context["athlete_feedback"], [])
            self.assertIn("Do not infer", context["subjective_checkins"])
            self.assertIn("solo half-marathon", context["program"]["purpose"])
        finally:
            store.close()

    def test_feedback_duplicate_and_deletion(self):
        first = self.handle("feedback", text="Cannot run Thursday", category="schedule")
        self.assertEqual(self.handle("feedback", text="Duplicate should not replace data"), first)
        self.assertIn("Cannot run Thursday", self.handle("feedback_list", request_id="2"))
        with self.assertRaises(ValueError):
            self.handle("forget_feedback", request_id="3", feedback_id="unknown")
        self.handle("forget_feedback", request_id="4", feedback_id="1")
        self.assertEqual(self.handle("feedback_list", request_id="5"), "No active feedback.")

    def test_sensitive_inputs_rejected_before_persistence(self):
        for text in (
            "", "a" * 1501, "https://discord.com/api/webhooks/123/private",
            "mail me at personal@example.com", "37.123456, -122.123456",
        ):
            with self.subTest(text=text[:30]), self.assertRaises(ValueError):
                validate_text(text)
        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "a-secret-bot-token"}):
            with self.assertRaises(ValueError):
                self.handle("feedback", text="I accidentally pasted a-secret-bot-token")

    @patch("endurance_agent.discord_bot.run_agent")
    def test_question_cached_context_history_and_no_calendar_or_plan_change(self, agent):
        agent.return_value = {"summary": "Keep easy runs controlled.", "rationale": [], "changes": []}
        store = self.store()
        try:
            store.put("last_success", "2026-11-08T19:00:00-08:00")
            store.put("current_plan", self.raw["workouts"])
        finally:
            store.close()
        with patch("endurance_agent.discord_bot.poll") as poll, patch("endurance_agent.app.Intervals") as calendar:
            answer = self.handle("ask", text="Why are my long runs easy?")
            self.assertIn("No workouts changed", answer)
            poll.assert_not_called()
            calendar.assert_not_called()
        supplied = agent.call_args.args[1]
        self.assertEqual(supplied["interaction_mode"], "question")
        self.assertIn("solo half-marathon", supplied["program"]["purpose"])
        self.assertEqual(supplied["evidence_last_refreshed"], "2026-11-08T19:00:00-08:00")
        store = self.store()
        try:
            self.assertEqual(store.get("current_plan"), self.raw["workouts"])
            self.assertEqual(len(store.get("discord_conversation")), 1)
            self.assertIsNone(store.get("athlete_feedback"))
        finally:
            store.close()
        self.assertEqual(self.handle("ask", text="Duplicate interaction"), answer)
        self.assertEqual(agent.call_count, 1)
        with self.assertRaisesRegex(ValueError, "15 seconds"):
            self.handle("ask", request_id="2", text="Another question")
        self.handle("ask", request_id="3", text="Follow up?", now=self.now + timedelta(seconds=16))
        self.assertEqual(len(agent.call_args.args[1]["conversation"]), 1)

    @patch("endurance_agent.discord_bot.run_agent")
    def test_question_rejects_proposed_actions_without_writes(self, agent):
        agent.return_value = {"summary": "Change it", "rationale": [], "changes": [{"id": "test"}]}
        with self.assertRaisesRegex(IntegrationError, "Question-only"):
            self.handle("ask", text="Make everything faster")
        store = self.store()
        try:
            self.assertIsNone(store.get("current_plan"))
            self.assertIsNone(store.get("pending_revision"))
            self.assertEqual(store.get("discord_conversation", []), [])
        finally:
            store.close()

    @patch("endurance_agent.discord_bot.run_agent")
    def test_question_never_exposes_bot_token_even_if_agent_regresses(self, agent):
        agent.return_value = {"summary": "a-secret-bot-token", "rationale": [], "changes": []}
        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "a-secret-bot-token"}):
            with self.assertRaisesRegex(IntegrationError, "withheld"):
                self.handle("ask", text="How is my training?")

    @patch("endurance_agent.discord_bot.run_agent")
    def test_question_includes_analyst_observations_and_limits_or_coach_rationale(self, agent):
        agent.return_value = {
            "summary": "Easy effort.", "observations": ["149 bpm and 68 F."],
            "limitations": ["No HR drift data."], "caution": False,
        }
        reply = self.handle("ask", text="How was my run?", role="analyst")
        self.assertIn("**What the data shows**\n- 149 bpm and 68 F.", reply)
        self.assertIn("**Limits & uncertainty**\n- No HR drift data.", reply)
        agent.return_value = {"summary": "Hold paces.", "rationale": ["No new comparable effort."], "changes": []}
        reply = self.handle("ask", request_id="2", text="Should I run faster?", now=self.now + timedelta(seconds=16))
        self.assertIn("**Why this decision**\n- No new comparable effort.", reply)

    @patch("endurance_agent.discord_bot.run_agent")
    def test_question_withholds_secrets_in_supporting_fields(self, agent):
        agent.return_value = {
            "summary": "Hold paces.", "rationale": ["a-secret-bot-token"], "changes": [],
        }
        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "a-secret-bot-token"}):
            with self.assertRaisesRegex(IntegrationError, "withheld"):
                self.handle("ask", text="Explain the reasoning.")

    @patch("endurance_agent.discord_bot.run_agent")
    def test_corrected_weather_excludes_bad_history_and_rotates_persisted_reply_gifs(self, agent):
        agent.return_value = {"summary": "Recorded temperature was 63 F.", "rationale": [], "changes": []}
        store = self.store()
        try:
            store.put_many({
                "agent_evidence_protocol": 2, "reaction_history": ["support"],
                "activities": {"42": {
                    "summary": {
                        "activity_id": "42", "type": "running", "start_time": "2026-11-08 07:00:00",
                        "distance_meters": 8046.72, "duration_seconds": 2925,
                    },
                    "detail": {"distance_meters": 8046.72},
                    "weather": {"temperature_celsius": 63, "wind_speed_mps": 3},
                }},
                "analyses": {"42": {"at": self.now.isoformat(), "summary": "145.4 F"}},
                "last_coach": {"summary": "Too hot."},
                "discord_conversation": [{"answer": "145.4 F"}],
                "discord_requests": {"11": {"action": "ask", "reply": "145.4 F"}},
                "current_plan": self.raw["workouts"],
                "approved_hash": approval_hash(self.raw, self.config),
            })
        finally:
            store.close()
        first_reply = self.handle("ask", text="What was the temperature?")
        context = agent.call_args.args[1]
        self.assertEqual(context["recent_details"][0]["weather"]["temperature_fahrenheit"], 63)
        self.assertEqual(context["conversation"], [])
        self.assertEqual(context["analyst_reports"], [])
        self.assertIsNone(context["last_coach_report"])
        first_gif = self.service.reaction_for("1")
        self.assertNotEqual(first_gif, "support")
        self.handle("ask", request_id="2", text="Tell me more.", now=self.now + timedelta(seconds=16))
        second_gif = self.service.reaction_for("2")
        self.assertNotEqual(first_gif, second_gif)
        self.assertEqual(self.handle("ask", text="Duplicate"), first_reply)
        self.assertEqual(self.service.reaction_for("1"), first_gif)
        stale = self.handle("ask", request_id="11", text="Retry old interaction.")
        self.assertIn("superseded", stale)
        self.assertNotIn("145.4", stale)
        self.assertIsNone(self.service.reaction_for("11"))
        self.assertEqual(agent.call_count, 2)
        store = self.store()
        try:
            self.assertEqual(store.get("approved_hash"), approval_hash(self.raw, self.config))
            self.assertEqual(store.get("current_plan"), self.raw["workouts"])
        finally:
            store.close()

    @patch("endurance_agent.discord_bot.poll")
    def test_review_requires_existing_approval_and_publication(self, poll):
        with self.assertRaisesRegex(ValueError, "approved, published"):
            self.handle("review")
        poll.assert_not_called()
        store = self.store()
        try:
            store.put_many({
                "approved_hash": approval_hash(self.raw, self.config), "published": True,
                "last_coach": {"at": self.now.isoformat(), "summary": "Hold steady.", "rationale": ["Recovery is the priority."]},
            })
        finally:
            store.close()
        reply = self.handle("review", request_id="2", now=self.now + timedelta(seconds=16))
        self.assertIn("Hold steady", reply)
        self.assertIn("**Why this decision**\n- Recovery is the priority.", reply)
        self.assertTrue(poll.call_args.kwargs["force_review"])
        self.assertEqual(poll.call_count, 1)
        self.assertEqual(self.handle("review", request_id="2"), reply)
        self.assertEqual(poll.call_count, 1)

    @patch("endurance_agent.discord_bot.poll")
    def test_failed_or_interrupted_review_is_not_replayed(self, poll):
        store = self.store()
        try:
            store.put_many({
                "approved_hash": approval_hash(self.raw, self.config), "published": True,
            })
        finally:
            store.close()
        poll.side_effect = IntegrationError("Garmin temporarily unavailable")
        with self.assertRaises(IntegrationError):
            self.handle("review")
        self.assertIn("Command failed", self.handle("review"))
        self.assertEqual(poll.call_count, 1)
        store = self.store()
        try:
            store.put("discord_requests", {"99": {"at": self.now.isoformat(), "action": "review"}})
        finally:
            store.close()
        self.assertIn("did not complete", self.handle("review", request_id="99"))
        self.assertEqual(poll.call_count, 1)

    def test_status_uses_no_ai_and_does_not_authorize_unapproved_plan(self):
        with patch("endurance_agent.discord_bot.run_agent") as agent:
            result = self.handle("status")
            self.assertIn("Plan approved: False", result)
            self.assertIn("publishing enabled: False", result)
            agent.assert_not_called()

    def test_metrics_and_predictions_use_no_ai_or_calendar_refresh(self):
        with (
            patch("endurance_agent.discord_bot.run_agent") as agent,
            patch("endurance_agent.discord_bot.poll") as poll,
        ):
            metrics = self.handle("metrics")
            prediction = self.handle("prediction", request_id="2")
        self.assertIn("Fitness CTL:", metrics)
        self.assertIn("Cached Garmin refresh: never", metrics)
        self.assertIn("No AI calls or calendar changes", metrics)
        self.assertIn("Race equivalence", prediction)
        agent.assert_not_called()
        poll.assert_not_called()

    def test_launcher_monitor_stops_orphan_bot_and_reports_handle_failure(self):
        kernel = MagicMock()
        kernel.OpenProcess.return_value = 123
        kernel.WaitForSingleObject.return_value = 0
        with (
            patch("endurance_agent.discord_bot.ctypes.WinDLL", return_value=kernel, create=True),
            patch("endurance_agent.discord_bot.sys.platform", "win32"),
            patch("endurance_agent.discord_bot.threading.Thread") as thread,
        ):
            watch_launcher(1234)
            self.assertTrue(thread.call_args.kwargs["daemon"])
            with patch("endurance_agent.discord_bot.os._exit") as terminate:
                thread.call_args.kwargs["target"]()
            terminate.assert_called_once_with(1)
            kernel.CloseHandle.assert_called_once_with(123)
            kernel.OpenProcess.return_value = None
            with self.assertRaises(OSError):
                watch_launcher(1234)

    def test_command_schemas_are_guild_scoped_with_no_message_content_intent(self):
        client = CoachClient(self.service)
        self.assertEqual(client.intents.value, 0)
        self.assertEqual(client.tree.get_commands(), [])
        commands = client.tree.get_commands(guild=discord.Object(id=self.access.guild_id))
        self.assertEqual({command.name for command in commands}, {
            "ask", "feedback", "feedback_list", "forget_feedback", "review", "status", "metrics", "prediction",
        })

    def test_discord_adapter_defers_then_sends_private_no_mention_reply(self):
        client = CoachClient(self.service)
        interaction = MagicMock()
        interaction.guild_id = self.access.guild_id
        interaction.channel_id = self.access.channel_id
        interaction.user.id = self.access.user_id
        interaction.id = 123
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        asyncio.run(client.dispatch_command(interaction, "status"))
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertTrue(interaction.followup.send.call_args.kwargs["ephemeral"])
        self.assertFalse(interaction.followup.send.call_args.kwargs["allowed_mentions"].everyone)

    def test_discord_adapter_rejects_unauthorized_before_defer_or_service(self):
        client = CoachClient(self.service)
        interaction = MagicMock()
        interaction.guild_id = self.access.guild_id
        interaction.channel_id = 999
        interaction.user.id = self.access.user_id
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        asyncio.run(client.dispatch_command(interaction, "status"))
        interaction.response.send_message.assert_awaited_once()
        interaction.response.defer.assert_not_called()

    def test_review_adapter_replaces_progress_with_result_without_repeating_work(self):
        client = CoachClient(self.service)
        interaction = MagicMock()
        interaction.guild_id = self.access.guild_id
        interaction.channel_id = self.access.channel_id
        interaction.user.id = self.access.user_id
        interaction.id = 456
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        interaction.followup.send = AsyncMock()
        with (
            patch.object(self.service, "handle", return_value="Guarded review completed.") as handle,
            patch.object(self.service, "reaction_for", return_value="support"),
        ):
            asyncio.run(client.dispatch_command(interaction, "review"))
        handle.assert_called_once()
        self.assertIn("Review started", interaction.edit_original_response.call_args_list[0].kwargs["content"])
        self.assertEqual(
            interaction.edit_original_response.call_args_list[-1].kwargs["content"],
            "Guarded review completed.",
        )
        self.assertEqual(len(interaction.edit_original_response.call_args_list[-1].kwargs["embeds"]), 1)
        interaction.followup.send.assert_not_awaited()

    def test_long_ai_replies_preserve_text_and_put_only_one_gif_on_final_chunk(self):
        reply = "**Decision**\n\nHold quality paces.\n\n**Evidence**\n" + "\n".join(
            f"- Comparison {index}: 149 bpm at 9:40/mi, 68 F; no measured fitness gain."
            for index in range(60)
        )
        for action in ("ask", "review"):
            with self.subTest(action=action):
                client = CoachClient(self.service)
                interaction = MagicMock()
                interaction.guild_id = self.access.guild_id
                interaction.channel_id = self.access.channel_id
                interaction.user.id = self.access.user_id
                interaction.id = 458
                interaction.response.defer = AsyncMock()
                interaction.edit_original_response = AsyncMock()
                interaction.followup.send = AsyncMock()
                with (
                    patch.object(self.service, "handle", return_value=reply) as handle,
                    patch.object(self.service, "reaction_for", return_value="support"),
                ):
                    asyncio.run(client.dispatch_command(interaction, action))
                handle.assert_called_once()
                messages = []
                embeds = []
                if action == "review":
                    first = interaction.edit_original_response.call_args.kwargs
                    messages.append(first["content"])
                    embeds.append(first["embeds"])
                for call in interaction.followup.send.call_args_list:
                    messages.append(call.args[0])
                    embeds.append(call.kwargs["embeds"])
                    self.assertTrue(call.kwargs["ephemeral"])
                self.assertEqual("".join(messages), reply)
                self.assertTrue(all(len(message) <= 1900 for message in messages))
                self.assertEqual(sum(len(items) for items in embeds), 1)
                self.assertEqual(len(embeds[-1]), 1)

    def test_review_progress_updates_do_not_cancel_or_repeat_worker(self):
        async def run():
            client = CoachClient(self.service)
            interaction = MagicMock()
            interaction.guild_id = self.access.guild_id
            interaction.channel_id = self.access.channel_id
            interaction.user.id = self.access.user_id
            interaction.id = 457
            interaction.response.defer = AsyncMock()
            interaction.edit_original_response = AsyncMock()
            interaction.followup.send = AsyncMock()
            original_wait = asyncio.wait
            calls = 0
            async def fast_wait(tasks, timeout):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return set(), tasks
                return await original_wait(tasks, timeout=timeout)
            with (
                patch.object(self.service, "handle", return_value="Done") as handle,
                patch.object(self.service, "reaction_for", return_value="support"),
                patch("endurance_agent.discord_bot.asyncio.wait", side_effect=fast_wait),
            ):
                await client.dispatch_command(interaction, "review")
            handle.assert_called_once()
            contents = [call.kwargs["content"] for call in interaction.edit_original_response.call_args_list]
            self.assertTrue(any("still running" in content for content in contents))
            self.assertEqual(contents[-1], "Done")
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
