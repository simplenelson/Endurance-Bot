from __future__ import annotations

import copy
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from endurance_agent.app import (
    ROOT, approval_hash, build_context, load_config, main, notify_applied_revision,
    poll, recovery_coverage, require_approval,
)
from endurance_agent.calendar import sync_calendar
from endurance_agent.integrations import (
    AGENT_EVIDENCE_PROTOCOL, IntegrationError, Intervals, add_elevation, fetch_garmin, parse_mcp_result,
    parse_agent_output, run_agent, sanitize, send_discord,
)
from endurance_agent.storage import Store
from endurance_agent.presentation import display_evidence
from endurance_agent.training import (
    END, MILE, PACE_BANDS, START, Workout, apply_changes, digest, initial_plan,
    pace_label, render, validate_pace_adaptation, validate_plan, validate_remaining_load,
)


class FakeCalendar:
    def __init__(self) -> None:
        self.data = {}
        self.created = 0
        self.updated = 0
        self.deleted = 0

    def events(self):
        return copy.deepcopy(list(self.data.values()))

    def create(self, payload):
        self.created += 1
        event = {
            "id": self.created, "uid": f"server-assigned-{self.created}",
            **payload, "workout_doc": {"parsed": True},
        }
        self.data[event["id"]] = event
        return copy.deepcopy(event)

    def update(self, event_id, payload):
        self.updated += 1
        self.data[event_id].update(payload)
        return copy.deepcopy(self.data[event_id])

    def delete(self, event_id):
        self.deleted += 1
        del self.data[event_id]

    def request(self, method, suffix):
        return copy.deepcopy(self.data.get(int(suffix[1:])))


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        (root / "config.toml").write_text(
            (ROOT / "config.example.toml").read_text(encoding="utf-8"), encoding="utf-8",
        )
        self.config = load_config(root)
        self.plan = initial_plan()
        self.now = datetime(2026, 11, 8, 12, tzinfo=ZoneInfo(self.config["timezone"]))
        self.store = Store(Path(self.temp.name) / "test.sqlite")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def change(self, workout, **changes):
        return asdict(replace(workout, **changes))

    def apply(self, changes, **kwargs):
        return apply_changes(
            self.plan, changes, self.config, kwargs.pop("now", self.now),
            kwargs.pop("protected", set()), kwargs.pop("progression", True), **kwargs,
        )

    def test_exact_plan_shape_and_measured_caps(self):
        validate_plan(self.plan, self.config)
        totals = []
        for week in range(11):
            begin = START + timedelta(days=7 * week)
            runs = [w for w in self.plan if w.running and 0 <= (datetime.fromisoformat(w.day).date() - begin).days < 7]
            totals.append(sum(w.miles for w in runs))
            self.assertLessEqual(len(runs), 6)
            self.assertLessEqual(sum(w.quality for w in runs), 2)
            self.assertLessEqual(sum(w.miles for w in runs), 45)
            for workout in runs:
                if datetime.fromisoformat(workout.day).weekday() < 5:
                    self.assertLessEqual(workout.miles, 6)
                if workout.quality and workout.template not in {"time_trial", "hm_long_intro", "hm_long_progression"}:
                    self.assertLessEqual(workout.miles, 6)
                self.assertLessEqual(workout.miles, 14)
                rendered_miles = sum(float(x) for x in re.findall(
                    r"(?m)^- (?:Warm Up |Cool Down )?(\d+(?:\.\d+)?)mi(?:\s|$)",
                    render(workout, self.config),
                ))
                self.assertAlmostEqual(rendered_miles, workout.miles)
        self.assertEqual(totals, [14, 23, 30, 33, 37, 31, 40, 42, 44, 33, 27])
        self.assertFalse(any(w.quality and w.day <= "2026-11-22" for w in self.plan))
        tt = next(w for w in self.plan if w.template == "time_trial")
        self.assertEqual(tt.day, END.isoformat())
        self.assertIn("13.109379mi", render(tt, self.config))
        self.assertNotIn("/mi Pace", render(tt, self.config))

    def test_approved_hm_revision_has_distinct_work_and_exact_distances(self):
        workouts = {w.id: w for w in self.plan}
        expected = {
            "w07-d2": ("half_mile_intervals", 6),
            "w07-d4": ("easy", 6),
            "w07-d6": ("hm_long_intro", 12),
            "w08-d6": ("long", 13),
            "w09-d4": ("easy", 6),
            "w09-d6": ("hm_long_progression", 14),
        }
        for workout_id, (template, miles) in expected.items():
            with self.subTest(workout_id=workout_id):
                workout = workouts[workout_id]
                self.assertEqual((workout.template, workout.miles), (template, miles))
        for workout_id, distances in (
            ("w07-d6", [4, 1, 1, 1, 5]),
            ("w09-d6", [5, 1.5, 1, 1.5, 5]),
        ):
            workout = workouts[workout_id]
            text = render(workout, self.config)
            self.assertEqual(
                [float(x) for x in re.findall(
                    r"(?m)^- (?:Warm Up |Cool Down )?(\d+(?:\.\d+)?)mi(?:\s|$)", text,
                )],
                distances,
            )
            self.assertTrue(workout.quality)
            self.assertIn("entire run easy", text)
            self.assertIn("near-date recovery review", text)
            self.assertIn("not medical clearance", text)
            self.assertNotIn("/mi Pace", text)
            self.assertEqual(pace_label(workout), "conditional HM effort; otherwise easy")
            with self.assertRaisesRegex(ValueError, "Only paced"):
                Workout.parse({**asdict(workout), "pace_offset_seconds": -1})

    def test_hm_long_runs_count_as_quality_and_cannot_expand_to_other_dates(self):
        friday = next(w for w in self.plan if w.id == "w07-d4")
        with self.assertRaisesRegex(ValueError, "quality-session ceiling"):
            self.apply([self.change(friday, template="cruise_tempo")])
        ordinary_long = next(w for w in self.plan if w.id == "w08-d6")
        with self.assertRaisesRegex(ValueError, "approved HM long-run date"):
            validate_plan([replace(ordinary_long, template="hm_long_intro")], self.config)
        hm = next(w for w in self.plan if w.id == "w07-d6")
        with self.assertRaisesRegex(ValueError, "approved HM long-run date"):
            validate_plan([replace(hm, day="2026-11-15")], self.config)
        with self.assertRaisesRegex(ValueError, "ceiling"):
            validate_plan([replace(hm, miles=15)], self.config)
        config = copy.deepcopy(self.config)
        config["limits"]["weekday_miles"] = 8
        with self.assertRaisesRegex(ValueError, "Quality session distance ceiling"):
            validate_plan([replace(friday, template="cruise_tempo", miles=7)], config)
        with self.assertRaisesRegex(ValueError, "separation"):
            validate_plan(self.plan, self.config, {hm.id: "2026-12-23T12:00:00"})

    def test_hm_easy_fallback_is_allowed_without_progression_even_in_freeze(self):
        hm = next(w for w in self.plan if w.id == "w07-d6")
        now = datetime.fromisoformat(f"{hm.day}T06:00:00").replace(tzinfo=self.now.tzinfo)
        result = self.apply([self.change(hm, template="long")], now=now, progression=False)
        easy = next(w for w in result if w.id == hm.id)
        self.assertFalse(easy.quality)
        with self.assertRaisesRegex(ValueError, "evidence"):
            apply_changes(
                [easy], [asdict(hm)], self.config, self.now, set(), False,
            )
        with self.assertRaisesRegex(ValueError, "24 hours"):
            apply_changes([easy], [asdict(hm)], self.config, now, set(), True)
        with self.assertRaisesRegex(ValueError, "edited/completed"):
            self.apply([self.change(hm, template="long")], protected={hm.id})

    def test_hm_context_and_calendar_preserve_conditional_prescriptions(self):
        context = build_context({}, {}, self.plan, self.config, self.now)
        self.assertIn("hm_long_intro", context["templates"])
        self.assertIn("hm_long_progression", context["templates"])
        self.assertIn("entirely easy", context["program"]["hm_long_runs"])
        client = FakeCalendar()
        subset = [w for w in self.plan if w.id in {"w07-d6", "w09-d6"}]
        sync_calendar(self.store, client, subset, self.config, self.now, True)
        sync_calendar(self.store, client, subset, self.config, self.now, True)
        self.assertEqual((client.created, client.updated), (2, 0))
        for event in client.data.values():
            self.assertIn("near-date recovery review", event["description"])
            self.assertNotIn("/mi Pace", event["description"])

    def test_hr_targets_use_lthr_not_max_hr(self):
        self.config["athlete"]["lthr_bpm"] = 170
        w = next(w for w in self.plan if w.template == "easy")
        self.assertIn("135-151 bpm", render(w, self.config))
        self.assertIn("Lower bounds are not minimum effort", render(w, self.config))
        w = replace(w, template="recovery")
        self.assertIn("128-144 bpm", render(w, self.config))

    def test_native_lthr_targets_preserve_approved_bpm_endpoints(self):
        for lt, targets in (
            (160, (("easy", (126, 142)), ("recovery", (120, 135)))),
            (170, (("easy", (135, 151)), ("recovery", (128, 144)))),
        ):
            self.config["athlete"]["lthr_bpm"] = lt
            for template, expected in targets:
                with self.subTest(lthr=lt, template=template):
                    workout = next(w for w in self.plan if w.template == template)
                    text = render(workout, self.config)
                    match = re.search(r"(?m)^- .*?(\d+\.\d+)-(\d+\.\d+)% LTHR$", text)
                    self.assertIsNotNone(match)
                    actual = [float(endpoint) * lt / 100 for endpoint in match.groups()]
                    for bpm, target in zip(actual, expected):
                        self.assertAlmostEqual(bpm, target, places=5)

    def test_quality_paces_are_exactly_fifteen_seconds_faster(self):
        original_bands = {
            "reintro": ("7:35", "7:55"),
            "short_intervals": ("7:25", "7:45"),
            "half_mile_intervals": ("7:35", "7:55"),
            "mile_intervals": ("7:45", "8:00"),
            "short_tempo": ("8:10", "8:25"),
            "cruise_tempo": ("8:05", "8:20"),
            "continuous_tempo": ("8:05", "8:20"),
            "tuneup": ("7:35", "7:55"),
        }
        for template, original in original_bands.items():
            with self.subTest(template=template):
                workout = next(w for w in self.plan if w.template == template)
                bands = re.findall(r"(\d+:\d{2})-(\d+:\d{2})/mi Pace", render(workout, self.config))
                self.assertTrue(bands)
                for band in bands:
                    for old, new in zip(original, band):
                        old_minutes, old_seconds = map(int, old.split(":"))
                        new_minutes, new_seconds = map(int, new.split(":"))
                        self.assertEqual(
                            old_minutes * 60 + old_seconds - new_minutes * 60 - new_seconds, 15,
                        )
                self.assertIn("at the athlete's request", workout.payload(self.config)["description"])

    def test_invalid_shapes_and_nonfinite_values_rejected(self):
        w = self.plan[1]
        for bad in (float("nan"), float("inf"), True, -1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Workout.parse({**asdict(w), "miles": bad})
        with self.assertRaises(ValueError):
            Workout.parse({**asdict(w), "extra": "ignore"})

    def pace_activities(self, now):
        return {
            str(index): {
                "summary": {
                    "activity_id": str(index), "type": "running",
                    "start_time": (now - timedelta(days=days)).isoformat(),
                    "distance_meters": 4 * MILE, "duration_seconds": 2000,
                },
                "detail": {"distance_meters": 4 * MILE, "duration_seconds": 2000, "avg_hr_bpm": 150},
            }
            for index, days in enumerate((2, 4, 7))
        }

    def test_quality_paces_faster_slower_hold_leave_hr_steps_unchanged(self):
        for template in PACE_BANDS:
            w = next(w for w in self.plan if w.template == template)
            for offset in (-10, 0, 15):
                with self.subTest(template=template, offset=offset):
                    changed = replace(w, pace_offset_seconds=offset)
                    text = render(changed, self.config)
                    self.assertIn(pace_label(changed) + " Pace", text)
                    self.assertEqual(
                        re.findall(r"\d+\.\d+-\d+\.\d+% LTHR", text),
                        re.findall(r"\d+\.\d+-\d+\.\d+% LTHR", render(w, self.config)),
                    )
                    for actual, baseline in zip(pace_label(changed).removesuffix("/mi").split("-"), PACE_BANDS[template]):
                        minutes, seconds = map(int, actual.split(":"))
                        self.assertEqual(minutes * 60 + seconds, baseline + offset)

    def test_pace_offset_schema_and_legacy_omission_preserve_existing_target(self):
        w = next(w for w in self.plan if w.id == "w04-d2")
        legacy = {key: value for key, value in asdict(w).items() if key != "pace_offset_seconds"}
        self.assertEqual(Workout.parse(legacy).pace_offset_seconds, 0)
        old = replace(w, pace_offset_seconds=15)
        held = apply_changes([old], [legacy], self.config, self.now, set(), False)
        self.assertEqual(held, [old])
        for invalid in (True, 1.5, "10", None, -1000, 2000):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Workout.parse({**asdict(w), "pace_offset_seconds": invalid})
        for template in ("easy", "recovery", "long", "rest", "bike", "time_trial"):
            with self.subTest(template=template), self.assertRaisesRegex(ValueError, "Only paced"):
                Workout.parse({**asdict(w), "template": template, "pace_offset_seconds": -1})

    def test_faster_paces_obey_step_evidence_freeze_and_protected_guards(self):
        w = next(w for w in self.plan if w.id == "w04-d2")
        change = self.change(w, pace_offset_seconds=-10)
        with self.assertRaisesRegex(ValueError, "objective evidence"):
            self.apply([change], progression=False)
        with self.assertRaisesRegex(ValueError, "10 seconds"):
            self.apply([self.change(w, pace_offset_seconds=-11)])
        with self.assertRaisesRegex(ValueError, "pace and mileage"):
            self.apply([self.change(w, pace_offset_seconds=-5, miles=w.miles + .5)])
        with self.assertRaisesRegex(ValueError, "24 hours"):
            self.apply([change], now=datetime(2026, 12, 1, 12, tzinfo=self.now.tzinfo))
        with self.assertRaisesRegex(ValueError, "Manually edited"):
            self.apply([change], protected={w.id})
        for workout_id in ("w06-d4", "w10-d4"):
            guarded = next(x for x in self.plan if x.id == workout_id)
            with self.subTest(workout_id=workout_id), self.assertRaisesRegex(ValueError, "deload/taper"):
                self.apply([self.change(guarded, pace_offset_seconds=-5)])

    def test_slowing_and_holding_do_not_require_progression_or_pace_cooldown(self):
        w = next(w for w in self.plan if w.id == "w04-d2")
        now = datetime(2026, 12, 1, 12, tzinfo=self.now.tzinfo)
        changed = self.apply([self.change(w, pace_offset_seconds=15)], now=now, progression=False)
        history = {"interval": {"at": now.isoformat(), "evidence_ids": ["old1", "old2"]}}
        self.assertEqual(validate_pace_adaptation(self.plan, changed, {}, {}, history, now), history)
        self.assertEqual(validate_pace_adaptation(self.plan, self.plan, {}, {}, history, now), history)

    def test_faster_family_revision_batches_workouts_and_cannot_ratchet_hourly(self):
        now = datetime(2026, 11, 24, 12, tzinfo=self.now.tzinfo)
        changes = [
            self.change(w, pace_offset_seconds=-10)
            for w in self.plan if w.id in {"w04-d2", "w05-d2"}
        ]
        candidate = self.apply(changes)
        activities = self.pace_activities(now)
        history = validate_pace_adaptation(
            self.plan, candidate, activities, {"interval": ["0", "1"]}, {}, now,
        )
        self.assertEqual(set(history), {"interval"})
        second = [replace(w, pace_offset_seconds=-20) if w.id in {"w04-d2", "w05-d2"} else w for w in candidate]
        with self.assertRaisesRegex(ValueError, "7 days"):
            validate_pace_adaptation(candidate, second, activities, {"interval": ["0", "1"]}, history, now + timedelta(hours=1))
        with self.assertRaisesRegex(ValueError, "7 days"):
            validate_pace_adaptation(candidate, second, activities, {"interval": ["0", "1"]}, history, now + timedelta(days=7, seconds=-1))

    def test_next_faster_review_needs_seven_days_and_new_performance(self):
        now = datetime(2026, 11, 24, 12, tzinfo=self.now.tzinfo)
        w = next(w for w in self.plan if w.id == "w05-d2")
        first = [replace(w, pace_offset_seconds=-10)]
        second = [replace(w, pace_offset_seconds=-20)]
        activities = self.pace_activities(now)
        history = validate_pace_adaptation([w], first, activities, {"interval": ["0", "1"]}, {}, now)
        later = now + timedelta(days=7)
        with self.assertRaisesRegex(ValueError, "new evidence"):
            validate_pace_adaptation(first, second, activities, {"interval": ["0", "1"]}, history, later)
        activities["new"] = copy.deepcopy(activities["0"])
        activities["new"]["summary"]["start_time"] = (later - timedelta(days=1)).isoformat()
        updated = validate_pace_adaptation(first, second, activities, {"interval": ["1", "new"]}, history, later)
        self.assertEqual(updated["interval"]["at"], later.isoformat())
        self.assertEqual(history["interval"]["at"], now.isoformat())

    def test_tempo_and_interval_pace_cooldowns_are_independent(self):
        now = datetime(2026, 11, 24, 12, tzinfo=self.now.tzinfo)
        history = {"interval": {"at": now.isoformat(), "evidence_ids": ["0", "1"]}}
        w = next(w for w in self.plan if w.id == "w04-d4")
        updated = validate_pace_adaptation(
            [w], [replace(w, pace_offset_seconds=-5)], self.pace_activities(now),
            {"tempo": ["0", "1"]}, history, now,
        )
        self.assertEqual(set(updated), {"interval", "tempo"})

    def test_faster_paces_require_recent_distinct_measured_running_evidence(self):
        now = datetime(2026, 11, 24, 12, tzinfo=self.now.tzinfo)
        w = next(w for w in self.plan if w.id == "w04-d2")
        candidate = [replace(w, pace_offset_seconds=-5)]
        for ids in ([], ["0"], ["0", "0"], ["0", "unknown"]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                validate_pace_adaptation([w], candidate, self.pace_activities(now), {"interval": ids}, {}, now)
        for modification in ("same_day", "old", "future", "cycling", "no_detail", "no_hr", "nan_hr"):
            activities = self.pace_activities(now)
            activity = activities["1"]
            if modification == "same_day":
                activity["summary"]["start_time"] = activities["0"]["summary"]["start_time"]
            elif modification in {"old", "future"}:
                activity["summary"]["start_time"] = (now + timedelta(days=-29 if modification == "old" else 1)).isoformat()
            elif modification == "cycling":
                activity["summary"]["type"] = "cycling"
            elif modification == "no_detail":
                activity["detail"] = None
            else:
                activity["detail"]["avg_hr_bpm"] = None if modification == "no_hr" else float("nan")
            with self.subTest(modification=modification), self.assertRaises(ValueError):
                validate_pace_adaptation([w], candidate, activities, {"interval": ["0", "1"]}, {}, now)
        for day in ("2026-11-22", "2026-12-15", "2027-01-11"):
            guarded = datetime.fromisoformat(day).replace(tzinfo=now.tzinfo)
            with self.subTest(day=day), self.assertRaisesRegex(ValueError, "recovery, deload, or taper"):
                validate_pace_adaptation([w], candidate, {}, {"interval": ["0", "1"]}, {}, guarded)

    def test_pace_updates_publish_idempotently_and_manual_deletion_clears_offset(self):
        w = next(w for w in self.plan if w.id == "w04-d2")
        client = FakeCalendar()
        sync_calendar(self.store, client, [w], self.config, self.now, True)
        changed = replace(w, pace_offset_seconds=-10)
        sync_calendar(self.store, client, [changed], self.config, self.now, True)
        sync_calendar(self.store, client, [changed], self.config, self.now, True)
        self.assertEqual((client.created, client.updated), (1, 1))
        self.assertIn(pace_label(changed) + " Pace", client.data[1]["description"])
        del client.data[1]
        effective, protected, _, _ = sync_calendar(self.store, client, [changed], self.config, self.now, False)
        self.assertEqual((effective[0].template, effective[0].pace_offset_seconds), ("rest", 0))
        validate_plan(effective, self.config)
        self.assertIn(w.id, protected)

    def test_progression_and_manual_protection(self):
        w = next(w for w in self.plan if w.id == "w03-d1")
        with self.assertRaisesRegex(ValueError, "objective evidence"):
            self.apply([self.change(w, miles=5)], progression=False)
        with self.assertRaisesRegex(ValueError, "Manually edited"):
            self.apply([self.change(w, miles=3)], protected={w.id})
        with self.assertRaisesRegex(ValueError, "increase ceiling"):
            self.apply([self.change(w, miles=6)])

    def test_completed_recipe_copy_does_not_block_or_replace_mapped_future_workout(self):
        workout = next(w for w in self.plan if w.id == "w07-d2")
        client = FakeCalendar()
        sync_calendar(self.store, client, [workout], self.config, self.now, True)
        original_id = self.store.get("calendar_mappings")[workout.id]["remote_id"]
        now = datetime(2026, 11, 27, 12, tzinfo=self.now.tzinfo)
        copied = client.create({
            **workout.payload(self.config),
            "start_date_local": "2026-11-27T07:00:00", "paired_activity_id": "completed-copy",
        })
        changed = replace(workout, pace_offset_seconds=15)
        _, protected, _, safe = sync_calendar(
            self.store, client, [changed], self.config, now, True,
        )
        self.assertTrue(safe)
        self.assertNotIn(workout.id, protected)
        self.assertEqual(client.data[copied["id"]], copied)
        self.assertEqual(client.data[original_id]["description"], render(changed, self.config))
        self.assertEqual(self.store.get("calendar_mappings")[workout.id]["remote_id"], original_id)
        self.assertEqual(client.deleted, 0)

    def test_duplicate_future_or_unpaired_calendar_events_still_block_writes(self):
        workout = next(w for w in self.plan if w.id == "w07-d2")
        client = FakeCalendar()
        sync_calendar(self.store, client, [workout], self.config, self.now, True)
        copied = client.create(workout.payload(self.config))
        now = datetime(2026, 11, 27, 12, tzinfo=self.now.tzinfo)
        for start, paired in (
            ("2026-12-23T07:00:00", None),
            ("2026-12-23T07:00:00", "future-pair"),
            ("2026-11-27T07:00:00", None),
        ):
            client.data[copied["id"]].update(start_date_local=start, paired_activity_id=paired)
            with self.subTest(start=start, paired=paired):
                with self.assertRaisesRegex(IntegrationError, "Duplicate managed"):
                    sync_calendar(self.store, client, [workout], self.config, now, True)
        self.assertEqual((client.updated, client.deleted), (0, 0))

    def test_reduced_easy_miles_can_be_restored_only_under_existing_guards(self):
        now = datetime(2026, 11, 24, 12, tzinfo=self.now.tzinfo)
        reduced = [
            replace(w, template="easy", miles=3, pace_offset_seconds=0)
            if w.id == "w03-d4" else w for w in self.plan
        ]
        workout = next(w for w in reduced if w.id == "w03-d4")
        change = self.change(workout, miles=4)
        result = apply_changes(reduced, [change], self.config, now, set(), True)
        self.assertEqual(next(w for w in result if w.id == workout.id).miles, 4)
        validate_remaining_load(result, {}, self.config, now)
        for allowed, protected, review_time, message in (
            (False, set(), now, "objective evidence"),
            (True, {workout.id}, now, "Manually edited"),
            (True, set(), now + timedelta(days=2), "24 hours"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                apply_changes(reduced, [change], self.config, review_time, protected, allowed)
        with self.assertRaisesRegex(ValueError, "increase ceiling"):
            apply_changes(
                reduced, [self.change(workout, miles=5)], self.config, now, set(), True,
            )

    def test_coach_context_preserves_baseline_when_current_plan_was_reduced(self):
        now = datetime(2026, 11, 24, 12, tzinfo=self.now.tzinfo)
        reduced = [
            replace(w, template="easy", miles=3, pace_offset_seconds=0)
            if w.id == "w03-d4" else w for w in self.plan
        ]
        # The loaded draft, not a regenerated default, is the review baseline.
        baseline = [replace(w, miles=4.5) if w.id == "w03-d4" else w for w in self.plan]
        context = build_context({}, {}, reduced, self.config, now, baseline_plan=baseline)
        current = next(w for w in context["plan"] if w["id"] == "w03-d4")
        original = next(w for w in context["baseline_plan"] if w["id"] == "w03-d4")
        self.assertEqual((current["miles"], original["miles"]), (3, 4.5))
        self.assertFalse(context["recovery_coverage"]["sufficient_for_progression_review"])

    def test_freeze_allows_only_reduction(self):
        w = next(w for w in self.plan if w.id == "w03-d1")
        now = datetime(2026, 11, 23, 12, tzinfo=self.now.tzinfo)
        result = self.apply([self.change(w, miles=3)], now=now)
        self.assertEqual(next(x for x in result if x.id == w.id).miles, 3)
        with self.assertRaisesRegex(ValueError, "24 hours"):
            self.apply([self.change(w, miles=5)], now=now)
        with self.assertRaisesRegex(ValueError, "24 hours"):
            self.apply([self.change(w, day="2026-11-26")], now=now)

    def test_no_doubles_quality_during_recovery_or_taper_increase(self):
        easy = next(w for w in self.plan if w.id == "w03-d1")
        with self.assertRaisesRegex(ValueError, "doubles"):
            self.apply([self.change(easy, day="2026-11-25")])
        recovery = next(w for w in self.plan if w.id == "w02-d2")
        with self.assertRaisesRegex(ValueError, "recovery"):
            self.apply([self.change(recovery, template="reintro", miles=4.5)])
        taper = next(w for w in self.plan if w.id == "w10-d1")
        with self.assertRaisesRegex(ValueError, "deload/taper"):
            self.apply([self.change(taper, miles=5)])
        quality = next(w for w in self.plan if w.id == "w05-d2")
        with self.assertRaisesRegex(ValueError, "ceiling"):
            self.apply([self.change(quality, miles=7)])

    def test_manual_move_uses_actual_clock_for_quality_separation(self):
        wed = next(w for w in self.plan if w.id == "w03-d2")
        # Wednesday 20:00 -> Friday 07:00 is only 35 hours.
        with self.assertRaisesRegex(ValueError, "separation"):
            validate_plan(self.plan, self.config, {wed.id: "2026-11-25T20:00:00"})
        friday = next(w for w in self.plan if w.id == "w03-d4")
        result = self.apply(
            [self.change(friday, template="easy")],
            protected={wed.id}, manual_starts={wed.id: "2026-11-25T20:00:00"},
        )
        self.assertEqual(next(w for w in result if w.id == friday.id).template, "easy")

    def test_approval_is_bound_to_plan_and_configuration(self):
        raw = {"workouts": [asdict(w) for w in self.plan]}
        with self.assertRaises(ValueError):
            require_approval(self.store, raw, self.config)
        self.store.put("approved_hash", approval_hash(raw, self.config))
        require_approval(self.store, raw, self.config)
        changed = copy.deepcopy(self.config)
        changed["athlete"]["lthr_bpm"] = 169
        with self.assertRaises(ValueError):
            require_approval(self.store, raw, changed)

    def test_actual_mileage_is_counted_in_remaining_week(self):
        now = datetime(2027, 1, 5, 20, tzinfo=self.now.tzinfo)
        actual = {"1": {"summary": {
            "type": "running", "start_time": "2027-01-05 07:00:00",
            "distance_meters": 10 * MILE,
        }}}
        with self.assertRaisesRegex(ValueError, "Actual plus remaining"):
            validate_remaining_load(self.plan, actual, self.config, now)
        reduced = [
            replace(w, miles=3) if w.id == "w09-d3" else w for w in self.plan
        ]
        validate_remaining_load(reduced, actual, self.config, now)

    def test_calendar_read_only_and_idempotent_publication(self):
        client = FakeCalendar()
        subset = [w for w in self.plan if w.id == "w03-d1"]
        sync_calendar(self.store, client, subset, self.config, self.now, False)
        self.assertEqual(client.created, 0)
        sync_calendar(self.store, client, subset, self.config, self.now, True)
        sync_calendar(self.store, client, subset, self.config, self.now, True)
        self.assertEqual((client.created, client.updated, client.deleted), (1, 0, 0))

    def test_publication_retry_adopts_written_external_id_without_duplicate(self):
        client = FakeCalendar()
        subset = [w for w in self.plan if w.id == "w03-d1"]
        client.create(subset[0].payload(self.config))
        sync_calendar(self.store, client, subset, self.config, self.now, True)
        self.assertEqual(client.created, 1)

    def test_manual_move_and_deletion_are_never_overwritten(self):
        client = FakeCalendar()
        subset = [w for w in self.plan if w.id == "w03-d1"]
        sync_calendar(self.store, client, subset, self.config, self.now, True)
        client.data[1]["start_date_local"] = "2026-11-26T10:00:00"
        effective, protected, starts, _ = sync_calendar(
            self.store, client, subset, self.config, self.now, True,
        )
        self.assertEqual(effective[0].day, "2026-11-26")
        self.assertIn(subset[0].id, protected)
        self.assertEqual(starts[subset[0].id], "2026-11-26T10:00:00")
        self.assertEqual(client.updated, 0)
        del client.data[1]
        sync_calendar(self.store, client, subset, self.config, self.now, True)
        self.assertEqual(client.created, 1)

    def test_manual_prescription_and_unrelated_runs_block_writes(self):
        client = FakeCalendar()
        subset = [w for w in self.plan if w.id == "w03-d1"]
        sync_calendar(self.store, client, subset, self.config, self.now, True)
        client.data[1]["description"] = "User-edited workout with unknown dose"
        with self.assertRaisesRegex(IntegrationError, "dose"):
            sync_calendar(self.store, client, subset, self.config, self.now, True)
        self.assertEqual(client.updated, 0)
        client = FakeCalendar()
        client.data[99] = {
            "id": 99, "type": "Run", "category": "WORKOUT",
            "start_date_local": "2026-11-25T07:00:00",
        }
        with self.assertRaisesRegex(IntegrationError, "dose"):
            sync_calendar(self.store, client, subset, self.config, self.now, True)
        self.assertEqual(client.created, 0)

    def test_cancellation_and_restart_are_idempotent(self):
        client = FakeCalendar()
        w = next(w for w in self.plan if w.id == "w03-d1")
        sync_calendar(self.store, client, [w], self.config, self.now, True)
        rest = replace(w, template="rest", miles=0)
        sync_calendar(self.store, client, [rest], self.config, self.now, True)
        sync_calendar(self.store, client, [rest], self.config, self.now, True)
        self.assertEqual(client.deleted, 1)
        sync_calendar(self.store, client, [w], self.config, self.now, True)
        self.assertEqual(client.created, 2)

    def test_outbox_quiet_hours_retry_and_deduplication(self):
        late = self.now.replace(hour=23)
        self.store.enqueue("a", "Analysis", late)
        self.store.enqueue("a", "Duplicate", late)
        self.store.enqueue("b", "Important cancellation", late, urgent=True)
        delivered = []
        self.assertEqual(self.store.flush(late, self.config, delivered.append), 1)
        self.assertIn("Important cancellation", delivered[0])
        with self.assertRaises(IntegrationError):
            self.store.flush(self.now, self.config, lambda _: (_ for _ in ()).throw(IntegrationError("offline")))
        self.assertEqual(self.store.flush(self.now, self.config, delivered.append), 1)
        self.assertEqual(self.store.flush(self.now, self.config, delivered.append), 0)

    def test_pending_revision_notification_survives_restart(self):
        self.store.put("pending_revision", {
            "summary": "Reduced load", "rationale": ["Preserve recovery after elevated load."], "changes": [
                {"id": "test", "day": "2026-11-25", "template": "rest", "miles": 0}
            ],
        })
        notify_applied_revision(self.store, self.now)
        notify_applied_revision(self.store, self.now)
        messages = []
        self.store.flush(self.now, self.config, lambda message, **_: messages.append(message))
        self.assertEqual(len(messages), 1)
        self.assertIn("Applied plan changes", messages[0])
        self.assertIn("**Why this decision**\n- Preserve recovery after elevated load.", messages[0])
        self.assertIn("**Updated sessions**\n- **2026-11-25", messages[0])

    def test_privacy_filter_and_measurement_coverage(self):
        sanitized = sanitize({
            "latitude": 12, "startLat": 13, "longitude": 14, "gps": [1, 2],
            "email": "private@example.com", "activityName": "Private route",
            "type": "running", "start_time": "2026-11-24 07:00:00",
            "avg_hr_bpm": 149, "elevation_gain_meters": 210,
        })
        self.assertNotIn("latitude", sanitized)
        self.assertNotIn("startLat", sanitized)
        self.assertNotIn("email", sanitized)
        self.assertIsNone(sanitized["activityName"])
        self.assertEqual(sanitized["start_time"], "2026-11-24 07:00:00")
        self.assertEqual(sanitized["elevation_gain_meters"], 210)
        recovery = {
            (self.now.date() - timedelta(days=i)).isoformat(): {
                "hrv": {"hrvSummary": {"lastNightAvg": 50}},
                "sleep": {"dailySleepDTO": {"sleepTimeSeconds": 28000}},
            } for i in range(14)
        }
        self.assertTrue(recovery_coverage(recovery, self.now.date())["sufficient_for_progression_review"])
        self.assertFalse(recovery_coverage({}, self.now.date())["sufficient_for_progression_review"])

    def test_mcp_error_strings_are_not_successful_data(self):
        def result(text, error=False):
            return SimpleNamespace(isError=error, content=[SimpleNamespace(type="text", text=text)])
        self.assertEqual(parse_mcp_result("get_activities_by_date", result("No activities found between dates")), {"activities": []})
        for text in ("Error retrieving activities: sensitive text", "No weather found"):
            with self.assertRaises(IntegrationError):
                parse_mcp_result("get_activity_weather", result(text))
        with self.assertRaises(IntegrationError):
            parse_mcp_result("get_activity", result("{}", True))

    def test_elevation_aggregation_requires_full_distance_coverage(self):
        detail = {"distance_meters": 4000}
        splits = {"laps": [
            {"distance_meters": 2000, "elevation_gain_meters": 50},
            {"distance_meters": 2000, "elevation_gain_meters": 70},
        ]}
        add_elevation(detail, splits)
        self.assertEqual(detail["elevation_gain_meters"], 120)
        detail = {"distance_meters": 8000}
        add_elevation(detail, splits)
        self.assertNotIn("elevation_gain_meters", detail)
        self.assertIn("Partial", detail["elevation_coverage"])

    def test_real_stdio_mcp_transport_with_local_fixture(self):
        from mcp import StdioServerParameters
        server = '''
import json
import logging
from mcp.server.fastmcp import FastMCP
logging.disable(logging.CRITICAL)
app = FastMCP("offline-garmin-fixture")
@app.tool()
async def get_activities_by_date(start_date: str, end_date: str) -> str:
    return json.dumps({"activities":[{"id":43,"type":"strength_training","start_time":"2026-11-24 08:00:00","duration_seconds":1200},{"id":42,"type":"running","start_time":"2026-11-24 07:00:00","distance_meters":4000,"duration_seconds":1500}]})
@app.tool()
async def get_activity(activity_id: int) -> str:
    if activity_id == 43:
        return json.dumps({"duration_seconds":1200,"avg_hr_bpm":107})
    return json.dumps({"distance_meters":4000,"duration_seconds":1500,"avg_hr_bpm":149})
@app.tool()
async def get_activity_splits(activity_id: int) -> str:
    return json.dumps({"laps":[{"distance_meters":4000,"elevation_gain_meters":120}]})
@app.tool()
async def get_activity_weather(activity_id: int) -> str:
    return json.dumps({"temperature_celsius":63,"wind_speed_mps":3,"location":"PRIVATE"})
@app.tool()
async def get_activity_hr_in_timezones(activity_id: int) -> str:
    return json.dumps({"zones":[{"zone":2,"seconds":1400}]})
app.run(transport="stdio")
'''
        params = StdioServerParameters(command=sys.executable, args=["-c", server])
        today = datetime(2026, 11, 24).date()
        with patch("endurance_agent.integrations.StdioServerParameters", return_value=params):
            result = asyncio.run(fetch_garmin(today, today, {}, self.config))
        self.assertEqual(result["42"]["detail"]["elevation_gain_meters"], 120)
        self.assertIn("Complete lap", result["42"]["detail"]["elevation_coverage"])
        self.assertNotIn("location", result["42"]["weather"])
        self.assertEqual(result["42"]["weather"]["temperature_fahrenheit"], 63)
        self.assertEqual(display_evidence(result["42"]["weather"])["wind_speed_mph"], 3)
        self.assertEqual(result["42"]["summary"]["start_time"], "2026-11-24 07:00:00")
        self.assertEqual(result["43"]["detail"]["duration_seconds"], 1200)
        self.assertNotIn("distance_meters", result["43"]["detail"])

    def test_mcp_wrapped_application_errors_are_not_mislabeled_as_auth_failures(self):
        async def failed(*_):
            raise ExceptionGroup("transport", [
                ExceptionGroup("session", [IntegrationError("Garmin activity detail schema changed")]),
            ])
        with patch("endurance_agent.integrations._fetch_garmin", side_effect=failed):
            with self.assertRaisesRegex(IntegrationError, "^Garmin activity detail schema changed$"):
                asyncio.run(fetch_garmin(self.now.date(), self.now.date(), {}, self.config))

    def test_mcp_transport_errors_remain_explicit_without_leaking_raw_error(self):
        async def failed(*_):
            raise ExceptionGroup("transport", [ConnectionError("PRIVATE_URL_OR_TOKEN")])
        with patch("endurance_agent.integrations._fetch_garmin", side_effect=failed):
            with self.assertRaises(IntegrationError) as error:
                asyncio.run(fetch_garmin(self.now.date(), self.now.date(), {}, self.config))
        self.assertIn("does not establish an authentication failure", str(error.exception))
        self.assertNotIn("PRIVATE", str(error.exception))

    @patch("endurance_agent.integrations.subprocess.run")
    def test_agent_contract_stdin_and_secret_isolation(self, run):
        output = {"summary": "Easy effort", "observations": ["149 bpm"], "limitations": [], "caution": True}
        def transport(content):
            return "\n".join(json.dumps(event) for event in [
                {"type": "assistant.message", "data": {"phase": "final_answer", "content": json.dumps(content)}},
                {"type": "result", "exitCode": 0},
            ])
        run.return_value = SimpleNamespace(returncode=0, stdout=transport(output))
        with patch.dict(os.environ, {"INTERVALS_API_KEY": "test-secret", "COPILOT_ALLOW_ALL": "true"}):
            context = {"activity": "safe", "weather": {"temperature_celsius": 20, "wind_speed_mps": 5}}
            value = run_agent("workout-analyst", context, ROOT, self.config)
        self.assertTrue(value["caution"])
        call = run.call_args
        self.assertNotIn("INTERVALS_API_KEY", call.kwargs["env"])
        self.assertNotIn("COPILOT_ALLOW_ALL", call.kwargs["env"])
        self.assertIn("--available-tools=", call.args[0])
        self.assertIn("--output-format", call.args[0])
        self.assertNotIn("-p", call.args[0])
        self.assertNotIn("--prompt", call.args[0])
        self.assertNotIn("--allow-all", call.args[0])
        self.assertIn('"activity":"safe"', call.kwargs["input"])
        self.assertIn('"temperature_fahrenheit":68.0', call.kwargs["input"])
        self.assertIn('"wind_speed_mph":11.184681', call.kwargs["input"])
        self.assertIn('"display_units":', call.kwargs["input"])
        self.assertNotIn('"temperature_celsius":', call.kwargs["input"])
        self.assertEqual(context["weather"]["temperature_celsius"], 20)
        run.return_value.stdout = transport({"summary": "x", "caution": "false"})
        with self.assertRaises(IntegrationError):
            run_agent("workout-analyst", {}, ROOT, self.config)

    @patch("endurance_agent.integrations.subprocess.run")
    def test_coach_pace_evidence_contract(self, run):
        for evidence in ({}, {"interval": ["0", "1"]}, {"tempo": ["2", "3"]}, [], {"other": ["0", "1"]}, {"tempo": "01"}, {"tempo": [0, 1]}):
            output = {"summary": "Review", "rationale": [], "changes": [], "pace_evidence": evidence}
            run.return_value = SimpleNamespace(returncode=0, stdout="\n".join(json.dumps(event) for event in [
                {"type": "assistant.message", "data": {"phase": "final_answer", "content": json.dumps(output)}},
                {"type": "result", "exitCode": 0},
            ]))
            with self.subTest(evidence=evidence):
                if isinstance(evidence, dict) and (not evidence or set(evidence) <= {"interval", "tempo"} and all(isinstance(ids, list) and all(isinstance(i, str) for i in ids) for ids in evidence.values())):
                    self.assertEqual(run_agent("adaptive-coach", {}, ROOT, self.config), output)
                else:
                    with self.assertRaisesRegex(IntegrationError, "Pace evidence"):
                        run_agent("adaptive-coach", {}, ROOT, self.config)

    def test_jsonl_preserves_long_strings_and_ignores_progress_events(self):
        summary = "Long evidence-based analysis without hard line wrapping. " * 12
        content = {"summary": summary, "observations": [], "limitations": [], "caution": True}
        events = [
            {"type": "session.info", "data": {"message": "Informational banner"}},
            {"type": "assistant.message", "data": {"phase": "commentary", "content": "Working"}},
            {"type": "assistant.message", "data": {
                "phase": "final_answer", "content": json.dumps(content), "toolRequests": [],
            }},
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            {"type": "result", "exitCode": 0},
        ]
        result = parse_agent_output("\n".join(json.dumps(event) for event in events), "workout-analyst")
        self.assertEqual(result["summary"], summary)

    def test_jsonl_rejects_failed_incomplete_ambiguous_or_malformed_responses(self):
        message = {"type": "assistant.message", "data": {
            "phase": "final_answer", "content": '{"summary":"x"}',
        }}
        success = {"type": "result", "exitCode": 0}
        for events in (
            [message],
            [message, {"type": "result", "exitCode": 1}],
            [message, message, success],
            [{"type": "session.error"}, message, success],
            [{"type": "assistant.message", "data": {
                "phase": "final_answer", "content": '{"summary":"hard\nwrap"}',
            }}, success],
            [{"type": "assistant.message", "data": {
                "phase": "final_answer", "content": "{}", "toolRequests": [{"name": "shell"}],
            }}, success],
        ):
            with self.subTest(events=events), self.assertRaises(IntegrationError):
                parse_agent_output("\n".join(json.dumps(event) for event in events), "workout-analyst")
        with self.assertRaises(IntegrationError):
            parse_agent_output("not-json", "workout-analyst")

    @patch("endurance_agent.integrations.requests.request")
    def test_intervals_wire_shape_and_external_id_upsert(self, request):
        request.return_value = SimpleNamespace(
            ok=True, status_code=200, content=b"[{}]", json=lambda: [{"id": 1}],
        )
        with patch.dict(os.environ, {"INTERVALS_ATHLETE_ID": "i123", "INTERVALS_API_KEY": "local"}):
            client = Intervals()
            client.create({"external_id": "stable"})
        self.assertTrue(request.call_args.args[1].endswith("/events/bulk"))
        self.assertEqual(request.call_args.kwargs["params"], {
            "upsert": "true", "upsertOnUid": "false", "updatePlanApplied": "false",
        })
        self.assertEqual(request.call_args.kwargs["json"], [{"external_id": "stable"}])
        self.assertEqual(request.call_args.kwargs["auth"], ("API_KEY", "local"))

    @patch("endurance_agent.integrations.requests.post")
    def test_discord_disables_mentions_and_hides_failed_url(self, post):
        post.return_value = SimpleNamespace(ok=False, status_code=429)
        with patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/123/private"}):
            with self.assertRaisesRegex(IntegrationError, "429") as error:
                send_discord("@everyone test")
        self.assertNotIn("private", str(error.exception))
        self.assertEqual(post.call_args.kwargs["json"]["allowed_mentions"], {"parse": []})

    def make_root(self):
        root = Path(self.temp.name)
        (root / "config.toml").write_text(
            (ROOT / "config.example.toml").read_text(encoding="utf-8"), encoding="utf-8",
        )
        raw = {"schema_version": 1, "workouts": [asdict(w) for w in self.plan]}
        (root / "training-plan.json").write_text(json.dumps(raw), encoding="utf-8")
        return root, raw

    def test_unapproved_publish_cannot_reach_network(self):
        root, _ = self.make_root()
        with patch("endurance_agent.app.Intervals") as client, patch("endurance_agent.app.send_discord"):
            result = main(["--root", str(root), "publish"])
        self.assertEqual(result, 1)
        client.assert_not_called()

    def test_full_mock_poll_analyzes_once_and_never_uploads_draft(self):
        root, _ = self.make_root()
        now = datetime(2026, 11, 24, 20, tzinfo=self.now.tzinfo)
        activity = {
            "summary": {
                "activity_id": "42", "type": "running",
                "start_time": "2026-11-24 07:00:00", "distance_meters": 4 * MILE,
                "duration_seconds": 2400, "avg_hr_bpm": 149,
            }, "detail": {"elevation_gain_meters": 100},
        }
        analyst = {"summary": "Controlled easy run.", "observations": ["149 bpm over 4 mi."], "limitations": ["No subjective check-in"], "caution": True}
        coach = {"summary": "Hold the draft plan.", "rationale": ["Limited evidence"], "changes": []}
        async def garmin(*_):
            return {"42": activity}
        client = FakeCalendar()
        messages = []
        with (
            patch("endurance_agent.app.fetch_garmin", side_effect=garmin),
            patch("endurance_agent.app.fetch_recovery", return_value={}),
            patch("endurance_agent.app.Intervals", return_value=client),
            patch("endurance_agent.app.send_discord", side_effect=lambda message, **_: messages.append(message)),
            patch("endurance_agent.app.run_agent", side_effect=[analyst, coach]) as agent,
        ):
            poll(self.store, root, self.config, now)
            poll(self.store, root, self.config, now + timedelta(hours=1))
        self.assertEqual(agent.call_count, 2)
        self.assertEqual((client.created, client.updated, client.deleted), (0, 0, 0))
        self.assertEqual(sum("Workout analysis" in message for message in messages), 1)
        self.assertEqual(sum("Daily summary" in message for message in messages), 1)
        analysis_message = next(message for message in messages if "Workout analysis" in message)
        self.assertIn("**What the data shows**\n- 149 bpm over 4 mi.", analysis_message)
        self.assertIn("**Limits & uncertainty**\n- No subjective check-in", analysis_message)
        daily = next(message for message in messages if "Daily summary" in message)
        self.assertIn("**Why this decision**\n- Limited evidence", daily)

    def test_poll_analyzes_each_activity_once_across_refreshes_and_restarts(self):
        root, _ = self.make_root()
        now = datetime(2026, 11, 24, 12, tzinfo=self.now.tzinfo)
        activity = {
            "summary": {
                "activity_id": "42", "type": "running",
                "start_time": "2026-11-24 07:00:00",
                "distance_meters": 4 * MILE, "duration_seconds": 2400,
            },
            "detail": {"training_load": 50},
            "weather": {"unavailable": "Weather not yet available"},
        }
        activities = {"42": activity}
        analyst = {"summary": "Easy run.", "observations": [], "limitations": [], "caution": True}
        coach = {"summary": "Hold.", "rationale": [], "changes": []}

        async def garmin(*_):
            return copy.deepcopy(activities)

        messages = []
        with (
            patch("endurance_agent.app.fetch_garmin", side_effect=garmin),
            patch("endurance_agent.app.fetch_recovery", return_value={}),
            patch("endurance_agent.app.Intervals", return_value=FakeCalendar()),
            patch("endurance_agent.app.send_discord", side_effect=lambda message, **_: messages.append(message)),
            patch("endurance_agent.app.run_agent", side_effect=[analyst, coach, analyst, coach]) as agent,
        ):
            poll(self.store, root, self.config, now)
            self.store.close()
            self.store = Store(Path(self.temp.name) / "test.sqlite")
            activity["summary"]["duration_seconds"] = 2401
            activity["detail"]["training_load"] = 51
            activity["weather"] = {"unavailable": "Weather request failed"}
            self.assertNotEqual(self.store.get("analyzed")["42"], digest(activity))

            poll(self.store, root, self.config, now + timedelta(hours=1))
            self.assertEqual(agent.call_count, 2)
            self.assertEqual(self.store.get("activities")["42"], activity)

            second = copy.deepcopy(activity)
            second["summary"].update(activity_id="43", start_time="2026-11-24 13:15:00")
            activities["43"] = second
            poll(self.store, root, self.config, now + timedelta(hours=2))

        self.assertEqual(agent.call_count, 4)
        self.assertEqual(set(self.store.get("analyses")), {"42", "43"})
        self.assertEqual(sum("Workout analysis" in message for message in messages), 2)

    def test_explicit_night_review_uses_feedback_without_creating_daily_summary(self):
        root, _ = self.make_root()
        now = datetime(2026, 11, 24, 23, tzinfo=self.now.tzinfo)
        self.store.put("athlete_feedback", [{
            "id": "feedback", "reported_at": now.isoformat(),
            "expires_at": (now + timedelta(days=2)).isoformat(),
            "category": "fatigue", "text": "Feeling unusually tired.",
        }])
        self.store.put("last_coach_day", now.date().isoformat())
        async def garmin(*_):
            return {}
        with (
            patch("endurance_agent.app.fetch_garmin", side_effect=garmin),
            patch("endurance_agent.app.fetch_recovery", return_value={}),
            patch("endurance_agent.app.Intervals", return_value=FakeCalendar()),
            patch("endurance_agent.app.send_discord"),
            patch("endurance_agent.app.run_agent", return_value={
                "summary": "Respect the fatigue report.", "rationale": [], "changes": [],
            }) as agent,
        ):
            poll(self.store, root, self.config, now, force_review=True)
        self.assertEqual(agent.call_count, 1)
        context = agent.call_args.args[1]
        self.assertTrue(context["reported_caution"])
        self.assertEqual(context["athlete_feedback"][0]["text"], "Feeling unusually tired.")
        daily = self.store.db.execute(
            "SELECT count(*) FROM outbox WHERE key LIKE 'daily-%'"
        ).fetchone()[0]
        self.assertEqual(daily, 0)

    def test_old_report_cache_is_invalidated_without_changing_approval(self):
        root, raw = self.make_root()
        approved = approval_hash(raw, self.config)
        self.store.put_many({
            "approved_hash": approved, "published": True,
            "analyzed": {"old": "old-hash"},
            "analyses": {"old": {"at": self.now.isoformat(), "summary": "Old evidence was missing."}},
            "last_coach": {"at": self.now.isoformat(), "summary": "Stale coach report."},
        })
        async def garmin(*_):
            return {}
        with (
            patch("endurance_agent.app.fetch_garmin", side_effect=garmin),
            patch("endurance_agent.app.fetch_recovery", return_value={}),
            patch("endurance_agent.app.Intervals", return_value=FakeCalendar()),
            patch("endurance_agent.app.send_discord"),
            patch("endurance_agent.app.run_agent", return_value={
                "summary": "New evidence transport reviewed.", "rationale": [], "changes": [],
            }) as agent,
        ):
            poll(self.store, root, self.config, self.now)
            poll(self.store, root, self.config, self.now)
        self.assertEqual(agent.call_count, 1)
        self.assertEqual(self.store.get("agent_evidence_protocol"), AGENT_EVIDENCE_PROTOCOL)
        self.assertEqual(self.store.get("analyses"), {})
        self.assertEqual(self.store.get("analyzed"), {})
        self.assertEqual(self.store.get("approved_hash"), approved)
        self.assertTrue(self.store.get("published"))

    def test_coach_retry_is_pending_after_analyst_succeeded_at_night(self):
        root, _ = self.make_root()
        now = datetime(2026, 11, 24, 1, tzinfo=self.now.tzinfo)
        activity = {"summary": {
            "activity_id": "42", "type": "running", "start_time": "2026-11-23 23:00:00",
            "distance_meters": MILE, "duration_seconds": 600,
        }, "detail": {}}
        analyst = {"summary": "Easy", "observations": [], "limitations": [], "caution": True}
        coach = {"summary": "Hold", "rationale": [], "changes": []}
        async def garmin(*_):
            return {"42": activity}
        with (
            patch("endurance_agent.app.fetch_garmin", side_effect=garmin),
            patch("endurance_agent.app.fetch_recovery", return_value={}),
            patch("endurance_agent.app.Intervals", return_value=FakeCalendar()),
            patch("endurance_agent.app.send_discord"),
            patch("endurance_agent.app.run_agent", side_effect=[
                analyst, IntegrationError("temporary coach failure"), coach,
            ]) as agent,
        ):
            with self.assertRaises(IntegrationError):
                poll(self.store, root, self.config, now)
            self.assertTrue(self.store.get("coach_due"))
            poll(self.store, root, self.config, now + timedelta(hours=1))
        self.assertEqual(agent.call_count, 3)
        self.assertFalse(self.store.get("coach_due"))

    def run_approved_poll(self, changes, move_quality=False):
        root, raw = self.make_root()
        client = FakeCalendar()
        sync_calendar(self.store, client, self.plan, self.config, self.now, True)
        self.store.put_many({
            "approved_hash": approval_hash(raw, self.config), "published": True,
            "current_plan": [asdict(w) for w in self.plan],
        })
        if move_quality:
            remote_id = self.store.get("calendar_mappings")["w03-d2"]["remote_id"]
            client.data[remote_id]["start_date_local"] = "2026-11-26T07:00:00"
        now = datetime(2026, 11, 24, 20, tzinfo=self.now.tzinfo)
        activity = {"summary": {
            "activity_id": "42", "type": "running", "start_time": "2026-11-24 07:00:00",
            "distance_meters": 4 * MILE, "duration_seconds": 2400,
        }, "detail": {"distance_meters": 4 * MILE}}
        async def garmin(*_):
            return {"42": activity}
        analyst = {"summary": "Easy effort", "observations": [], "limitations": [], "caution": True}
        coach = {"summary": "Conservative load reduction", "rationale": ["Preserve recovery"], "changes": changes}
        messages = []
        with (
            patch("endurance_agent.app.fetch_garmin", side_effect=garmin),
            patch("endurance_agent.app.fetch_recovery", return_value={}),
            patch("endurance_agent.app.Intervals", return_value=client),
            patch("endurance_agent.app.send_discord", side_effect=lambda message, **_: messages.append(message)),
            patch("endurance_agent.app.run_agent", side_effect=[analyst, coach]) as agent,
        ):
            poll(self.store, root, self.config, now)
            poll(self.store, root, self.config, now + timedelta(hours=1))
        self.assertEqual(agent.call_count, 2)
        self.assertTrue(any("Applied plan changes" in message for message in messages))
        self.assertIsNone(self.store.get("pending_revision"))
        return client

    def test_approved_full_pipeline_publishes_reduction_once(self):
        wed = next(w for w in self.plan if w.id == "w03-d2")
        client = self.run_approved_poll([self.change(wed, template="easy", miles=4)])
        self.assertEqual(client.updated, 1)
        changed = next(w for w in self.store.get("current_plan") if w["id"] == wed.id)
        self.assertEqual((changed["template"], changed["miles"]), ("easy", 4))

    def test_coach_adapts_around_manual_move_without_overwriting_it(self):
        thu = next(w for w in self.plan if w.id == "w03-d3")
        fri = next(w for w in self.plan if w.id == "w03-d4")
        client = self.run_approved_poll([
            self.change(thu, template="rest", miles=0),
            self.change(fri, template="easy"),
        ], move_quality=True)
        remote_id = self.store.get("calendar_mappings")["w03-d2"]["remote_id"]
        self.assertEqual(client.data[remote_id]["start_date_local"], "2026-11-26T07:00:00")
        self.assertTrue(self.store.get("calendar_mappings")["w03-d2"]["protected"])
        self.assertEqual((client.updated, client.deleted), (1, 1))

    def pace_poll_fixture(self):
        root, raw = self.make_root()
        now = datetime(2026, 11, 24, 12, tzinfo=self.now.tzinfo)
        client = FakeCalendar()
        sync_calendar(self.store, client, self.plan, self.config, self.now, True)
        activities = self.pace_activities(now)
        recovery = {
            (now - timedelta(days=days)).date().isoformat(): {
                "hrv": {"lastNightAvg": 45}, "sleep": {"sleepTimeSeconds": 28000},
            }
            for days in range(14)
        }
        self.store.put_many({
            "agent_evidence_protocol": AGENT_EVIDENCE_PROTOCOL,
            "first_poll": now.isoformat(),
            "approved_hash": approval_hash(raw, self.config), "published": True,
            "current_plan": [asdict(w) for w in self.plan],
            "analyzed": {key: digest(value) for key, value in activities.items()},
            "analyses": {
                key: {"at": now.isoformat(), "summary": "Matched efforts reviewed.", "caution": False}
                for key in activities
            },
            "coach_due": True,
        })
        w = next(w for w in self.plan if w.id == "w04-d2")
        coach = {
            "summary": "Small evidence-backed pace adjustment.", "rationale": ["Two comparable efforts."],
            "changes": [self.change(w, pace_offset_seconds=-10)],
            "pace_evidence": {"interval": ["0", "1"]},
        }
        return root, now, client, activities, recovery, coach

    def test_pace_revision_persists_intent_and_budget_once_across_write_retry(self):
        root, now, client, activities, recovery, coach = self.pace_poll_fixture()
        async def garmin(*_):
            return activities
        messages = []
        with (
            patch("endurance_agent.app.fetch_garmin", side_effect=garmin),
            patch("endurance_agent.app.fetch_recovery", return_value=recovery),
            patch("endurance_agent.app.Intervals", return_value=client),
            patch("endurance_agent.app.send_discord", side_effect=lambda message, **_: messages.append(message)),
            patch("endurance_agent.app.run_agent", side_effect=[
                coach, {"summary": "Hold", "rationale": [], "changes": [], "pace_evidence": {}},
            ]) as agent,
        ):
            with patch.object(client, "update", side_effect=IntegrationError("Simulated interrupted write")):
                with self.assertRaises(IntegrationError):
                    poll(self.store, root, self.config, now)
            self.assertIsNotNone(self.store.get("pending_revision"))
            history = self.store.get("pace_history")
            self.assertEqual(history["interval"]["at"], now.isoformat())
            poll(self.store, root, self.config, now + timedelta(hours=1))
        self.assertEqual(client.updated, 1)
        self.assertIsNone(self.store.get("pending_revision"))
        self.assertEqual(self.store.get("pace_history"), history)
        self.assertEqual(agent.call_args_list[1].args[1]["pace_history"], history)
        self.assertTrue(any("7:10-7:30/mi -> 7:00-7:20/mi" in message for message in messages))
        self.assertEqual(next(w for w in self.store.get("current_plan") if w["id"] == "w04-d2")["pace_offset_seconds"], -10)

    def test_subjective_caution_blocks_faster_paces_without_spending_budget(self):
        root, now, client, activities, recovery, coach = self.pace_poll_fixture()
        self.store.put("athlete_feedback", [{
            "category": "fatigue", "expires_at": (now + timedelta(days=1)).isoformat(),
            "text": "Unusually tired.",
        }])
        async def garmin(*_):
            return activities
        with (
            patch("endurance_agent.app.fetch_garmin", side_effect=garmin),
            patch("endurance_agent.app.fetch_recovery", return_value=recovery),
            patch("endurance_agent.app.Intervals", return_value=client),
            patch("endurance_agent.app.send_discord"),
            patch("endurance_agent.app.run_agent", return_value=coach),
        ):
            with self.assertRaisesRegex(ValueError, "objective evidence"):
                poll(self.store, root, self.config, now)
        self.assertIsNone(self.store.get("pace_history"))
        self.assertEqual(client.updated, 0)

    def test_unpublished_pace_recommendation_does_not_spend_live_budget(self):
        root, now, client, activities, recovery, coach = self.pace_poll_fixture()
        self.store.put("published", False)
        async def garmin(*_):
            return activities
        with (
            patch("endurance_agent.app.fetch_garmin", side_effect=garmin),
            patch("endurance_agent.app.fetch_recovery", return_value=recovery),
            patch("endurance_agent.app.Intervals", return_value=client),
            patch("endurance_agent.app.send_discord"),
            patch("endurance_agent.app.run_agent", return_value=coach),
        ):
            poll(self.store, root, self.config, now)
        self.assertIsNone(self.store.get("pace_history"))
        self.assertEqual(client.updated, 0)
        self.assertEqual(next(w for w in self.store.get("current_plan") if w["id"] == "w04-d2")["pace_offset_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
