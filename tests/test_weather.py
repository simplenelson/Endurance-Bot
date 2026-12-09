from __future__ import annotations

import copy
import tempfile
import tomllib
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from endurance_agent.app import ROOT, build_context, migrate_agent_evidence
from endurance_agent.integrations import (
    AGENT_EVIDENCE_PROTOCOL, IntegrationError, normalize_activity_weather, normalize_garmin_weather,
)
from endurance_agent.presentation import display_evidence
from endurance_agent.storage import Store


class WeatherTest(unittest.TestCase):
    def test_pinned_mcp_fahrenheit_and_mph_are_not_converted_again(self):
        raw = {
            "temperature_celsius": 63, "apparent_temperature_celsius": 61,
            "wind_speed_mps": 3, "humidity_percent": 70, "wind_direction_degrees": 180,
        }
        before = copy.deepcopy(raw)
        weather = normalize_garmin_weather(raw)
        self.assertEqual(raw, before)
        self.assertEqual(weather["temperature_fahrenheit"], 63)
        self.assertEqual(weather["apparent_temperature_fahrenheit"], 61)
        self.assertEqual(weather["wind_speed_mph"], 3)
        self.assertNotIn("temperature_celsius", weather)
        self.assertEqual(display_evidence(weather), weather)
        self.assertEqual(normalize_garmin_weather(weather), weather)
        self.assertEqual(display_evidence({"temperature_celsius": 20})["temperature_fahrenheit"], 68)

    def test_weather_gaps_are_explicit_and_invalid_values_are_rejected(self):
        self.assertEqual(normalize_garmin_weather({"unavailable": "No weather"})["unavailable"], "No weather")
        self.assertIsNone(normalize_garmin_weather({"temperature_celsius": None})["temperature_fahrenheit"])
        for raw in (
            [], {"temperature_celsius": "63"}, {"temperature_celsius": True},
            {"temperature_celsius": float("nan")}, {"temperature_fahrenheit": 145.4},
            {"wind_speed_mps": -1},
            {"temperature_celsius": 63, "temperature_fahrenheit": 63},
            {"unit_mapping_version": 2},
        ):
            with self.subTest(raw=raw), self.assertRaises(IntegrationError):
                normalize_garmin_weather(raw)

    def activity(self):
        return {
            "summary": {
                "activity_id": "42", "type": "running", "start_time": "2026-10-30 07:00:00",
                "distance_meters": 8046.72, "duration_seconds": 2925, "avg_hr_bpm": 145,
            },
            "detail": {"distance_meters": 8046.72, "duration_seconds": 2925, "avg_hr_bpm": 145},
            "weather": {"temperature_celsius": 63, "apparent_temperature_celsius": 61, "wind_speed_mps": 3},
        }

    def test_context_repairs_legacy_weather_without_changing_training_measurements(self):
        config = tomllib.loads((ROOT / "config.example.toml").read_text(encoding="utf-8"))
        activities = {"42": self.activity()}
        original = copy.deepcopy(activities)
        context = build_context(
            activities, {}, [], config, datetime(2026, 10, 30, 12, tzinfo=ZoneInfo(config["timezone"])),
        )
        supplied = display_evidence(context)["recent_details"][0]
        self.assertEqual(supplied["weather"]["temperature_fahrenheit"], 63)
        self.assertEqual(supplied["weather"]["wind_speed_mph"], 3)
        self.assertEqual(supplied["detail"]["distance_miles"], 5)
        self.assertEqual(activities, original)
        self.assertEqual(normalize_activity_weather(activities)["42"]["detail"], original["42"]["detail"])

    def test_migration_supersedes_bad_prose_but_preserves_plan_approval_and_dedup(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "state.sqlite")
            try:
                store.put_many({
                    "agent_evidence_protocol": 2,
                    "activities": {"42": self.activity()},
                    "analyses": {"42": {"summary": "145.4 F"}},
                    "analyzed": {"42": "old"}, "last_coach": {"summary": "Too hot."},
                    "discord_conversation": [{"answer": "145.4 F"}],
                    "discord_requests": {"1": {"action": "ask", "reply": "145.4 F"}},
                    "approved_hash": "unchanged", "current_plan": [{"id": "untouched"}],
                    "pace_history": {"interval": {"day": "unchanged"}}, "published": True,
                })
                now = datetime(2026, 10, 30, 12, tzinfo=ZoneInfo("America/Los_Angeles"))
                store.enqueue("activity-42-old", "145.4 F", now, reaction="support")
                store.enqueue("admin-message", "Calendar safety notice", now)
                migrate_agent_evidence(store)
                self.assertEqual(store.get("activities")["42"]["weather"]["temperature_fahrenheit"], 63)
                self.assertEqual(store.get("agent_evidence_protocol"), AGENT_EVIDENCE_PROTOCOL)
                self.assertEqual(store.get("analyses"), {})
                self.assertEqual(store.get("discord_conversation"), [])
                self.assertIsNone(store.get("last_coach"))
                self.assertTrue(store.get("coach_due"))
                self.assertTrue(store.get("discord_requests")["1"]["evidence_superseded"])
                self.assertEqual(store.get("approved_hash"), "unchanged")
                self.assertEqual(store.get("current_plan"), [{"id": "untouched"}])
                self.assertEqual(store.get("pace_history"), {"interval": {"day": "unchanged"}})
                self.assertTrue(store.get("published"))
                queued = dict(store.db.execute("SELECT key,message FROM outbox"))
                self.assertNotIn("145.4", queued["activity-42-old"])
                self.assertIn("superseded", queued["activity-42-old"])
                self.assertEqual(queued["admin-message"], "Calendar safety notice")
                count = store.db.execute("SELECT count(*) FROM audit").fetchone()[0]
                migrate_agent_evidence(store)
                self.assertEqual(store.db.execute("SELECT count(*) FROM audit").fetchone()[0], count)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
