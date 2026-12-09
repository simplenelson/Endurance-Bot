from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any

from .training import MILE

REVIEW_DAYS = 60
MODEL_COEFFICIENTS = {"male": (0.64, 1.92), "female": (0.86, 1.67)}


def positive(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def validate_metrics_config(config: dict[str, Any]) -> None:
    settings = config.get("metrics", {})
    if not isinstance(settings, dict):
        raise ValueError("metrics must be a configuration table")
    if settings.get("trimp_model", "hrr_minutes") not in {*MODEL_COEFFICIENTS, "hrr_minutes"}:
        raise ValueError("metrics.trimp_model must be male, female, or hrr_minutes")
    athlete = config["athlete"]
    maximum, resting = athlete.get("max_hr_estimate"), athlete.get("resting_hr_reported")
    if not positive(maximum) or not positive(resting) or not resting < maximum:
        raise ValueError("Metrics require positive resting HR below maximum HR")
    races = settings.get("race_results", [])
    if not isinstance(races, list):
        raise ValueError("metrics.race_results must be a list")
    for race in races:
        if not isinstance(race, dict) or set(race) != {"day", "distance_meters", "seconds"}:
            raise ValueError("Race evidence requires exactly day, distance_meters, seconds")
        if not isinstance(race["day"], str):
            raise ValueError("Race evidence day must be an ISO date string")
        date.fromisoformat(race["day"])
        if not positive(race["distance_meters"]) or not positive(race["seconds"]):
            raise ValueError("Race distance and time must be positive finite numbers")


def trimp(seconds: float, hr: float, resting: float, maximum: float, model: str) -> float | None:
    if not all(positive(value) for value in (seconds, hr, resting, maximum)) or not resting < hr <= maximum:
        return None
    reserve = (hr - resting) / (maximum - resting)
    if model == "hrr_minutes":
        return seconds / 60 * reserve
    coefficient, exponent = MODEL_COEFFICIENTS[model]
    return seconds / 60 * reserve * coefficient * math.exp(exponent * reserve)


def workout_load(activity: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    athlete = config["athlete"]
    model = config.get("metrics", {}).get("trimp_model", "hrr_minutes")
    resting, maximum = athlete["resting_hr_reported"], athlete["max_hr_estimate"]
    summary, detail = activity["summary"], activity.get("detail") or {}
    duration = detail.get("duration_seconds", summary.get("duration_seconds"))
    hr = detail.get("avg_hr_bpm", summary.get("avg_hr_bpm"))
    result: dict[str, Any] = {
        "load": None, "method": "unavailable",
        "garmin_training_load": detail.get("training_load") if positive(detail.get("training_load")) else None,
        "garmin_training_effect": detail.get("training_effect") if positive(detail.get("training_effect")) else None,
    }
    if not positive(duration):
        result["limitation"] = "Missing or invalid activity duration."
        return result
    splits = activity.get("splits")
    laps = splits.get("laps", []) if isinstance(splits, dict) else []
    if laps and all(isinstance(lap, dict) and positive(lap.get("duration_seconds")) for lap in laps):
        covered = sum(lap["duration_seconds"] for lap in laps)
        values = [trimp(lap["duration_seconds"], lap.get("avg_hr_bpm"), resting, maximum, model) for lap in laps]
        if abs(covered - duration) <= max(1, .01 * duration) and all(value is not None for value in values):
            result.update({
                "load": round(sum(value for value in values if value is not None), 3),
                "method": "duration-weighted lap-average HR estimate",
                "limitation": "Lap averages are not the full HR time series; brief peaks and artifacts remain unresolved.",
            })
            return result
    value = trimp(duration, hr, resting, maximum, model)
    if value is None:
        result["limitation"] = "Missing HR or average HR outside configured resting/max HR bounds; no load imputed."
    else:
        result.update({
            "load": round(value, 3), "method": "whole-activity average HR estimate",
            "limitation": "Average HR smooths intervals; incomplete/invalid laps were not used.",
        })
    return result


def race_predictions(config: dict[str, Any], today: date) -> dict[str, Any]:
    results = [
        race for race in config.get("metrics", {}).get("race_results", [])
        if date.fromisoformat(race["day"]) <= today
    ]
    limitations = [
        "Riegel distance equivalence, not a measured fitness level or a forecast of improvement.",
        "Assumes a representative maximal effort and comparable course, conditions, and endurance preparation.",
        "Exponent sensitivity is not a statistical confidence interval. No automatic adjustment from easy runs or Garmin predictions.",
    ]
    if not results:
        return {"available": False, "reason": "No dated measured race/time-trial evidence configured.", "limitations": limitations}
    race = max(results, key=lambda result: result["day"])
    age = (today - date.fromisoformat(race["day"])).days
    if age >= REVIEW_DAYS:
        limitations.append(f"Baseline is {age} days old, outside the 60-day review: historical equivalence, not current-fitness confirmation.")
    predictions = {}
    for name, distance in (("5K", 5000), ("10K", 10000), ("half_marathon", 21097.5)):
        ratio = distance / race["distance_meters"]
        scenarios = [race["seconds"] * ratio ** exponent for exponent in (1.04, 1.10)]
        predictions[name] = {
            "seconds": round(race["seconds"] * ratio ** 1.06),
            "sensitivity_seconds": [round(min(scenarios)), round(max(scenarios))],
        }
    return {
        "available": True, "baseline": race, "baseline_age_days": age,
        "stale": age >= REVIEW_DAYS, "exponent": 1.06, "predictions": predictions,
        "limitations": limitations,
    }


def path_number(value: Any, path: tuple[str, ...]) -> float | None:
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value if positive(value) else None


def garmin_recovery(recovery: dict[str, Any], today: date) -> dict[str, Any]:
    fields = {
        "resting_hr_bpm": ("stats", "restingHeartRate"),
        "hrv_last_night_ms": ("hrv", "hrvSummary", "lastNightAvg"),
        "hrv_weekly_ms": ("hrv", "hrvSummary", "weeklyAvg"),
        "sleep_seconds": ("sleep", "dailySleepDTO", "sleepTimeSeconds"),
        "vo2max_estimate_ml_kg_min": ("training_status", "mostRecentVO2Max", "generic", "vo2MaxPreciseValue"),
    }
    output: dict[str, Any] = {}
    for label, path in fields.items():
        by_day = {}
        date_basis = "Garmin daily record date"
        for day, record in sorted(recovery.items()):
            if not today - timedelta(days=REVIEW_DAYS - 1) <= date.fromisoformat(day) <= today:
                continue
            value = path_number(record, path)
            if label == "vo2max_estimate_ml_kg_min":
                generic = record.get("training_status", {}).get("mostRecentVO2Max", {}).get("generic") or {}
                source_day = generic.get("calendarDate")
                if source_day:
                    day = date.fromisoformat(source_day[:10]).isoformat()
                    date_basis = "Garmin VO2max measurement date"
                else:
                    date_basis = "Garmin API record date; VO2max measurement date unavailable"
            if value is not None and today - timedelta(days=REVIEW_DAYS - 1) <= date.fromisoformat(day) <= today:
                by_day[day] = value
        observations = sorted(by_day.items())
        if not observations:
            output[label] = {"value": None, "reason": "Unavailable in cached Garmin evidence."}
            continue
        day, value = observations[-1]
        prior = [
            item for prior_day, item in observations
            if date.fromisoformat(day) - timedelta(days=28) <= date.fromisoformat(prior_day) < date.fromisoformat(day)
        ]
        output[label] = {
            "value": value, "day": day, "age_days": (today - date.fromisoformat(day)).days,
            "date_basis": date_basis,
            "prior_28_day_mean": round(sum(prior) / len(prior), 2) if prior else None,
            "prior_28_day_count": len(prior),
        }
    # Readiness is returned as a list on some devices and a dict on others.
    for day, record in sorted(recovery.items(), reverse=True):
        if not today - timedelta(days=REVIEW_DAYS - 1) <= date.fromisoformat(day) <= today:
            continue
        readiness = record.get("readiness")
        items = readiness if isinstance(readiness, list) else [readiness]
        scores = [item["score"] for item in items if isinstance(item, dict) and type(item.get("score")) in (int, float) and math.isfinite(item["score"]) and 0 <= item["score"] <= 100]
        if scores:
            output["training_readiness"] = {"values": scores, "day": day, "age_days": (today - date.fromisoformat(day)).days}
            break
    return output


def recovery_context(recovery: dict[str, Any], today: date) -> dict[str, Any]:
    output = {}
    for day, record in recovery.items():
        if not today - timedelta(days=REVIEW_DAYS - 1) <= date.fromisoformat(day) <= today:
            continue
        measurements = garmin_recovery({day: record}, today)
        output[day] = {
            "measurements": {
                key: {"value": value["value"], "measurement_day": value["day"]}
                if "value" in value else {"values": value["values"], "measurement_day": value["day"]}
                for key, value in measurements.items()
                if value.get("value") is not None or "values" in value
            },
            "missing": [key for key, value in measurements.items() if value.get("value") is None and "values" not in value],
            "unavailable": {
                key: value["unavailable"] for key, value in record.items()
                if isinstance(value, dict) and "unavailable" in value
            },
        }
    return output


def calculate_metrics(
    activities: dict[str, Any], recovery: dict[str, Any], config: dict[str, Any], today: date,
) -> dict[str, Any]:
    validate_metrics_config(config)
    start = today - timedelta(days=REVIEW_DAYS - 1)
    workouts = {}
    daily: dict[date, float] = {}
    missing: list[str] = []
    included_days = []
    # All cached history initializes the EWMA; only the last 60 days go to agents.
    for activity_id, activity in activities.items():
        day = date.fromisoformat(activity["summary"]["start_time"][:10])
        if day > today:
            continue
        included_days.append(day)
        load = workout_load(activity, config)
        if load["load"] is not None:
            daily[day] = daily.get(day, 0) + load["load"]
        else:
            missing.append(activity_id)
        if day >= start:
            workouts[activity_id] = {
                "day": day.isoformat(), "start_time": activity["summary"]["start_time"],
                "sport": activity["summary"].get("type"), **load,
            }
    fitness = fatigue = 0.0
    series = []
    first = min(included_days, default=today)
    prior_fitness = prior_fatigue = 0.0
    day = first
    while day <= today:
        prior_fitness, prior_fatigue = fitness, fatigue
        load = daily.get(day, 0)
        fitness += (1 - math.exp(-1 / 42)) * (load - fitness)
        fatigue += (1 - math.exp(-1 / 7)) * (load - fatigue)
        if day >= start:
            series.append({
                "day": day.isoformat(), "load": round(load, 2),
                "fitness_ctl": round(fitness, 2), "fatigue_atl": round(fatigue, 2),
                "form_tsb": round(prior_fitness - prior_fatigue, 2),
            })
        day += timedelta(days=1)
    recent_missing = [key for key, value in workouts.items() if value["load"] is None]
    model = config.get("metrics", {}).get("trimp_model", "hrr_minutes")
    return {
        "as_of": today.isoformat(), "review_days": REVIEW_DAYS,
        "model": model, "units": "TRIMP AU/day" if model in MODEL_COEFFICIENTS else "HR-reserve minutes/day",
        "fitness_ctl": round(fitness, 2) if daily else None,
        "fatigue_atl": round(fatigue, 2) if daily else None,
        "form_tsb": round(prior_fitness - prior_fatigue, 2) if daily else None,
        "time_constants_days": {"fitness": 42, "fatigue": 7},
        "parameters": {
            "max_hr_estimate_bpm": config["athlete"]["max_hr_estimate"],
            "resting_hr_reported_bpm": config["athlete"]["resting_hr_reported"],
            "trimp_coefficients": list(MODEL_COEFFICIENTS[model]) if model in MODEL_COEFFICIENTS else None,
        },
        "history_days": (today - first).days + 1 if included_days else 0,
        "warmup_incomplete": bool(included_days) and (today - first).days + 1 < 126,
        "coverage": {
            "recent_workouts": len(workouts),
            "recent_load_available": len(workouts) - len(recent_missing),
            "recent_missing_ids": recent_missing,
            "historical_missing_load_count": len(missing),
        },
        "workouts": workouts, "daily": series,
        "garmin_recovery": garmin_recovery(recovery, today),
        "race_prediction": race_predictions(config, today),
        "limitations": [
            "Fitness/fatigue/form are load-model scores, not VO2max, physiological fatigue, injury risk, or medical clearance.",
            "Not Runalyze-equivalent: lap/average HR estimates rather than a complete HR time series; no all-time-max percentage normalization.",
            "CTL/ATL use exact exponential 42/7-day time constants; form is prior-day CTL minus ATL (start-of-day balance).",
            "Missing HR loads are excluded, not known zero; scores are partial if any activity lacks load. Days with no cached activity are assumed rest only if Garmin sync is complete.",
            "All sports contribute to the HR load model. Device HR artifacts, estimated max/resting HR, and incomplete activity history affect scores.",
            "Garmin-reported training load/effect are separate proprietary estimates; never add them to TRIMP units.",
            "Zero initialization uses all cached history; fewer than 126 days leaves substantial CTL warm-up uncertainty.",
        ],
    }


def format_time(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def prediction_text(prediction: dict[str, Any]) -> str:
    if not prediction["available"]:
        return "Race estimate unavailable: " + prediction["reason"]
    baseline = prediction["baseline"]
    lines = [
        "**Race equivalence**",
        f"\nMeasured baseline: {baseline['distance_meters'] / MILE:.2f} mi in {format_time(round(baseline['seconds']))} on {baseline['day']}.\n",
    ]
    for name, value in prediction["predictions"].items():
        low, high = value["sensitivity_seconds"]
        lines.append(f"- **{name.replace('_', ' ').title()}:** {format_time(value['seconds'])} (exponent sensitivity {format_time(low)}-{format_time(high)})")
    lines += [
        f"\n**Evidence & limits**\n- Baseline age: {prediction['baseline_age_days']} days" + ("; STALE for current fitness." if prediction["stale"] else "."),
        "- Riegel 1.06; sensitivity 1.04-1.10, not a confidence interval.",
        "- Requires comparable maximal effort/conditions and distance preparation; not a goal-date forecast.",
    ]
    return "\n".join(lines)


def metrics_text(metrics: dict[str, Any]) -> str:
    coverage = metrics["coverage"]
    lines = [
        f"**Training metrics through {metrics['as_of']} | 60-day review**",
        f"\nModel: {metrics['model']} | {metrics['units']}\n",
        f"- Fitness CTL: {metrics['fitness_ctl']} (42-day smoothed load)",
        f"- Fatigue ATL: {metrics['fatigue_atl']} (7-day smoothed load)",
        f"- Form TSB: {metrics['form_tsb']} (prior-day CTL minus ATL)",
        f"\n**Coverage & interpretation**\n- HR-load coverage: {coverage['recent_load_available']}/{coverage['recent_workouts']} workouts; historical missing loads: {coverage['historical_missing_load_count']}.",
        "- Load-model scores, NOT measured fitness/fatigue or medical clearance. Missing load means partial estimates; no activity assumes complete sync.",
    ]
    if metrics["warmup_incomplete"]:
        lines.append("- CTL warm-up incomplete: fewer than 126 days of cached history.")
    lines.append("\n**Garmin recovery**")
    for key, value in metrics["garmin_recovery"].items():
        if "value" in value and value["value"] is not None:
            lines.append(f"- **{key.replace('_', ' ')}:** {value['value']:g} ({value['day']}, age {value['age_days']}d)\n  - Prior-28d mean: {value['prior_28_day_mean']}, n={value['prior_28_day_count']}.")
            if key == "vo2max_estimate_ml_kg_min":
                lines.append("  - " + value["date_basis"] + "; device estimate, not lab-measured VO2max.")
        elif "values" in value:
            lines.append(f"- **Training readiness:** {value['values']} ({value['day']}, age {value['age_days']}d).")
        else:
            lines.append(f"- {key.replace('_', ' ')}: unavailable in cached Garmin evidence.")
    if metrics["workouts"]:
        activity_id, workout = max(metrics["workouts"].items(), key=lambda item: (item[1]["start_time"], item[0]))
        lines.append(f"\n**Latest workout | activity {activity_id}**\n- HR load: {workout['load']} ({workout['method']})\n- Garmin load: {workout['garmin_training_load']} (separate device estimate)")
    return "\n".join(lines)
