from __future__ import annotations

import copy
import math
import tomllib
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from endurance_agent.app import build_context, summarize_training
from endurance_agent.metrics import (
    calculate_metrics, garmin_recovery, metrics_text, prediction_text, race_predictions,
    recovery_context, trimp, validate_metrics_config, workout_load,
)

ROOT = Path(__file__).resolve().parent.parent


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.config = tomllib.loads((ROOT / "config.example.toml").read_text(encoding="utf-8"))
        self.config["athlete"].update(max_hr_estimate=190, resting_hr_reported=50)
        self.config["metrics"] = {"trimp_model": "male", "race_results": []}
        self.today = date(2026, 10, 30)

    def activity(self, day=None, **detail):
        data = {"duration_seconds": 3600, "distance_meters": 10000, "avg_hr_bpm": 150, **detail}
        return {
            "summary": {
                "type": "running", "start_time": (day or self.today).isoformat() + " 07:00:00",
                **data,
            },
            "detail": data.copy(),
        }

    def test_published_trimp_coefficients_and_proxy(self):
        reserve = (150 - 50) / (190 - 50)
        self.assertAlmostEqual(trimp(3600, 150, 50, 190, "male"), 60 * reserve * .64 * math.exp(1.92 * reserve))
        self.assertAlmostEqual(trimp(3600, 150, 50, 190, "female"), 60 * reserve * .86 * math.exp(1.67 * reserve))
        self.assertAlmostEqual(trimp(3600, 150, 50, 190, "hrr_minutes"), 60 * reserve)

    def test_invalid_hr_and_duration_are_not_load_or_silent_clamps(self):
        for value in (None, True, float("nan"), float("inf"), 0, -1):
            with self.subTest(value=value):
                self.assertIsNone(trimp(value, 150, 50, 190, "male"))
                self.assertIsNone(trimp(3600, value, 50, 190, "male"))
        self.assertIsNone(trimp(3600, 191, 50, 190, "male"))
        self.assertIsNone(trimp(3600, 49, 50, 190, "male"))

    def test_lap_load_uses_complete_duration_weighted_estimates(self):
        activity = self.activity(avg_hr_bpm=145)
        activity["splits"] = {"laps": [
            {"duration_seconds": 1800, "avg_hr_bpm": 120},
            {"duration_seconds": 1800, "avg_hr_bpm": 170},
        ]}
        load = workout_load(activity, self.config)
        expected = trimp(1800, 120, 50, 190, "male") + trimp(1800, 170, 50, 190, "male")
        self.assertAlmostEqual(load["load"], expected, places=2)
        self.assertIn("lap-average", load["method"])
        self.assertGreater(load["load"], trimp(3600, 145, 50, 190, "male"))

    def test_partial_or_invalid_laps_fall_back_explicitly_to_average(self):
        for laps in (
            [{"duration_seconds": 1800, "avg_hr_bpm": 150}],
            [{"duration_seconds": 3600, "avg_hr_bpm": None}],
            [{"duration_seconds": 3600, "avg_hr_bpm": 250}],
            [None],
        ):
            with self.subTest(laps=laps):
                activity = self.activity()
                activity["splits"] = {"laps": laps}
                load = workout_load(activity, self.config)
                self.assertEqual(load["method"], "whole-activity average HR estimate")
                self.assertIn("not used", load["limitation"])
                self.assertAlmostEqual(load["load"], trimp(3600, 150, 50, 190, "male"), places=2)

    def test_missing_load_not_reported_as_zero_and_garmin_load_not_mixed(self):
        activity = self.activity(avg_hr_bpm=None, training_load=80)
        load = workout_load(activity, self.config)
        self.assertIsNone(load["load"])
        self.assertEqual(load["garmin_training_load"], 80)
        metrics = calculate_metrics({"missing": activity}, {}, self.config, self.today)
        self.assertIsNone(metrics["fitness_ctl"])
        self.assertIsNone(metrics["fatigue_atl"])
        self.assertIsNone(metrics["form_tsb"])
        self.assertEqual(metrics["coverage"]["recent_missing_ids"], ["missing"])
        self.assertIn("None", metrics_text(metrics))

    def test_exact_exponential_updates_and_start_of_day_form(self):
        activity = self.activity(day=self.today - timedelta(days=1))
        load = workout_load(activity, self.config)["load"]
        metrics = calculate_metrics({"one": activity}, {}, self.config, self.today)
        ctl_first = (1 - math.exp(-1 / 42)) * load
        atl_first = (1 - math.exp(-1 / 7)) * load
        self.assertEqual(metrics["fitness_ctl"], round(ctl_first * math.exp(-1 / 42), 2))
        self.assertEqual(metrics["fatigue_atl"], round(atl_first * math.exp(-1 / 7), 2))
        self.assertEqual(metrics["form_tsb"], round(ctl_first - atl_first, 2))
        self.assertEqual(metrics["daily"][0]["form_tsb"], 0)
        self.assertTrue(metrics["warmup_incomplete"])

    def test_same_day_sports_sum_and_no_future_activity_is_included(self):
        run = self.activity()
        bike = self.activity()
        bike["summary"]["type"] = "cycling"
        future = self.activity(day=self.today + timedelta(days=1))
        load = workout_load(run, self.config)["load"]
        metrics = calculate_metrics({"run": run, "bike": bike, "future": future}, {}, self.config, self.today)
        self.assertEqual(metrics["daily"][-1]["load"], round(2 * load, 2))
        self.assertEqual(set(metrics["workouts"]), {"run", "bike"})

    def test_review_60_days_but_older_history_initializes_fitness(self):
        recent = self.activity(day=self.today - timedelta(days=59))
        prior = self.activity(day=self.today - timedelta(days=60))
        old = self.activity(day=self.today - timedelta(days=150))
        metrics = calculate_metrics({"recent": recent, "prior": prior, "old": old}, {}, self.config, self.today)
        self.assertEqual(set(metrics["workouts"]), {"recent"})
        self.assertEqual(len(metrics["daily"]), 60)
        self.assertFalse(metrics["warmup_incomplete"])
        self.assertEqual(metrics["history_days"], 151)
        self.assertGreater(metrics["fitness_ctl"], 0)
        context = build_context(
            {"recent": recent, "prior": prior, "old": old}, {}, [], self.config,
            datetime(2026, 10, 30, 8, tzinfo=ZoneInfo(self.config["timezone"])),
        )
        self.assertEqual(context["review_days"], 60)
        self.assertEqual(len(context["recent_details"]), 1)
        self.assertEqual(context["recent_details"][0], recent)
        self.assertEqual(len(summarize_training({"recent": recent, "prior": prior}, self.today)["recent_activity_summaries"]), 1)

    def test_60_day_context_does_not_truncate_to_ten_workouts(self):
        activities = {str(day): self.activity(day=self.today - timedelta(days=day)) for day in range(60)}
        context = build_context(
            activities, {}, [], self.config, datetime(2026, 10, 30, 8, tzinfo=ZoneInfo(self.config["timezone"])),
        )
        self.assertEqual(len(context["recent_details"]), 60)
        self.assertEqual(len(context["training"]["recent_activity_summaries"]), 60)

    def test_empty_data_has_no_invented_scores(self):
        metrics = calculate_metrics({}, {}, self.config, self.today)
        self.assertIsNone(metrics["fitness_ctl"])
        self.assertEqual(metrics["coverage"]["recent_workouts"], 0)
        self.assertFalse(metrics["race_prediction"]["available"])

    def test_riegel_uses_dated_trial_and_marks_stale(self):
        race = {"day": "2026-08-01", "distance_meters": 5000, "seconds": 1500}
        self.config["metrics"]["race_results"] = [race]
        result = race_predictions(self.config, self.today)
        self.assertEqual(result["baseline_age_days"], 90)
        self.assertTrue(result["stale"])
        self.assertEqual(result["predictions"]["10K"]["seconds"], round(1500 * (10000 / 5000) ** 1.06))
        self.assertEqual(result["predictions"]["half_marathon"]["seconds"], round(1500 * (21097.5 / 5000) ** 1.06))
        self.assertEqual(result["predictions"]["5K"]["sensitivity_seconds"], [1500, 1500])
        self.assertLess(result["predictions"]["10K"]["sensitivity_seconds"][0], result["predictions"]["10K"]["sensitivity_seconds"][1])
        text = prediction_text(result)
        self.assertIn("25:00", text)
        self.assertIn("STALE", text)
        self.assertIn("not a confidence interval", text)
        self.assertIn("not a goal-date forecast", text)

    def test_future_race_is_not_used_and_latest_measured_race_selected(self):
        self.config["metrics"]["race_results"] = [
            {"day": "2026-08-01", "distance_meters": 5000, "seconds": 1500},
            {"day": "2026-10-25", "distance_meters": 10000, "seconds": 3000},
            {"day": "2027-01-24", "distance_meters": 21097.5, "seconds": 6000},
        ]
        result = race_predictions(self.config, self.today)
        self.assertEqual(result["baseline"]["day"], "2026-10-25")
        self.assertEqual(result["predictions"]["10K"]["seconds"], 3000)
        self.assertFalse(result["stale"])

    def test_no_dated_race_does_not_infer_prediction_from_easy_workouts(self):
        self.assertFalse(race_predictions(self.config, self.today)["available"])
        metrics = calculate_metrics({"fast": self.activity(avg_hr_bpm=170)}, {}, self.config, self.today)
        self.assertFalse(metrics["race_prediction"]["available"])

    def test_garmin_recovery_reports_source_dates_and_baseline_counts(self):
        recovery = {
            "2026-10-29": {
                "stats": {"restingHeartRate": 50},
                "hrv": {"hrvSummary": {"lastNightAvg": 40, "weeklyAvg": 42}},
                "sleep": {"dailySleepDTO": {"sleepTimeSeconds": 28000}},
                "readiness": [{"score": 60}],
            },
            "2026-10-28": {"stats": {"restingHeartRate": 52}, "readiness": {"score": 50}},
            "2026-10-31": {"stats": {"restingHeartRate": 999}},
        }
        result = garmin_recovery(recovery, self.today)
        self.assertEqual(result["resting_hr_bpm"], {
            "value": 50, "day": "2026-10-29", "age_days": 1,
            "date_basis": "Garmin daily record date",
            "prior_28_day_mean": 52.0, "prior_28_day_count": 1,
        })
        self.assertEqual(result["hrv_last_night_ms"]["value"], 40)
        self.assertEqual(result["sleep_seconds"]["value"], 28000)
        self.assertEqual(result["training_readiness"]["values"], [60])
        self.assertIsNone(result["vo2max_estimate_ml_kg_min"]["value"])

    def test_garmin_vo2max_is_labeled_estimate_and_readiness_zero_is_valid(self):
        recovery = {self.today.isoformat(): {
            "training_status": {"mostRecentVO2Max": {"generic": {"vo2MaxPreciseValue": 45.2}}},
            "readiness": {"score": 0},
        }}
        result = garmin_recovery(recovery, self.today)
        self.assertEqual(result["vo2max_estimate_ml_kg_min"]["value"], 45.2)
        self.assertEqual(result["training_readiness"]["values"], [0])

    def test_vo2max_uses_measurement_date_not_refresh_date_and_deduplicates(self):
        recovery = {
            day: {"training_status": {"mostRecentVO2Max": {"generic": {
                "calendarDate": "2026-10-20", "vo2MaxPreciseValue": 45.2,
            }}}}
            for day in ("2026-10-28", "2026-10-29", "2026-10-30")
        }
        result = garmin_recovery(recovery, self.today)["vo2max_estimate_ml_kg_min"]
        self.assertEqual(result["day"], "2026-10-20")
        self.assertEqual(result["age_days"], 10)
        self.assertEqual(result["prior_28_day_count"], 0)
        self.assertIn("measurement date", result["date_basis"])

    def test_recovery_context_preserves_all_60_days_and_missing_data_without_raw_arrays(self):
        recovery = {
            (self.today - timedelta(days=offset)).isoformat(): {
                "stats": {"restingHeartRate": 50, "largeUnusedArray": list(range(1000))},
                "hrv": {"unavailable": "No data returned"},
            }
            for offset in range(61)
        }
        result = recovery_context(recovery, self.today)
        self.assertEqual(len(result), 60)
        latest = result[self.today.isoformat()]
        self.assertEqual(latest["measurements"]["resting_hr_bpm"]["value"], 50)
        self.assertIn("hrv_last_night_ms", latest["missing"])
        self.assertEqual(latest["unavailable"]["hrv"], "No data returned")
        self.assertNotIn("largeUnusedArray", str(result))

    def test_metrics_configuration_invalid_values_fail_explicitly(self):
        for setting in ([], {"trimp_model": "unknown"}, {"race_results": {}}, {"race_results": [{"day": 3, "distance_meters": 5000, "seconds": 1500}]}, {"race_results": [{"day": "2026-10-29", "distance_meters": float("nan"), "seconds": 1500}]}):
            config = copy.deepcopy(self.config)
            config["metrics"] = setting
            with self.subTest(setting=setting), self.assertRaises(ValueError):
                validate_metrics_config(config)
        config = copy.deepcopy(self.config)
        config["athlete"]["max_hr_estimate"] = config["athlete"]["resting_hr_reported"]
        with self.assertRaises(ValueError):
            validate_metrics_config(config)


if __name__ == "__main__":
    unittest.main()
