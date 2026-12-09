from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from endurance_agent.integrations import IntegrationError, send_discord
from endurance_agent.reactions import REACTIONS, REACTION_RECENT_COUNT, choose_reaction, reaction_embed
from endurance_agent.storage import Store


class ReactionTest(unittest.TestCase):
    def test_curated_embeds_use_fixed_urls_and_label_decoration(self):
        for kind in REACTIONS:
            with self.subTest(kind=kind):
                embed = reaction_embed(kind)
                self.assertTrue(embed["image"]["url"].startswith("https://media.giphy.com/media/"))
                self.assertTrue(embed["image"]["url"].endswith("/giphy.gif"))
                self.assertIn("Not training evidence", embed["footer"]["text"])
                self.assertIn("https://giphy.com/gifs/", embed["url"])
        with self.assertRaises(ValueError):
            reaction_embed("https://untrusted.example/image.gif")

    @patch("endurance_agent.integrations.requests.post")
    def test_webhook_keeps_scientific_text_and_attaches_one_embed_to_last_chunk(self, post):
        post.return_value = SimpleNamespace(ok=True)
        message = "Scientific evidence and limitations. " * 130
        with patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/123/private"}):
            send_discord(message, reaction="support")
        payloads = [call.kwargs["json"] for call in post.call_args_list]
        self.assertEqual("".join(payload["content"] for payload in payloads), message)
        self.assertTrue(all(len(payload["content"]) <= 1900 for payload in payloads))
        self.assertEqual(sum("embeds" in payload for payload in payloads), 1)
        self.assertEqual(payloads[-1]["embeds"], [reaction_embed("support")])
        self.assertTrue(all(payload["allowed_mentions"] == {"parse": []} for payload in payloads))

    @patch("endurance_agent.integrations.requests.post")
    def test_plain_failures_have_no_gif_and_invalid_reaction_never_posts(self, post):
        post.return_value = SimpleNamespace(ok=True)
        with patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/123/private"}):
            send_discord("Workflow failure: unavailable.")
            self.assertNotIn("embeds", post.call_args.kwargs["json"])
            with self.assertRaises(ValueError):
                send_discord("Do not transmit this", reaction="untrusted")
        self.assertEqual(post.call_count, 1)

    def test_old_outbox_migration_preserves_pending_text_and_plain_delivery(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.sqlite"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE outbox (key TEXT PRIMARY KEY, message TEXT NOT NULL, urgent INTEGER NOT NULL, sent_at TEXT, created_at TEXT NOT NULL)")
            db.execute("INSERT INTO outbox VALUES ('old','Original scientific report',0,NULL,'2026-10-30T08:00:00')")
            db.commit()
            db.close()
            store = Store(path)
            try:
                sender = Mock()
                now = datetime(2026, 10, 30, 8, tzinfo=ZoneInfo("America/Los_Angeles"))
                store.flush(now, {"quiet_start": 22, "quiet_end": 7}, sender)
                sender.assert_called_once_with("[2026-10-30T08:00]\nOriginal scientific report")
            finally:
                store.close()

    def test_reaction_is_persisted_through_reopen_retry_and_deduplication(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.sqlite"
            now = datetime(2026, 10, 30, 8, tzinfo=ZoneInfo("America/Los_Angeles"))
            config = {"quiet_start": 22, "quiet_end": 7}
            store = Store(path)
            store.enqueue("analysis", "Unchanged report", now, reaction="support")
            store.enqueue("analysis", "Duplicate report", now, reaction="logged")
            store.close()
            store = Store(path)
            try:
                sender = Mock(side_effect=IntegrationError("offline"))
                with self.assertRaises(IntegrationError):
                    store.flush(now, config, sender)
                selected = store.db.execute("SELECT reaction_choice FROM outbox WHERE key='analysis'").fetchone()[0]
                history = store.get("reaction_history")
                store.close()
                store = Store(path)
                sender.side_effect = None
                self.assertEqual(store.flush(now, config, sender), 1)
                sender.assert_called_with("[2026-10-30T08:00]\nUnchanged report", reaction=selected)
                self.assertEqual(store.get("reaction_history"), history)
                self.assertEqual(store.flush(now, config, sender), 0)
            finally:
                store.close()

    def test_pool_rotates_across_bot_webhook_restart_and_quiet_queue(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.sqlite"
            now = datetime(2026, 10, 30, 8, tzinfo=ZoneInfo("America/Los_Angeles"))
            config = {"quiet_start": 22, "quiet_end": 7}
            selected = []
            for index in range(60):
                store = Store(path)
                try:
                    if index % 2:
                        current = store.next_reaction("support")
                        self.assertNotEqual(current, "logged")
                    else:
                        before = store.get("reaction_history", [])
                        store.enqueue(str(index), "Scientific report", now, reaction="logged")
                        self.assertEqual(store.get("reaction_history", []), before)
                        self.assertEqual(store.flush(now.replace(hour=23), config, Mock()), 0)
                        sender = Mock()
                        self.assertEqual(store.flush(now, config, sender), 1)
                        current = sender.call_args.kwargs["reaction"]
                    self.assertNotIn(current, selected[-REACTION_RECENT_COUNT:])
                    selected.append(current)
                finally:
                    store.close()
            self.assertGreaterEqual(len(set(selected)), REACTION_RECENT_COUNT + 1)

    def test_categories_and_history_are_validated_without_silent_fallbacks(self):
        with self.assertRaises(ValueError):
            choose_reaction("unknown", [])
        with self.assertRaises(ValueError):
            choose_reaction("support", ["unknown"])
        self.assertNotEqual(choose_reaction("support", ["support"]), "support")


if __name__ == "__main__":
    unittest.main()
