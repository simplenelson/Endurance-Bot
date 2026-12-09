"""Guided setup: asks about the athlete and goal, then writes a private config.toml."""
from __future__ import annotations

import json
import math
import tomllib
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .app import check_config
from .planner import generate_plan, min_weekly_miles, minimum_weekly_ceiling, pace_bands_from_race
from .program import GOALS, MAX_RECOVERY_WEEKS, MAX_WEEKS, MIN_WEEKS, program_for
from .training import Workout

TRIMP_MODELS = ("hrr_minutes", "male", "female")
RACE_DISTANCES = {**{key: meters for key, (_, meters) in GOALS.items()}, "marathon": 42195.0}
GOAL_LONG_RUN = {"5k": 8, "10k": 10, "half": 12}
GOAL_RECOMMENDED_WEEKLY = {"5k": 6, "10k": 10, "half": 15}
STALE_RACE_DAYS = 84

Ask = Callable[[str], str]
Say = Callable[[str], None]


def parse_time(text: str) -> int:
    parts = text.strip().split(":")
    if not 2 <= len(parts) <= 3 or not all(p.strip().isdigit() for p in parts):
        raise ValueError("Enter a time as H:MM:SS or MM:SS")
    values = [int(p) for p in parts]
    seconds = values[-1] + 60 * values[-2] + (3600 * values[0] if len(values) == 3 else 0)
    if seconds <= 0 or values[-1] >= 60 or (len(values) == 3 and values[1] >= 60):
        raise ValueError("Enter a valid positive time")
    return seconds


def parse_number(text: str, low: float, high: float, whole: bool = False) -> float:
    try:
        value = float(text)
    except ValueError:
        raise ValueError("Enter a number") from None
    if not math.isfinite(value) or not low <= value <= high or (whole and value != int(value)):
        raise ValueError(f"Enter {'a whole number' if whole else 'a number'} from {low:g} to {high:g}")
    return int(value) if value == int(value) else value


def parse_choice(text: str, options: tuple[str, ...] | list[str]) -> str:
    value = text.strip().lower()
    if value not in options:
        raise ValueError("Choose one of: " + ", ".join(options))
    return value


