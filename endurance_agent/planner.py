"""Conservative, transparent plan generator for configured (non-legacy) programs.

The generated plan is a starting hypothesis. It is validated by the same guards as
every other plan and still requires explicit human approval before anything is published.
"""
from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

from .program import MILE, Program, program_for, week_types
from .training import Workout, initial_plan, render, validate_plan

# Day offsets from Monday (0). Monday is always a rest day.
RUN_DAYS = {3: (2, 4, 6), 4: (1, 2, 4, 6), 5: (1, 2, 4, 5, 6), 6: (1, 2, 3, 4, 5, 6)}
LONG_SHARE = {3: 0.40, 4: 0.35, 5: 0.30, 6: 0.30}
EASY_WEIGHT = {1: 1.0, 2: 1.0, 3: 0.8, 4: 1.0, 5: 0.9}
INTERVALS = ["reintro", "short_intervals", "half_mile_intervals", "half_mile_intervals", "mile_intervals"]
TEMPOS = ["short_tempo", "short_tempo", "cruise_tempo", "cruise_tempo", "continuous_tempo"]
WEEKLY_GROWTH = 1.08
CUTBACK, TAPER, RECOVERY = 0.8, 0.75, 0.7
MIN_EASY_MILES = 2.0

# Seconds per mile relative to the 5K-equivalent pace: (faster edge, slower edge).
PACE_OFFSETS = {
    "reintro": (15, 30), "tuneup": (10, 25),
    "short_intervals": (5, 20), "half_mile_intervals": (5, 20), "mile_intervals": (15, 30),
    "short_tempo": (30, 45), "cruise_tempo": (25, 40), "continuous_tempo": (30, 45),
}
RIEGEL_EXPONENT = 1.06


def round_half(value: float) -> float:
    return math.floor(value * 2 + 0.5) / 2


def five_k_pace_seconds_per_mile(distance_meters: float, seconds: float) -> float:
    """Riegel-equivalent 5K pace from a recent maximal effort (an estimate, not a measurement)."""
    five_k = seconds * (5000 / distance_meters) ** RIEGEL_EXPONENT
    return five_k / (5000 / MILE)


def pace_bands_from_race(distance_meters: float, seconds: float) -> dict[str, list[int]]:
    pace = five_k_pace_seconds_per_mile(distance_meters, seconds)
    bands = {
        name: [int(5 * round((pace + low) / 5)), int(5 * round((pace + high) / 5))]
        for name, (low, high) in PACE_OFFSETS.items()
    }
    if not all(180 <= value <= 1800 for pair in bands.values() for value in pair):
        raise ValueError("The race result produces paces outside the supported 3:00-30:00 per mile range")
    return bands


def race_day_miles(program: Program) -> float:
    return math.ceil((0.5 + program.goal_miles + 0.3) * 2) / 2


_MIN_MILES: dict[str, float] = {}


def min_miles(template: str, config: dict[str, Any]) -> float:
    """Smallest half-mile total for which the recipe renders with a valid cool-down."""
    if template not in _MIN_MILES:
        for tenths in range(20, 200, 5):
            try:
                render(Workout("probe", "2000-01-03", template, tenths / 10), config)
            except ValueError:
                continue
            _MIN_MILES[template] = tenths / 10
            break
        else:
            raise ValueError(f"No valid distance found for {template}")
    return _MIN_MILES[template]


def minimum_weekly_ceiling(program: Program) -> float:
    """Smallest weekly ceiling that fits a race week: race, short tune-up, and shakeout."""
    return race_day_miles(program) + 3.5 + 2.0


def min_weekly_miles(runs: int, double: bool) -> float:
    """Smallest realistic week: a 3-mile long run, minimum-size quality, and 2-mile easy runs."""
    quality = 2 if double else 1
    return 3.0 + 3.5 * quality + MIN_EASY_MILES * (runs - 1 - quality)


def _fit(sequence: list[str], index: int, ceiling: float, config: dict[str, Any]) -> str:
    index = min(index, len(sequence) - 1)
    while index >= 0:
        if min_miles(sequence[index], config) <= ceiling:
            return sequence[index]
        index -= 1
    raise ValueError(f"The quality-distance ceiling ({ceiling:g} mi) is too low for any workout")


