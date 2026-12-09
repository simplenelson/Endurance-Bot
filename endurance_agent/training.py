from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

MILE = 1609.344
HALF_MARATHON_MILES = 21097.5 / MILE
START = date(2026, 11, 9)
END = date(2027, 1, 24)
RECOVERY_END = date(2026, 11, 22)
HM_LONG_RECIPES = {
    "hm_long_intro": ("2026-12-27", 4, 1),
    "hm_long_progression": ("2027-01-10", 5, 1.5),
}
QUALITY = {
    "reintro", "short_intervals", "half_mile_intervals", "mile_intervals",
    "short_tempo", "cruise_tempo", "continuous_tempo", "tuneup", "time_trial",
} | HM_LONG_RECIPES.keys()
TEMPLATES = QUALITY | {"easy", "recovery", "long", "rest", "bike"}
PACE_BANDS = {
    "reintro": (440, 460),
    "short_intervals": (430, 450),
    "half_mile_intervals": (440, 460),
    "mile_intervals": (450, 465),
    "short_tempo": (475, 490),
    "cruise_tempo": (470, 485),
    "continuous_tempo": (470, 485),
    "tuneup": (440, 460),
}
PACE_FAMILIES = {
    template: "tempo" if "tempo" in template else "interval"
    for template in PACE_BANDS
}
PACE_STEP_SECONDS = 10
PACE_REVIEW_DAYS = 7


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


@dataclass(frozen=True)
class Workout:
    id: str
    day: str
    template: str
    miles: float
    pace_offset_seconds: int = 0

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> Workout:
        required = {"id", "day", "template", "miles"}
        if not required <= set(raw) or set(raw) - required - {"pace_offset_seconds"}:
            raise ValueError("Workout requires id, day, template, miles; only pace_offset_seconds is optional")
        if not all(isinstance(raw[k], str) for k in ("id", "day", "template")):
            raise ValueError("Workout identifiers and dates must be strings")
        if type(raw["miles"]) not in (int, float) or not math.isfinite(raw["miles"]):
            raise ValueError("Workout miles must be a finite number")
        date.fromisoformat(raw["day"])
        if raw["template"] not in TEMPLATES or raw["miles"] < 0:
            raise ValueError("Unknown template or negative distance")
        offset = raw.get("pace_offset_seconds", 0)
        if type(offset) is not int:
            raise ValueError("Pace offset must be integer seconds per mile")
        if raw["template"] not in PACE_BANDS and offset:
            raise ValueError("Only paced quality templates accept a pace offset")
        if raw["template"] in PACE_BANDS and not all(
            180 <= seconds + offset <= 1800 for seconds in PACE_BANDS[raw["template"]]
        ):
            raise ValueError("Pace target outside supported 3:00-30:00 per mile range")
        return cls(**raw)

    @property
    def quality(self) -> bool:
        return self.template in QUALITY

    @property
    def running(self) -> bool:
        return self.template not in {"rest", "bike"}

    def payload(self, config: dict[str, Any]) -> dict[str, Any]:
        description = render(self, config)
        name = self.template.replace("_", " ").title()
        if self.template in HM_LONG_RECIPES:
            name = "Long Run | Optional HM Effort"
        return {
            "external_id": f"endurance-agent-{self.id}",
            "category": "WORKOUT",
            "start_date_local": f"{self.day}T{config['start_time']}",
            "type": "Ride" if self.template == "bike" else "Run",
            "name": f"EA | {'Optional ' if self.template == 'bike' else ''}{name}",
            "description": description,
        }


def pace_label(w: Workout) -> str:
    if w.template in HM_LONG_RECIPES:
        return "conditional HM effort; otherwise easy"
    if w.template not in PACE_BANDS:
        return "self-paced" if w.template == "time_trial" else "HR/effort-based"
    return "-".join(
        f"{seconds // 60}:{seconds % 60:02d}"
        for base in PACE_BANDS[w.template]
        for seconds in [base + w.pace_offset_seconds]
    ) + "/mi"


def faster_pace(old: Workout, new: Workout) -> bool:
    baseline = old.pace_offset_seconds if PACE_FAMILIES.get(old.template) == PACE_FAMILIES.get(new.template) else 0
    return new.template in PACE_BANDS and new.pace_offset_seconds < baseline