def parse_date(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise ValueError("Enter a date as YYYY-MM-DD") from None


class Questionnaire:
    """Interactive prompts, or answers supplied from a JSON file for repeatable setup."""

    def __init__(self, ask: Ask, say: Say, answers: dict[str, Any] | None = None) -> None:
        self.ask, self.say, self.answers = ask, say, answers

    def section(self, title: str) -> None:
        if self.answers is None:
            self.say(f"\n{title}")

    def get(self, key: str, prompt: str, convert: Callable[[str], Any], default: Any = None) -> Any:
        if self.answers is not None:
            raw = self.answers.get(key, default)
            if raw is None:
                raise ValueError(f"Missing answer: {key}")
            try:
                return convert(str(raw))
            except ValueError as exc:
                raise ValueError(f"Invalid answer for {key}: {exc}") from None
        suffix = f" [{default}]" if default is not None else ""
        while True:
            raw = self.ask(f"{prompt}{suffix}: ").strip()
            if not raw and default is not None:
                raw = str(default)
            try:
                return convert(raw)
            except ValueError as exc:
                self.say(f"  {exc}")


def next_monday(today: date) -> date:
    return today + timedelta(days=7 - today.weekday())


def collect(q: Questionnaire, today: date) -> dict[str, Any]:
    q.section("Goal")
    goal = q.get("goal", "Goal race distance (5k, 10k, half)", lambda t: parse_choice(t, tuple(GOALS)), "half")
    start = q.get(
        "start_date", "First day of training (a Monday)",
        lambda t: _monday(parse_date(t), today), next_monday(today).isoformat(),
    )
    goal_date = q.get(
        "goal_date", "Race or time-trial date (a Sunday)", lambda t: _sunday(parse_date(t), start),
    )
    q.section("Experience and current training")
    years = q.get("experience_years", "Years of regular running", lambda t: parse_number(t, 0, 80))
    current = q.get(
        "current_weekly_miles", "Average weekly miles over the last 4 weeks", lambda t: parse_number(t, 3, 150),
    )
    peak = q.get(
        "recent_peak_weekly_miles", "Highest weekly miles in the last 6 months",
        lambda t: parse_number(t, max(3, current), 200), max(current, 3),
    )
    longest = q.get(
        "longest_recent_run_miles", "Longest single run in the last 4 weeks (miles)",
        lambda t: parse_number(t, 1, 40),
    )
    if current < min_weekly_miles(3, False):
        raise ValueError(
            f"At {current:g} mi/week there is not enough running base for a structured plan. "
            f"Build to at least {min_weekly_miles(3, False):g} mi/week first, then run init again."
        )

    def feasible_runs(text: str) -> int:
        count = parse_number(text, 3, 6, True)
        need = min_weekly_miles(count, count >= 4 and years >= 1)
        if current < need:
            raise ValueError(
                f"{count} runs per week needs about {need:g} mi/week; you reported {current:g}. Choose fewer."
            )
        return count

    runs = q.get(
        "runs_per_week", "Days per week you can run (3-6)", feasible_runs,
        4 if current >= min_weekly_miles(4, years >= 1) else 3,
    )
    recovery_weeks = q.get(
        "recovery_weeks", f"Easy-only weeks needed first, e.g. after a race or injury (0-{MAX_RECOVERY_WEEKS})",
        lambda t: parse_number(t, 0, MAX_RECOVERY_WEEKS, True), 0,
    )
    q.section("Recent race or time trial (used to set quality paces; give a maximal effort)")
    race_key = q.get(
        "race_distance", "Race distance (5k, 10k, half, marathon)", lambda t: parse_choice(t, tuple(RACE_DISTANCES)),
        goal,
    )
    race_seconds = q.get("race_time", "Finish time (H:MM:SS or MM:SS)", parse_time)
    race_day = q.get(
        "race_date", "Race date (YYYY-MM-DD)", lambda t: _past(parse_date(t), today),
    )
    q.section("Heart rate")
    age = q.get("age", "Age", lambda t: parse_number(t, 10, 100, True))
    max_hr = q.get("max_hr", "Maximum heart rate (bpm)", lambda t: parse_number(t, 120, 230, True), 220 - int(age))
    resting_hr = q.get("resting_hr", "Resting heart rate (bpm)", lambda t: parse_number(t, 30, 100, True))
    lthr = q.get(
        "lthr_bpm", "Lactate-threshold heart rate (bpm; Enter to estimate at 88% of max)",
        lambda t: parse_number(t, 100, 220, True), round(0.88 * max_hr),
    )
    if not resting_hr < lthr <= max_hr:
        raise ValueError("Heart rates must satisfy resting < lactate-threshold <= maximum")
    trimp = q.get(
        "trimp_model", "Training-load model (hrr_minutes, male, female)",
        lambda t: parse_choice(t, TRIMP_MODELS), "hrr_minutes",
    )
    q.section("Schedule")
    return {
        "goal": goal, "start": start.isoformat(), "goal_date": goal_date.isoformat(),
        "experience_years": years,
        "current_weekly_miles": current, "recent_peak_weekly_miles": peak,
        "longest_recent_run_miles": longest, "runs_per_week": runs, "recovery_weeks": recovery_weeks,
        "race_distance_meters": RACE_DISTANCES[race_key], "race_seconds": race_seconds,
        "race_day": race_day.isoformat(), "age": age, "max_hr": max_hr, "resting_hr": resting_hr,
        "lthr": lthr, "trimp_model": trimp,
        "timezone": q.get("timezone", "Timezone (IANA name)", _timezone, "America/Los_Angeles"),
        "start_time": q.get("start_time", "Workout start time (HH:MM:SS)", _clock, "07:00:00"),
    }


def _monday(day: date, today: date) -> date:
    if day.weekday() != 0:
        raise ValueError("Training must start on a Monday")
    if day < today - timedelta(days=6):
        raise ValueError("The start date is in the past; choose this week's or a later Monday")
    return day


def _sunday(day: date, start: date) -> date:
    if day.weekday() != 6:
        raise ValueError("The race date must be a Sunday (long runs and the race are on Sunday)")
    weeks = ((day - start).days + 1) // 7
    if not MIN_WEEKS <= weeks <= MAX_WEEKS:
        raise ValueError(f"The program must be {MIN_WEEKS}-{MAX_WEEKS} weeks; this one is {weeks}")
    return day


def _past(day: date, today: date) -> date:
    if day > today:
        raise ValueError("The race result must be in the past")
    return day


def _timezone(text: str) -> str:
    try:
        ZoneInfo(text.strip())
    except Exception:
        raise ValueError("Enter an IANA timezone such as America/New_York") from None
    return text.strip()


def _clock(text: str) -> str:
    try:
        datetime.fromisoformat(f"2026-01-01T{text.strip()}")
    except ValueError:
        raise ValueError("Enter a time such as 07:00:00") from None
    return text.strip()


def build_config(a: dict[str, Any]) -> dict[str, Any]:
    meters, seconds = a["race_distance_meters"], a["race_seconds"]
    bands = pace_bands_from_race(meters, seconds)
    double = a["runs_per_week"] >= 4 and a["experience_years"] >= 1
    program_table = {
        "goal": a["goal"], "start": a["start"], "goal_date": a["goal_date"],
        "recovery_weeks": a["recovery_weeks"], "runs_per_week": a["runs_per_week"],
        "experience_years": a["experience_years"], "current_weekly_miles": a["current_weekly_miles"],
        "recent_peak_weekly_miles": a["recent_peak_weekly_miles"],
        "longest_recent_run_miles": a["longest_recent_run_miles"], "pace_bands": bands,
    }
    draft = {"program": program_table}
    ceiling = a.get("weekly_miles") or max(
        math.ceil(max(a["current_weekly_miles"], a["recent_peak_weekly_miles"]) * 1.1),
        math.ceil(minimum_weekly_ceiling(program_for(draft))),
    )
    long_run = a.get("long_run_miles") or max(GOAL_LONG_RUN[a["goal"]], math.ceil(a["longest_recent_run_miles"] * 1.1))
    return {
        "timezone": a["timezone"], "start_time": a["start_time"],
        "summary_hour": 20, "quiet_start": 22, "quiet_end": 7,
        "history_days": 730, "detail_days": 60, "recovery_days": 60,
        "agent_timeout_seconds": 240, "copilot_command": "copilot",
        "model": "", "state_directory": "state", "plan_file": "training-plan.json",
        "athlete": {
            "age": a["age"], "lthr_bpm": a["lthr"], "max_hr_estimate": a["max_hr"],
            "resting_hr_reported": a["resting_hr"], "subjective_checkins": False,
        },
        "limits": {
            "weekly_miles": ceiling, "running_days": a["runs_per_week"],
            "weekday_miles": max(6, math.ceil(ceiling * 0.2)), "quality_miles": 6,
            "long_run_miles": long_run, "quality_separation_hours": 48,
            "quality_sessions": 2 if double else 1, "increase_per_workout_miles": 1,
            "cycling_minutes": 45,
        },
        "metrics": {
            "trimp_model": a["trimp_model"],
            "race_results": [{"day": a["race_day"], "distance_meters": meters, "seconds": seconds}],
        },
        "program": program_table,
    }


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(_scalar(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k} = {_scalar(v)}" for k, v in value.items()) + " }"
    raise TypeError(type(value).__name__)


def to_toml(table: dict[str, Any], prefix: str = "") -> str:
    lines = [f"{k} = {_scalar(v)}" for k, v in table.items() if not isinstance(v, dict)]
    text = "\n".join(lines)
    for key, value in table.items():
        if isinstance(value, dict):
            name = prefix + key
            text += f"\n\n[{name}]\n" + to_toml(value, name + ".")
    return text


def preview(plan: list[Workout], start: date, weeks: int) -> list[str]:
    rows = []
    for week in range(weeks):
        first = start + timedelta(days=7 * week)
        runs = [w for w in plan if w.running and first.isoformat() <= w.day <= (first + timedelta(days=6)).isoformat()]
        long_run = max((w.miles for w in runs), default=0)
        rows.append(
            f"  Week {week + 1:>2} ({first}): {sum(w.miles for w in runs):>5g} mi, {len(runs)} runs, "
            f"{sum(w.quality for w in runs)} quality, longest {long_run:g} mi"
        )
    return rows


def cautions(a: dict[str, Any], today: date) -> list[str]:
    notes = []
    if a["current_weekly_miles"] < GOAL_RECOMMENDED_WEEKLY[a["goal"]]:
        notes.append(
            f"Your recent {a['current_weekly_miles']:g} mi/week is low for a {GOALS[a['goal']][0]} goal; "
            "consider a later date or a coach's advice."
        )
    if (today - date.fromisoformat(a["race_day"])).days > STALE_RACE_DAYS:
        notes.append("Your race result is more than 12 weeks old; paces may not match current fitness.")
    if a["timezone"] != "America/Los_Angeles":
        notes.append(
            "The bundled Windows scheduling scripts assume Pacific Time; see the README before "
            "registering the schedule."
        )
    return notes


def run_init(
    root: Path, *, answers_file: Path | None = None, ask: Ask = input, say: Say = print,
    today: date | None = None, assume_yes: bool = False,
) -> int:
    target = root / "config.toml"
    if target.exists():
        raise ValueError("config.toml already exists; init never overwrites it. Rename or remove it first.")
    today = today or date.today()
    answers = json.loads(answers_file.read_text(encoding="utf-8")) if answers_file else None
    if answers is not None and not isinstance(answers, dict):
        raise ValueError("The answers file must contain one JSON object")
    say("EnduranceAgent setup. Answer a few questions; press Enter to accept a [default].")
    say("This tool produces a conservative starting plan, not medical advice.")
    collected = collect(Questionnaire(ask, say, answers), today)
    optional = {k: answers[k] for k in ("weekly_miles", "long_run_miles") if answers and k in answers}
    config = build_config({**collected, **optional})
    config = tomllib.loads(to_toml(config))
    check_config(config)
    program = program_for(config)
    plan = generate_plan(config)
    say(f"\nYour {program.goal_label} plan: {program.start} to {program.end} ({program.weeks} weeks)")
    for row in preview(plan, program.start, program.weeks):
        say(row)
    say(f"Weekly mileage ceiling {config['limits']['weekly_miles']} mi; long-run ceiling "
        f"{config['limits']['long_run_miles']} mi.")
    for note in cautions(collected, today):
        say(f"CAUTION: {note}")
    if answers is None and not assume_yes and ask("\nWrite config.toml? [Y/n]: ").strip().lower() in {"n", "no"}:
        say("Nothing written.")
        return 1
    header = (
        "# Generated by `endurance-agent init`. Private: do not commit.\n"
        "# Review every value before approving any plan.\n"
    )
    target.write_text(header + to_toml(config) + "\n", encoding="utf-8")
    say(f"\nWrote {target.name}. Next: build-plan, then plan, then review before approving.")
    return 0