def _quality(kind: str, build_index: int, double: bool, ceiling: float, config: dict[str, Any]) -> dict[int, str]:
    if kind == "recovery":
        return {}
    if kind == "cutback":
        picks = {2: "reintro", 4: "short_tempo"}
    elif kind == "taper":
        picks = {2: "short_intervals", 4: "short_tempo"}
    elif double:
        picks = {2: INTERVALS[min(build_index, 4)], 4: TEMPOS[min(build_index, 4)]}
    elif build_index % 2 == 0:
        picks = {2: INTERVALS[min(build_index // 2, 4)]}
    else:
        picks = {2: TEMPOS[min(build_index // 2, 4)]}
    if not double:
        picks = {2: picks[2]}
    result = {}
    for offset, template in picks.items():
        sequence = INTERVALS if template in INTERVALS else TEMPOS
        result[offset] = _fit(sequence, sequence.index(template), ceiling, config)
    return result


def _distribute(
    total: float, long_miles: float, quality: dict[int, str], runs: int,
    day_cap: float, config: dict[str, Any],
) -> dict[int, tuple[str, float]]:
    days = RUN_DAYS[runs]
    week: dict[int, tuple[str, float]] = {6: ("long", long_miles)}
    for offset, template in quality.items():
        week[offset] = (template, min_miles(template, config))
    easy = [d for d in days if d not in week]
    fixed = sum(miles for _, miles in week.values())
    # An easy day should never be longer than the Sunday long run.
    day_cap = min(day_cap, max(long_miles, MIN_EASY_MILES))
    if easy:
        target = min(max(round_half(total - fixed), MIN_EASY_MILES * len(easy)), day_cap * len(easy))
        weights = sum(EASY_WEIGHT[d] for d in easy)
        shares = {d: min(max(round_half(target * EASY_WEIGHT[d] / weights), MIN_EASY_MILES), day_cap) for d in easy}
        difference = target - sum(shares.values())
        for day in sorted(easy, key=lambda d: -EASY_WEIGHT[d]) * 4:
            if difference == 0:
                break
            step = 0.5 if difference > 0 else -0.5
            if MIN_EASY_MILES <= shares[day] + step <= day_cap:
                shares[day] += step
                difference -= step
        for day, miles in shares.items():
            week[day] = ("recovery" if day == 3 else "easy", miles)
    return week


def _fit_week(
    total: float, long_miles: float, quality: dict[int, str], runs: int,
    day_cap: float, cap: float, config: dict[str, Any],
) -> dict[int, tuple[str, float]]:
    """Distribute a week, then trim quality and long-run distance until it fits the weekly ceiling."""
    quality = dict(quality)
    while True:
        week = _distribute(total, long_miles, quality, runs, day_cap, config)
        if sum(miles for _, miles in week.values()) <= cap + 1e-6:
            return week
        if 4 in quality:
            quality.pop(4)
        elif any(t not in {"reintro", "short_tempo"} for t in quality.values()):
            quality = {d: "reintro" for d in quality}
        elif long_miles > MIN_EASY_MILES + 1:
            long_miles -= 0.5
        else:
            raise ValueError(
                f"A {cap:g} mi weekly ceiling cannot fit {runs} runs per week; raise the ceiling or run fewer days"
            )


def _race_week(
    program: Program, peak: float, runs: int, double: bool, config: dict[str, Any], cap: float,
) -> dict[int, tuple[str, float]]:
    week: dict[int, tuple[str, float]] = {6: ("time_trial", race_day_miles(program)), 5: ("easy", 2.0)}
    week[2] = ("tuneup", max(min_miles("tuneup", config), 3.5)) if double else ("easy", 3.0)
    optional = [
        (1, ("easy", min(4.0, max(MIN_EASY_MILES, round_half(0.2 * peak))))),
        (3, ("recovery", 3.0)),
    ]
    for offset, entry in optional:
        if offset in RUN_DAYS[runs] and len(week) < runs:
            week[offset] = entry
    while sum(miles for _, miles in week.values()) > cap:
        removable = [d for d in (3, 1) if d in week]
        if not removable:
            break
        week.pop(removable[0])
    return week


def generate_plan(config: dict[str, Any]) -> list[Workout]:
    program = program_for(config)
    if program.legacy:
        raise ValueError("The built-in program has a fixed plan")
    table, limits = config["program"], config["limits"]
    runs = table["runs_per_week"]
    double = runs >= 4 and table["experience_years"] >= 1 and limits["quality_sessions"] >= 2
    base, cap = float(table["current_weekly_miles"]), float(limits["weekly_miles"])
    long_cap, day_cap = float(limits["long_run_miles"]), float(limits["weekday_miles"])
    share = LONG_SHARE[runs]
    kinds = week_types(program.weeks, table["recovery_weeks"])
    level, build_index = base, 0
    last_build = (base, min(table["longest_recent_run_miles"], long_cap))
    previous_long = float(table["longest_recent_run_miles"])
    plan: list[Workout] = []
    for index, kind in enumerate(kinds):
        if kind == "race":
            week = _race_week(program, last_build[0], runs, double, config, cap)
        else:
            quality_cap = min(float(limits["quality_miles"]), max(3.5, 0.25 * (last_build[0] if kind != "build" else level)))
            quality = _quality(kind, build_index, double, quality_cap, config)
            if kind == "recovery":
                total = RECOVERY * base
                long_miles = min(share * total, long_cap, previous_long)
            elif kind == "build":
                total = min(cap, level)
                long_miles = min(share * total, long_cap, previous_long + (1.0 if index else 0.5))
                level = min(cap, level * WEEKLY_GROWTH)
                build_index += 1
            elif kind == "cutback":
                total, long_miles = CUTBACK * last_build[0], CUTBACK * last_build[1]
            else:
                total, long_miles = TAPER * last_build[0], 0.7 * last_build[1]
            long_miles = max(round_half(long_miles), MIN_EASY_MILES + 1)
            week = _fit_week(round_half(total), long_miles, quality, runs, day_cap, cap, config)
            if kind in {"build", "recovery"}:
                previous_long = long_miles
            if kind == "build":
                last_build = (sum(miles for _, miles in week.values()), long_miles)
        for offset in range(7):
            template, miles = week.get(offset, ("rest", 0))
            day = program.start + timedelta(days=7 * index + offset)
            plan.append(Workout(f"w{index + 1:02d}-d{offset}", day.isoformat(), template, miles))
    validate_plan(plan, config)
    return plan


def plan_for(config: dict[str, Any]) -> list[Workout]:
    return initial_plan() if program_for(config).legacy else generate_plan(config)
