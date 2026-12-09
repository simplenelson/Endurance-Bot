import io
import json
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from endurance_agent import onboarding
from endurance_agent.app import ROOT, approval_hash, build_context, load_config, main, read_plan
from endurance_agent.planner import (
    generate_plan, min_weekly_miles, pace_bands_from_race, plan_for,
)
from endurance_agent.program import LEGACY, program_for
from endurance_agent.training import Workout, apply_changes, digest, initial_plan, validate_plan

TODAY = date(2027, 2, 20)


def answers(**overrides):
    base = {
        "goal": "half", "start_date": "2027-03-01", "goal_date": "2027-05-16",
        "experience_years": 3, "current_weekly_miles": 25, "recent_peak_weekly_miles": 30,
        "longest_recent_run_miles": 9, "runs_per_week": 5, "recovery_weeks": 0,
        "race_distance": "10k", "race_time": "50:00", "race_date": "2027-02-07",
        "age": 35, "resting_hr": 55, "max_hr": 188,
    }
    base.update(overrides)
    return base


class ProgramTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def init(self, **overrides):
        path = self.root / "answers.json"
        path.write_text(json.dumps(answers(**overrides)), encoding="utf-8")
        onboarding.run_init(self.root, answers_file=path, say=lambda _: None, today=TODAY)
        return load_config(self.root)

    def test_legacy_program_is_unchanged_without_program_table(self):
        config = tomllib.loads((ROOT / "config.example.toml").read_text(encoding="utf-8"))
        self.assertIs(program_for(config), LEGACY)
        # Golden digests of the original author's plan. A change here alters published
        # prescriptions and invalidates existing approvals; update only deliberately.
        self.assertEqual(
            digest([asdict(w) for w in initial_plan()]),
            "389b9372b8988196a7ee11cd7690d655b29fddfe40fc5128b4fa6b609b8f26df",
        )
        self.assertEqual(
            digest([w.payload(config) for w in initial_plan()]),
            "1648454fe93c82f72bf637d50bec0365333e1c193574bf6be689d375ffdff461",
        )

    def test_generated_plan_respects_every_guard(self):
        profiles = [
            {}, {"goal": "5k", "goal_date": "2027-04-25", "race_distance": "5k", "race_time": "24:30"},
            {"goal": "10k", "recovery_weeks": 2, "runs_per_week": 4, "experience_years": 0.5,
             "current_weekly_miles": 14, "recent_peak_weekly_miles": 16, "longest_recent_run_miles": 5},
            {"runs_per_week": 3, "current_weekly_miles": 12, "recent_peak_weekly_miles": 12,
             "longest_recent_run_miles": 5},
            {"goal_date": "2027-08-15", "runs_per_week": 6, "current_weekly_miles": 40,
             "recent_peak_weekly_miles": 45, "longest_recent_run_miles": 14},
        ]
        for profile in profiles:
            (self.root / "config.toml").unlink(missing_ok=True)
            with self.subTest(profile=profile):
                config = self.init(**profile)
                program = program_for(config)
                plan = plan_for(config)
                validate_plan(plan, config)
                self.assertEqual(len(plan), program.weeks * 7)
                self.assertEqual(date.fromisoformat(plan[0].day).weekday(), 0)
                race = [w for w in plan if w.template == "time_trial"]
                self.assertEqual([w.day for w in race], [program.end.isoformat()])
                self.assertEqual(plan[-1].template, "time_trial")
                self.assertFalse(any(w.quality and date.fromisoformat(w.day) <= program.recovery_end for w in plan))
                self.assertTrue(all(
                    date.fromisoformat(w.day).weekday() == 6 for w in plan if w.template == "long"
                ))
                self.assertFalse(any(w.template.startswith("hm_long") or w.template == "bike" for w in plan))
                for week in range(program.weeks - 1):
                    days = plan[week * 7:(week + 1) * 7]
                    longest = max(w.miles for w in days if w.template == "long")
                    self.assertLessEqual(max(w.miles for w in days if w.template in {"easy", "recovery"}), longest)
                cap = config["limits"]["weekly_miles"]
                for week in range(program.weeks):
                    miles = sum(w.miles for w in plan[week * 7:(week + 1) * 7])
                    self.assertLessEqual(miles, cap)

    def test_taper_and_cutbacks_are_frozen_for_automatic_increases(self):
        config = self.init()
        program = program_for(config)
        plan = plan_for(config)
        taper_easy = next(
            w for w in plan if w.template == "easy" and program.frozen(w.day)
        )
        now = datetime.fromisoformat(taper_easy.day + "T00:00:00").replace(tzinfo=ZoneInfo(config["timezone"]))
        with self.assertRaisesRegex(ValueError, "deload/taper"):
            apply_changes(
                plan, [{**asdict(taper_easy), "miles": taper_easy.miles + 1}], config,
                now - timedelta(days=10), set(), True,
            )

    def test_pace_bands_come_from_race_result_and_are_ordered(self):
        # 25:00 5K is 482.8 sec/mi, so the 5K-equivalent pace anchors every band.
        bands = pace_bands_from_race(5000, 1500)
        self.assertEqual(bands["short_intervals"], [490, 505])
        self.assertLess(bands["short_intervals"][0], bands["short_tempo"][0])
        slower = pace_bands_from_race(5000, 1800)
        self.assertTrue(all(slower[k][0] > bands[k][0] for k in bands))
        with self.assertRaises(ValueError):
            pace_bands_from_race(5000, 60)

    def test_agent_context_and_prescriptions_have_no_author_specifics(self):
        config = self.init()
        plan = plan_for(config)
        now = datetime(2027, 3, 10, 9, tzinfo=ZoneInfo(config["timezone"]))
        context = build_context({}, {}, plan, config, now)
        text = json.dumps(context) + "".join(w.payload(config)["description"] for w in plan)
        for leftover in ("NYC", "Chicago", "15 sec/mi faster", "hm_long_runs", "Dec 27"):
            self.assertNotIn(leftover, text)
        self.assertEqual(context["program"]["goal_date"], "2027-05-16")
        self.assertNotIn("hm_long_intro", context["templates"])
        self.assertIn("time_trial", context["templates"])

    def test_init_never_overwrites_and_rejects_unsupported_requests(self):
        self.init()
        path = self.root / "answers.json"
        with self.assertRaisesRegex(ValueError, "never overwrites"):
            onboarding.run_init(self.root, answers_file=path, say=lambda _: None, today=TODAY)
        (self.root / "config.toml").unlink()
        cases = {
            "Sunday": {"goal_date": "2027-05-15"},
            "Monday": {"start_date": "2027-03-02"},
            "past start": {"start_date": "2027-02-01", "goal_date": "2027-04-18"},
            "weeks": {"goal_date": "2027-03-14"},
            "base": {"current_weekly_miles": 5, "recent_peak_weekly_miles": 5},
            "runs": {"current_weekly_miles": 9, "recent_peak_weekly_miles": 9, "runs_per_week": 6},
            "heart rate": {"resting_hr": 190},
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                path.write_text(json.dumps(answers(**change)), encoding="utf-8")
                with self.assertRaises(ValueError):
                    onboarding.run_init(self.root, answers_file=path, say=lambda _: None, today=TODAY)
                self.assertFalse((self.root / "config.toml").exists())

    def test_interactive_prompts_reprompt_on_invalid_input_and_confirm(self):
        spoken, given = [], answers(goal_date="2027-05-16")
        replies = iter([
            "half", "2027-03-01", "2027-05-15", "2027-05-16",  # Saturday first, then Sunday
            "3", "25", "", "9", "", "0", "10k", "50:00", "2027-02-07",
            "35", "188", "55", "", "hrr_minutes", "", "", "y",
        ])
        prompts = []

        def ask(prompt):
            prompts.append(prompt)
            return next(replies)

        status = onboarding.run_init(self.root, ask=ask, say=spoken.append, today=TODAY)
        self.assertEqual(status, 0)
        self.assertTrue(any("must be a Sunday" in line for line in spoken))
        config = load_config(self.root)
        self.assertEqual(config["program"]["goal_date"], given["goal_date"])
        self.assertEqual(config["program"]["runs_per_week"], 4)
        self.assertEqual(config["athlete"]["lthr_bpm"], round(0.88 * 188))

    def test_declining_confirmation_writes_nothing(self):
        replies = iter([
            "half", "2027-03-01", "2027-05-16", "3", "25", "", "9", "", "0", "10k", "50:00", "2027-02-07",
            "35", "188", "55", "", "", "", "", "n",
        ])
        status = onboarding.run_init(self.root, ask=lambda _: next(replies), say=lambda _: None, today=TODAY)
        self.assertEqual(status, 1)
        self.assertFalse((self.root / "config.toml").exists())

    def test_shipped_example_answers_still_produce_a_valid_plan(self):
        status = onboarding.run_init(
            self.root, answers_file=ROOT / "examples" / "init-answers.json",
            say=lambda _: None, today=date(2026, 12, 9),
        )
        self.assertEqual(status, 0)
        config = load_config(self.root)
        validate_plan(plan_for(config), config)
        self.assertEqual(config["limits"]["weekly_miles"], 33)

    def test_min_weekly_miles_matches_what_the_generator_can_fit(self):
        self.assertEqual(min_weekly_miles(4, True), 12.0)
        config = self.init(current_weekly_miles=12, recent_peak_weekly_miles=12, runs_per_week=4,
                           longest_recent_run_miles=4)
        validate_plan(generate_plan(config), config)

    def test_cli_builds_reviews_and_hashes_a_configured_plan(self):
        self.init()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["--root", str(self.root), "build-plan"]), 0)
            self.assertEqual(main(["--root", str(self.root), "plan"]), 0)
            self.assertEqual(main(["--root", str(self.root), "doctor"]), 0)
        self.assertNotIn("author-specific", err.getvalue())
        self.assertEqual(out.getvalue().count(" mi, "), 11)
        self.assertIn("from [program]", out.getvalue())
        config = load_config(self.root)
        raw, plan = read_plan(self.root, config)
        self.assertIn(approval_hash(raw, config), out.getvalue())
        self.assertEqual(raw["end"], "2027-05-16")
        # A second build-plan must refuse to overwrite the reviewed draft.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--root", str(self.root), "build-plan"]), 1)

    def test_changing_the_program_changes_the_approval_hash(self):
        config = self.init()
        raw = {"schema_version": 1, "workouts": [asdict(w) for w in plan_for(config)]}
        other = json.loads(json.dumps(config))
        other["program"]["pace_bands"]["short_tempo"] = [500, 520]
        self.assertNotEqual(approval_hash(raw, config), approval_hash(raw, other))

    def test_workout_pace_range_uses_the_programs_bands(self):
        config = self.init()
        program = program_for(config)
        with self.assertRaisesRegex(ValueError, "3:00-30:00"):
            Workout.parse(
                {"id": "x", "day": "2027-04-07", "template": "short_tempo", "miles": 5, "pace_offset_seconds": 2000},
                program,
            )


if __name__ == "__main__":
    unittest.main()