def render(w: Workout, config: dict[str, Any]) -> str:
    Workout.parse(asdict(w))
    lt = config["athlete"]["lthr_bpm"]
    # Broaden the practical easy band downward without raising its LTHR-based ceiling.
    recovery_low, recovery_high = math.ceil(.75 * lt), math.floor(.849 * lt)
    easy_low, easy_high = math.ceil(.85 * lt) - 10, math.floor(.89 * lt)
    # Intervals accepts % LTHR, not literal BPM targets. Preserve the BPM endpoints.
    recovery = f"{100 * recovery_low / lt:.6f}-{100 * recovery_high / lt:.6f}% LTHR"
    easy = f"{100 * easy_low / lt:.6f}-{100 * easy_high / lt:.6f}% LTHR"
    guidance = (
        "Use effort on hills/heat; slow or walk to keep easy running easy. "
        "Pace targets assume flat, cool conditions, not uphill obligations."
        f" At {lt} bpm LTHR: easy {easy_low}-{easy_high} bpm; "
        f"recovery {recovery_low}-{recovery_high} bpm. Keep Intervals running LTHR aligned."
        " Lower bounds are not minimum effort: do not accelerate just to enter a band. "
        "Use sustained HR and breathing/effort rather than chasing brief spikes or HR lag."
    )
    if w.template == "rest":
        return ""
    if w.template == "bike":
        return (
            "Optional extra aerobic cycling, not recovery credit. Skip when fatigued.\n\n"
            f"- {config['limits']['cycling_minutes']}m 50-65%\n"
        )
    if w.template in {"easy", "recovery", "long"}:
        target = recovery if w.template == "recovery" else easy
        return f"{guidance}\n\n- {w.miles:g}mi {target}\n"

    if w.template in HM_LONG_RECIPES:
        _, warmup, block = HM_LONG_RECIPES[w.template]
        cooldown = w.miles - warmup - 2 * block - 1
        if cooldown < .4:
            raise ValueError(f"{w.template} needs at least 0.4 mi cooldown")
        intro = (
            "Conditional HM-effort long run; counts as a quality day even when optional. "
            "Default: keep the entire run easy unless a near-date recovery review supports "
            "consistent easy running, reassuring recovery trends, and no reported pain or "
            "persistent fatigue. Missing evidence means easy, not permission to progress. "
            "Device data and elapsed time since NYC are not medical clearance. "
            "The two untargeted work steps below are optional, controlled CURRENT HM effort, "
            "not goal pace or the existing tempo pace band; no numeric pace target is imposed. "
            "Use sustainable effort, not an all-out test; if uncertain or symptoms appear, "
            "skip both blocks or stop/reassess as appropriate. Never make up skipped intensity. "
            "Friday stays easy, so this replaces rather than adds a quality session."
        )
        if w.template == "hm_long_progression":
            intro += (
                " Attempt the larger blocks only if the December HM-effort session and "
                "subsequent recovery were well tolerated; if skipped or uncertain, stay easy."
            )
        return "\n".join([
            intro, guidance, "", f"- Warm Up {warmup:g}mi {easy}",
            f"- {block:g}mi", f"- 1mi {easy}", f"- {block:g}mi",
            f"- Cool Down {cooldown:g}mi {easy}", "",
        ])

    pace = pace_label(w) + " Pace"
    recipes: dict[str, tuple[float, list[tuple[float, str]]]] = {
        "reintro": (1.5, [(0.125, pace), (0.125, recovery)] * 6),
        "short_intervals": (1.5, [(0.25, pace), (0.25, recovery)] * 6),
        "half_mile_intervals": (1.5, [(0.5, pace), (0.25, recovery)] * 4),
        "mile_intervals": (
            1.5,
            [(1, pace), (0.25, recovery), (1, pace), (0.25, recovery), (1, pace)],
        ),
        "short_tempo": (1.5, [(1.5, pace)]),
        "cruise_tempo": (
            1.5, [(1, pace), (0.25, recovery), (1, pace), (0.25, recovery), (1, pace)],
        ),
        "continuous_tempo": (1.5, [(3, pace)]),
        "tuneup": (1.5, [(0.125, pace), (0.125, recovery)] * 4),
        "time_trial": (0.5, [(HALF_MARATHON_MILES, "")]),
    }
    warmup, steps = recipes[w.template]
    cooldown = round(w.miles - warmup - sum(d for d, _ in steps), 6)
    if cooldown < (.3 if w.template == "time_trial" else .4):
        raise ValueError(f"{w.template} needs at least 0.4 mi cooldown")
    intro = (
        "Solo half-marathon time trial: self-paced, no imposed pace target. "
        "Start conservatively, settle by feel, then assess after halfway. "
        "21.0975 km (13.109379 mi) test plus 0.5 mi warm-up and remaining cool-down."
        if w.template == "time_trial" else
        "Controlled quality, not an all-out test. Tempo RPE 6-7/10; intervals 7-8/10. "
        "Do not chase pace uphill. Threshold estimate and performance evidence differ; "
        "These targets were made 15 sec/mi faster at the athlete's request, not from "
        "new fitness evidence. They are provisional prescriptions, not measured physiological zones."
    )
    if w.pace_offset_seconds:
        intro += (
            f" This session's quality pace band is shifted {w.pace_offset_seconds:+d} sec/mi "
            "from the approved baseline; HR-based warm-up/recovery/cool-down are unchanged."
        )
    lines = [intro, guidance, "", f"- Warm Up {warmup:g}mi {easy}"]
    lines += [
        f"- {distance:.6f}".rstrip("0").rstrip(".") + f"mi {target}".rstrip()
        for distance, target in steps
    ]
    lines.append(f"- Cool Down {cooldown:g}mi {recovery}")
    return "\n".join(lines) + "\n"


