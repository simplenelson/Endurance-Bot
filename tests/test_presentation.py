from __future__ import annotations

import copy
import unittest

from endurance_agent.presentation import (
    bullets, display_evidence, format_analysis, format_coach, message_chunks,
)


class PresentationTest(unittest.TestCase):
    def test_weather_conversion_known_temperatures_and_wind(self):
        for celsius, fahrenheit in ((0, 32), (20, 68), (-40, -40), (-5.5, 22.1), (12.3, 54.14)):
            with self.subTest(celsius=celsius):
                result = display_evidence({
                    "weather": {
                        "temperature_celsius": celsius,
                        "apparent_temperature_celsius": celsius,
                        "wind_speed_mps": 5,
                        "humidity_percent": 65,
                        "wind_direction_degrees": 180,
                    },
                })["weather"]
                self.assertAlmostEqual(result["temperature_fahrenheit"], fahrenheit)
                self.assertAlmostEqual(result["apparent_temperature_fahrenheit"], fahrenheit)
                self.assertAlmostEqual(result["wind_speed_mph"], 11.184681, places=5)
                self.assertEqual(result["humidity_percent"], 65)
                self.assertEqual(result["wind_direction_degrees"], 180)
                self.assertNotIn("temperature_celsius", result)

    def test_nested_conversion_preserves_source_and_does_not_double_convert(self):
        source = {
            "recent_details": [{
                "detail": {"distance_meters": 1609.344, "elevation_gain_meters": 100},
                "weather": {"temperature_celsius": 20, "wind_speed_mps": 0},
            }],
            "plan": [{"miles": 6, "pace_offset_seconds": -10}],
            "athlete": {"lthr_bpm": 170},
        }
        original = copy.deepcopy(source)
        converted = display_evidence(source)
        self.assertEqual(source, original)
        self.assertEqual(display_evidence(converted), converted)
        self.assertEqual(converted["recent_details"][0]["detail"]["distance_miles"], 1)
        self.assertAlmostEqual(converted["recent_details"][0]["detail"]["elevation_gain_feet"], 328.083989, places=5)
        self.assertEqual(converted["plan"], original["plan"])
        self.assertEqual(converted["athlete"], original["athlete"])
        self.assertEqual(converted["recent_details"][0]["weather"]["wind_speed_mph"], 0)

    def test_missing_and_unknown_units_are_not_invented(self):
        self.assertEqual(
            display_evidence({"temperature_celsius": None, "temperature": 12, "unavailable": "No weather"}),
            {"temperature_fahrenheit": None, "temperature": 12, "unavailable": "No weather"},
        )
        for value in ("20", "unknown", True, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "unit conversion"):
                display_evidence({"temperature_celsius": value})
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            display_evidence({"temperature_celsius": 20, "temperature_fahrenheit": 60})

    def test_analysis_exposes_evidence_uncertainty_and_caution(self):
        report = {
            "summary": "Easy effort; no new fitness claim.",
            "observations": ["149 bpm at 9:40/mi.", "68 F and 328 ft climbing: not a flat/cool comparison."],
            "limitations": ["Only average HR; no drift estimate."],
            "caution": True,
        }
        rendered = format_analysis(report)
        self.assertIn("**What the data shows**\n- 149 bpm at 9:40/mi.", rendered)
        self.assertIn("- 68 F and 328 ft", rendered)
        self.assertIn("**Limits & uncertainty**\n- Only average HR", rendered)
        self.assertIn("Progression caution is active", rendered)
        for field in ("observations", "limitations"):
            for item in report[field]:
                self.assertIn(item, rendered)
        self.assertNotIn("guardrail", format_analysis({**report, "caution": False}))

    def test_coach_keeps_rationale_without_inventing_application_status(self):
        rendered = format_coach({
            "summary": "Hold quality paces.",
            "rationale": ["ATL 40.7 is modeled load, not physiological fatigue.", "Need a new comparable effort."],
            "changes": [],
        })
        self.assertIn("**Coaching feedback**", rendered)
        self.assertIn("**Why this decision**\n- ATL 40.7", rendered)
        self.assertIn("- Need a new comparable effort.", rendered)
        self.assertNotIn("Applied", rendered)

    def test_bullets_handle_existing_markers_multiline_and_blank_items(self):
        self.assertEqual(
            bullets(["- First", "* Second\nSupporting detail.", "", "Third"]),
            "- First\n- Second\n  Supporting detail.\n- Third",
        )

    def test_chunks_prefer_paragraphs_and_preserve_every_character(self):
        message = "**Evidence**\n- 149 bpm, 68 F.\n\n**Reasoning**\n- Hold quality paces."
        chunks = message_chunks(message, 40)
        self.assertEqual(chunks[0], "**Evidence**\n- 149 bpm, 68 F.\n\n")
        self.assertEqual("".join(chunks), message)
        self.assertTrue(all(len(chunk) <= 40 for chunk in chunks))

    def test_chunks_use_bullet_boundaries_before_words_or_hard_splitting(self):
        for message in (
            "- 149 bpm\n- 9:40/mi\n- 68 F\n",
            "A long scientific paragraph with important numbers 149 and 68. " * 120,
            "x" * 5000,
        ):
            with self.subTest(message=message[:20]):
                chunks = message_chunks(message, 23)
                self.assertEqual("".join(chunks), message)
                self.assertTrue(all(0 < len(chunk) <= 23 for chunk in chunks))
        with self.assertRaises(ValueError):
            message_chunks("Invalid limit", 0)


if __name__ == "__main__":
    unittest.main()
