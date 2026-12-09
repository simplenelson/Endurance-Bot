"""Training-program definition: dates, pace bands, and guard windows.

Without a ``[program]`` table in the configuration the original, author-specific
program (``LEGACY``) is used unchanged. A ``[program]`` table, normally written by
``endurance-agent init``, defines a different program for the same guarded workflow.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

MILE = 1609.344
FOREVER = "9999-12-31"

# Goal key -> (display label, distance in meters). Marathon is deliberately unsupported:
# its race-day distance would exceed any sensible long-run ceiling.
GOALS: dict[str, tuple[str, float]] = {
    "5k": ("5K", 5000.0),
    "10k": ("10K", 10000.0),
    "half": ("half-marathon", 21097.5),
}
PACED_TEMPLATES = (
    "reintro", "short_intervals", "half_mile_intervals", "mile_intervals",
    "short_tempo", "cruise_tempo", "continuous_tempo", "tuneup",
)
MIN_WEEKS, MAX_WEEKS = 8, 24
MAX_RECOVERY_WEEKS = 3

LEGACY_HM_LONG = {
    "hm_long_intro": ("2026-12-27", 4, 1),
    "hm_long_progression": ("2027-01-10", 5, 1.5),
}
LEGACY_PACE_BANDS = {
    "reintro": (440, 460),
    "short_intervals": (430, 450),
    "half_mile_intervals": (440, 460),
    "mile_intervals": (450, 465),
    "short_tempo": (475, 490),
    "cruise_tempo": (470, 485),
    "continuous_tempo": (470, 485),
    "tuneup": (440, 460),
}


@dataclass(frozen=True)
class Program:
    legacy: bool
    start: date
    end: date
    recovery_end: date
    goal_label: str
    goal_miles: float
    recovery_label: str
    pace_bands: dict[str, tuple[int, int]]
    hm_long: dict[str, tuple[str, int, float]]
    # Inclusive ISO-date windows where automatic increases and faster paces are blocked.
    freeze_windows: tuple[tuple[str, str], ...]
    quality_intro: str
    time_trial_intro: str
    race_exempt_from_long_cap: bool
    # Intervals.icu calendar range (oldest, newest) read for ownership/conflict checks.
    calendar_window: tuple[str, str]
    context: dict[str, Any]

    @property
    def weeks(self) -> int:
        return ((self.end - self.start).days + 1) // 7

    def frozen(self, day: str) -> bool:
        return any(first <= day <= last for first, last in self.freeze_windows)


def week_types(weeks: int, recovery_weeks: int) -> list[str]:
    """Return recovery/build/cutback/taper/race for each week of a generated program."""
    types = []
    build_index = 0
    for week in range(weeks):
        if week < recovery_weeks:
            types.append("recovery")
        elif week == weeks - 1:
            types.append("race")
        elif week == weeks - 2:
            types.append("taper")
        else:
            build_index += 1
            types.append("cutback" if build_index % 4 == 0 and week < weeks - 3 else "build")
    return types


def _legacy() -> Program:
    return Program(
        legacy=True,
        start=date(2026, 11, 9), end=date(2027, 1, 24), recovery_end=date(2026, 11, 22),
        goal_label="half-marathon", goal_miles=21097.5 / MILE,
        recovery_label="post-marathon recovery",
        pace_bands=dict(LEGACY_PACE_BANDS), hm_long=dict(LEGACY_HM_LONG),
        freeze_windows=(("2026-12-14", "2026-12-20"), ("2027-01-11", FOREVER)),
        quality_intro=(
            "Controlled quality, not an all-out test. Tempo RPE 6-7/10; intervals 7-8/10. "
            "Do not chase pace uphill. Threshold estimate and performance evidence differ; "
            "These targets were made 15 sec/mi faster at the athlete's request, not from "
            "new fitness evidence. They are provisional prescriptions, not measured physiological zones."
        ),
        time_trial_intro=(
            "Solo half-marathon time trial: self-paced, no imposed pace target. "
            "Start conservatively, settle by feel, then assess after halfway. "
            "21.0975 km (13.109379 mi) test plus 0.5 mi warm-up and remaining cool-down."
        ),
        race_exempt_from_long_cap=False,
        calendar_window=("2026-10-01", "2027-03-01"),
        context={
            "purpose": "Running-focused preparation for a best-effort, mostly-flat solo half-marathon time trial.",
            "start": "2026-11-09", "goal_date": "2027-01-24",
            "goal_distance_km": 21.0975, "goal_time": "No fixed time target; assess sustainable performance.",
            "recovery": "Conservative return after Chicago and November 1 NYC marathons; no quality November 9-22.",
            "priorities": "Recovery, sustainable consistency, mostly easy running, then controlled quality and taper.",
            "schedule": "Sunday long runs; normally Wednesday/Friday quality, but Dec 27 and Jan 10 conditional HM long runs replace Friday quality. Preserve manual calendar edits.",
            "hm_long_runs": (
                "Dec 27: 12 mi with optional 2 x 1 mi current HM effort; Jan 10: 14 mi with "
                "optional 2 x 1.5 mi only after tolerating December's blocks and recovery. "
                "Both count as quality; Friday stays easy and weekly mileage is unchanged. "
                "Default entirely easy unless a near-date review supports recovery and consistent "
                "easy running without reported pain/persistent fatigue; missing evidence is not "
                "clearance. Review these sessions as they approach and replace with long/easy/rest "
                "when uncertain. No goal/tempo-derived numeric pace or automatic HM pace offsets."
            ),
            "cycling": "Optional easy FTP-based maintenance, additional load rather than recovery credit; no swimming.",
            "pace_revision": "Quality targets made 15 sec/mi faster at athlete request, not new measured fitness evidence.",
        },
    )


LEGACY = _legacy()


def _number(table: dict[str, Any], key: str, low: float, high: float) -> float:
    value = table.get(key)
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"program.{key} must be a number from {low:g} to {high:g}")
    return value


def _iso(table: dict[str, Any], key: str) -> date:
    value = table.get(key)
    if not isinstance(value, str):
        raise ValueError(f"program.{key} must be an ISO date string")
    return date.fromisoformat(value)


def parse_pace_bands(raw: Any) -> dict[str, tuple[int, int]]:
    if not isinstance(raw, dict) or set(raw) != set(PACED_TEMPLATES):
        raise ValueError("program.pace_bands must define exactly: " + ", ".join(PACED_TEMPLATES))
    bands = {}
    for name, pair in raw.items():
        if (
            not isinstance(pair, list) or len(pair) != 2 or
            not all(type(v) is int for v in pair) or not 180 <= pair[0] < pair[1] <= 1800
        ):
            raise ValueError(f"program.pace_bands.{name} must be [faster, slower] whole seconds per mile")
        bands[name] = (pair[0], pair[1])
    return bands


def from_table(table: dict[str, Any]) -> Program:
    if not isinstance(table, dict):
        raise ValueError("program must be a configuration table")
    goal = table.get("goal")
    if goal not in GOALS:
        raise ValueError("program.goal must be one of: " + ", ".join(GOALS))
    label, meters = GOALS[goal]
    start, end = _iso(table, "start"), _iso(table, "goal_date")
    if start.weekday() != 0:
        raise ValueError("program.start must be a Monday")
    if end.weekday() != 6:
        raise ValueError("program.goal_date must be a Sunday")
    weeks = ((end - start).days + 1) // 7
    if end < start or not MIN_WEEKS <= weeks <= MAX_WEEKS:
        raise ValueError(f"The program must span {MIN_WEEKS} to {MAX_WEEKS} whole weeks")
    recovery_weeks = table.get("recovery_weeks")
    if type(recovery_weeks) is not int or not 0 <= recovery_weeks <= MAX_RECOVERY_WEEKS:
        raise ValueError(f"program.recovery_weeks must be a whole number from 0 to {MAX_RECOVERY_WEEKS}")
    if weeks - recovery_weeks < 6:
        raise ValueError("The program needs at least 6 weeks after the recovery phase")
    runs = table.get("runs_per_week")
    if type(runs) is not int or not 3 <= runs <= 6:
        raise ValueError("program.runs_per_week must be a whole number from 3 to 6")
    _number(table, "experience_years", 0, 80)
    _number(table, "current_weekly_miles", 3, 150)
    _number(table, "recent_peak_weekly_miles", 3, 200)
    _number(table, "longest_recent_run_miles", 1, 40)
    bands = parse_pace_bands(table.get("pace_bands"))
    types = week_types(weeks, recovery_weeks)
    freeze = [
        ((start + timedelta(days=7 * i)).isoformat(), (start + timedelta(days=7 * i + 6)).isoformat())
        for i, kind in enumerate(types) if kind == "cutback"
    ]
    freeze.append(((start + timedelta(days=7 * (weeks - 2))).isoformat(), FOREVER))
    recovery_end = start + timedelta(days=7 * recovery_weeks - 1)
    miles = meters / MILE
    km = meters / 1000
    recovery = (
        f"{recovery_weeks} initial easy-only week(s); no quality through {recovery_end.isoformat()}."
        if recovery_weeks else "No initial recovery phase was requested."
    )
    return Program(
        legacy=False, start=start, end=end, recovery_end=recovery_end,
        goal_label=label, goal_miles=miles, recovery_label="recovery phase",
        pace_bands=bands, hm_long={},
        freeze_windows=tuple(freeze),
        quality_intro=(
            "Controlled quality, not an all-out test. Tempo RPE 6-7/10; intervals 7-8/10. "
            "Do not chase pace uphill. Pace targets are provisional, derived from a recent race "
            "result; they are not measured physiological zones."
        ),
        time_trial_intro=(
            f"{label} goal race or time trial: self-paced, no imposed pace target. "
            "Start conservatively, settle by feel, then assess after halfway. "
            f"{km:g} km ({miles:.6f} mi) test plus 0.5 mi warm-up and remaining cool-down."
        ),
        race_exempt_from_long_cap=True,
        calendar_window=(
            (start - timedelta(days=30)).isoformat(), (end + timedelta(days=30)).isoformat(),
        ),
        context={
            "purpose": f"Running-focused preparation for a best-effort {label} race or time trial.",
            "start": start.isoformat(), "goal_date": end.isoformat(),
            "goal_distance_km": round(km, 4),
            "goal_time": "No fixed time target; assess sustainable performance.",
            "recovery": recovery,
            "priorities": "Sustainable consistency, mostly easy running, then controlled quality and taper.",
            "schedule": (
                f"{runs} runs per week with Sunday long runs; quality on Wednesday/Friday when scheduled. "
                "Every fourth build week is a cutback and the last two weeks are a taper. "
                "Preserve manual calendar edits."
            ),
            "athlete_background": {
                "years_running": table["experience_years"],
                "weekly_miles_when_planned": table["current_weekly_miles"],
                "recent_peak_weekly_miles": table["recent_peak_weekly_miles"],
                "longest_recent_run_miles": table["longest_recent_run_miles"],
            },
            "cycling": "Optional easy FTP-based maintenance, additional load rather than recovery credit; no swimming.",
        },
    )


def program_for(config: dict[str, Any] | None) -> Program:
    if not config or "program" not in config:
        return LEGACY
    return from_table(config["program"])