def validate_plan(
    plan: list[Workout], config: dict[str, Any],
    manual_starts: dict[str, str] | None = None,
) -> None:
    limits = config["limits"]
    manual_starts = manual_starts or {}
    if len({w.id for w in plan}) != len(plan):
        raise ValueError("Duplicate workout IDs")
    weekly: dict[date, list[Workout]] = {}
    seen: set[str] = set()
    quality: list[datetime] = []
    for w in plan:
        Workout.parse(asdict(w))
        day = date.fromisoformat(w.day)
        manual = w.id in manual_starts
        if not manual and not START <= day <= END:
            raise ValueError("Workout outside approved training block")
        render(w, config)
        if w.template in {"bike", "rest"}:
            if w.miles != 0:
                raise ValueError("Bike/rest must have zero running miles")
            continue
        if w.miles <= 0 or w.miles > limits["long_run_miles"]:
            raise ValueError("Invalid running distance or long-run ceiling exceeded")
        if w.day in seen:
            raise ValueError("Running doubles are not allowed")
        seen.add(w.day)
        if day.weekday() < 5 and w.miles > limits["weekday_miles"]:
            raise ValueError("Weekday distance ceiling exceeded")
        if w.template in HM_LONG_RECIPES and w.day != HM_LONG_RECIPES[w.template][0]:
            raise ValueError("Conditional quality requires its approved HM long-run date")
        if not manual and w.template in {"long", *HM_LONG_RECIPES} and day.weekday() != 6:
            raise ValueError("Long runs must be on Sunday")
        if w.template == "time_trial" and day != END:
            raise ValueError("Time trial must remain on January 24")
        if w.quality:
            if day <= RECOVERY_END:
                raise ValueError("No quality during initial post-marathon recovery")
            if w.template not in {"time_trial", *HM_LONG_RECIPES}:
                if not manual and day.weekday() not in (2, 4):
                    raise ValueError("Quality sessions must be Wednesday or Friday")
                if w.miles > limits["quality_miles"]:
                    raise ValueError("Quality session distance ceiling exceeded")
            quality.append(datetime.fromisoformat(
                manual_starts.get(w.id, f"{w.day}T{config['start_time']}")
            ).replace(tzinfo=ZoneInfo(config["timezone"])))
        week = day - timedelta(days=day.weekday())
        weekly.setdefault(week, []).append(w)
    for runs in weekly.values():
        if sum(w.miles for w in runs) > limits["weekly_miles"] + 1e-6:
            raise ValueError("Weekly mileage ceiling exceeded")
        if len(runs) > limits["running_days"]:
            raise ValueError("Weekly running-day ceiling exceeded")
        if sum(w.quality for w in runs) > limits["quality_sessions"]:
            raise ValueError("Weekly quality-session ceiling exceeded")
    for first, second in zip(sorted(quality), sorted(quality)[1:]):
        if (second - first).total_seconds() < limits["quality_separation_hours"] * 3600:
            raise ValueError("Insufficient quality-session separation")


def apply_changes(
    plan: list[Workout], changes: list[dict[str, Any]], config: dict[str, Any],
    now: datetime, protected: set[str], evidence_allows_progression: bool,
    manual_starts: dict[str, str] | None = None,
) -> list[Workout]:
    updated = {w.id: w for w in plan}
    seen = set()
    for change in changes:
        candidate = Workout.parse(change)
        if candidate.id in seen or candidate.id not in updated:
            raise ValueError("Duplicate or unknown change ID")
        seen.add(candidate.id)
        old = updated[candidate.id]
        if "pace_offset_seconds" not in change and candidate.template in PACE_BANDS:
            candidate = replace(candidate, pace_offset_seconds=old.pace_offset_seconds)
        if old.id in protected:
            raise ValueError("Manually edited/completed workout cannot be changed")
        old_start = datetime.fromisoformat(
            f"{old.day}T{config['start_time']}"
        ).replace(tzinfo=ZoneInfo(config["timezone"]))
        new_start = datetime.fromisoformat(
            f"{candidate.day}T{config['start_time']}"
        ).replace(tzinfo=ZoneInfo(config["timezone"]))
        if old_start <= now or new_start <= now:
            raise ValueError("Cannot change a started/past workout")
        if old.template == "bike" and candidate.template not in {"bike", "rest"}:
            raise ValueError("Cannot turn optional cycling into another run")
        if old.running and candidate.template == "bike":
            raise ValueError("Cycling is not a replacement for running")
        if old.template == "time_trial" and candidate != old:
            raise ValueError("Time trial changes require explicit human review")
        faster = faster_pace(old, candidate)
        if faster:
            baseline = old.pace_offset_seconds if PACE_FAMILIES.get(old.template) == PACE_FAMILIES.get(candidate.template) else 0
            if baseline - candidate.pace_offset_seconds > PACE_STEP_SECONDS:
                raise ValueError("Faster pace step exceeds 10 seconds per mile")
            if candidate.miles > old.miles:
                raise ValueError("Cannot increase pace and mileage in the same workout revision")
        increase = candidate.miles > old.miles or (
            candidate.quality and (not old.quality or candidate.template != old.template)
        ) or (old.template == "rest" and candidate.template != "rest") or faster
        if candidate.miles > old.miles + config["limits"]["increase_per_workout_miles"]:
            raise ValueError("Per-workout automatic increase ceiling exceeded")
        if increase and not evidence_allows_progression:
            raise ValueError("Insufficient objective evidence for progression")
        if old_start - now < timedelta(hours=24):
            same_or_reduced = (
                candidate.day == old.day and candidate.miles <= old.miles and
                (
                    candidate.template in {old.template, "rest", "recovery", "easy"} or
                    old.template in HM_LONG_RECIPES and candidate.template == "long"
                ) and
                not (candidate.quality and candidate.template != old.template)
                and not faster
            )
            if not same_or_reduced:
                raise ValueError("Next 24 hours permit reductions/cancellations only")
        if candidate.day != old.day and new_start - now < timedelta(hours=24):
            raise ValueError("Cannot move a workout into the next 24 hours")
        updated[candidate.id] = candidate
    result = list(updated.values())
    for w in result:
        old = next(original for original in plan if original.id == w.id)
        guarded = (
            w.day >= "2027-01-11" or old.day >= "2027-01-11" or
            "2026-12-14" <= w.day <= "2026-12-20" or
            "2026-12-14" <= old.day <= "2026-12-20"
        )
        if guarded and w != old and (
            w.miles > old.miles or (w.quality and w.template != old.template) or faster_pace(old, w)
        ):
            raise ValueError("No automatic mileage or intensity increases in deload/taper")
    validate_plan(result, config, manual_starts)
    return result


def validate_pace_adaptation(
    plan: list[Workout], candidate: list[Workout], activities: dict[str, Any],
    evidence: dict[str, list[str]], history: dict[str, Any], now: datetime,
) -> dict[str, Any]:
    previous = {w.id: w for w in plan}
    families = {PACE_FAMILIES[w.template] for w in candidate if faster_pace(previous[w.id], w)}
    if not families:
        return history
    if now.date() <= RECOVERY_END or now.date() >= date(2027, 1, 11) or date(2026, 12, 14) <= now.date() <= date(2026, 12, 20):
        raise ValueError("No faster pace reviews during recovery, deload, or taper")
    updated = dict(history)
    for family in families:
        last = history.get(family)
        if last and now - datetime.fromisoformat(last["at"]) < timedelta(days=PACE_REVIEW_DAYS):
            raise ValueError(f"{family} faster pace review requires 7 days between revisions")
        ids = evidence.get(family, [])
        if len(set(ids)) < 2:
            raise ValueError(f"{family} faster paces need at least two distinct evidence activities")
        days = []
        for activity_id in ids:
            activity = activities.get(activity_id)
            if not activity or "running" not in (activity["summary"].get("type") or ""):
                raise ValueError("Pace evidence must reference supplied running activities")
            started = datetime.fromisoformat(activity["summary"]["start_time"]).replace(tzinfo=now.tzinfo)
            detail = activity.get("detail")
            if not now - timedelta(days=28) <= started <= now or not isinstance(detail, dict):
                raise ValueError("Pace evidence needs detailed running activities from the last 28 days")
            if not all(
                type(detail.get(key)) in (int, float) and math.isfinite(detail[key]) and detail[key] > 0
                for key in ("avg_hr_bpm", "distance_meters", "duration_seconds")
            ):
                raise ValueError("Pace evidence needs measured HR, distance, and duration")
            days.append(started)
        if len({started.date() for started in days}) < 2:
            raise ValueError("Pace evidence needs efforts on at least two different days")
        if last and not any(
            activity_id not in last["evidence_ids"] and started > datetime.fromisoformat(last["at"])
            for activity_id, started in zip(ids, days)
        ):
            raise ValueError("Another faster pace review requires new evidence after the last revision")
        updated[family] = {"at": now.isoformat(), "evidence_ids": ids}
    return updated


def validate_remaining_load(
    plan: list[Workout], activities: dict[str, Any], config: dict[str, Any], now: datetime,
) -> None:
    current_week = now.date() - timedelta(days=now.weekday())
    weeks: dict[date, dict[str, Any]] = {}
    completed_days = set()
    for activity in activities.values():
        summary = activity["summary"]
        if "running" not in (summary.get("type") or ""):
            continue
        day = date.fromisoformat(summary["start_time"][:10])
        week = day - timedelta(days=day.weekday())
        if week < current_week or day > now.date():
            continue
        completed_days.add(day)
        total = weeks.setdefault(week, {"miles": 0.0, "days": set()})
        total["miles"] += (summary.get("distance_meters") or 0) / MILE
        total["days"].add(day)
    for workout in plan:
        day = date.fromisoformat(workout.day)
        if not workout.running or day < now.date() or day in completed_days:
            continue
        week = day - timedelta(days=day.weekday())
        total = weeks.setdefault(week, {"miles": 0.0, "days": set()})
        total["miles"] += workout.miles
        total["days"].add(day)
    for week, total in weeks.items():
        if total["miles"] > config["limits"]["weekly_miles"] + 1e-6:
            raise ValueError(f"Actual plus remaining planned mileage exceeds weekly ceiling ({week})")
        if len(total["days"]) > config["limits"]["running_days"]:
            raise ValueError(f"Actual plus remaining planned running days exceed ceiling ({week})")


def initial_plan() -> list[Workout]:
    # Mon is rest; rows contain Tue through Sun, including all warm-up/recovery miles.
    weeks = [
        ([3, 0, 3, 0, 3, 5], None, None),
        ([4, 4, 0, 4, 4, 7], None, None),
        ([4, 5, 4, 5, 4, 8], "reintro", "short_tempo"),
        ([4, 5.5, 4, 5, 4.5, 10], "short_intervals", "short_tempo"),
        ([5, 6, 4, 6, 5, 11], "half_mile_intervals", "cruise_tempo"),
        ([4, 5, 4, 5, 4, 9], "reintro", "short_tempo"),
        ([5, 6, 5, 6, 6, 12], "half_mile_intervals", None),
        ([5, 6, 6, 6, 6, 13], "half_mile_intervals", "continuous_tempo"),
        ([6, 6, 6, 6, 6, 14], "mile_intervals", None),
        ([4, 5.5, 4, 5, 4.5, 10], "short_intervals", "short_tempo"),
        ([4, 4, 3, 0, 2, 14], "tuneup", None),
    ]
    plan = []
    for week, (miles, interval, tempo) in enumerate(weeks):
        for offset, distance in enumerate([0, *miles]):
            day = START + timedelta(days=week * 7 + offset)
            template = "rest" if not distance else "easy"
            if distance and offset == 6:
                template = "time_trial" if day == END else "long"
                for hm_template, (hm_day, _, _) in HM_LONG_RECIPES.items():
                    if day.isoformat() == hm_day:
                        template = hm_template
            elif distance and offset == 2 and interval:
                template = interval
            elif distance and offset == 4 and tempo:
                template = tempo
            elif distance and offset == 3:
                template = "recovery"
            plan.append(Workout(f"w{week + 1:02d}-d{offset}", day.isoformat(), template, distance))
        if 1 <= week <= 8:
            day = START + timedelta(days=week * 7 + 1)
            plan.append(Workout(f"w{week + 1:02d}-bike", day.isoformat(), "bike", 0))
    return plan
