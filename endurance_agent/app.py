from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tomllib
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .calendar import sync_calendar
from .integrations import (
    AGENT_EVIDENCE_PROTOCOL, IntegrationError, Intervals, fetch_garmin, fetch_recovery,
    normalize_activity_weather, run_agent, send_discord,
)
from .storage import Store, process_lock
from .metrics import (
    REVIEW_DAYS, calculate_metrics, metrics_text, prediction_text, recovery_context,
    validate_metrics_config,
)
from .presentation import format_analysis, format_coach
from .planner import plan_for
from .program import program_for
from .training import (
    HM_LONG_RECIPES, MILE, PACE_FAMILIES, PACE_REVIEW_DAYS, PACE_STEP_SECONDS, QUALITY,
    TEMPLATES, Workout, apply_changes, digest, initial_plan, pace_label, render,
    validate_pace_adaptation, validate_plan, validate_remaining_load,
)

ROOT = Path(__file__).resolve().parent.parent
SOURCES = {
    "SEILER_2010": {
        "doi": "10.1123/ijspp.5.3.276",
        "principle": "Most endurance training is low intensity; descriptive elite evidence is not an exact recreational ratio.",
    },
    "BOSQUET_2007": {
        "doi": "10.1249/mss.0b013e31806010e0",
        "principle": "Tapering can improve performance; pooled endurance results do not dictate a unique half-marathon taper.",
    },
    "BELLENGER_2016": {
        "doi": "10.1007/s40279-016-0484-2",
        "principle": "Autonomic HR trends need individual baselines and context; not injury diagnosis or medical clearance.",
    },
    "BUIST_2008": {
        "doi": "10.1177/0363546507307505",
        "principle": "A graded novice program did not reduce injuries; a universal 10 percent safety guarantee is unjustified.",
    },
}


def load_config(root: Path) -> dict[str, Any]:
    path = root / "config.toml"
    config = tomllib.loads(path.read_text(encoding="utf-8"))
    local = root / "config.local.toml"
    if local.exists():
        overrides = tomllib.loads(local.read_text(encoding="utf-8"))
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key].update(value)
            else:
                config[key] = value
    check_config(config)
    return config


def check_config(config: dict[str, Any]) -> None:
    ZoneInfo(config["timezone"])
    datetime.fromisoformat(f"2026-01-01T{config['start_time']}")
    if not 100 <= config["athlete"]["lthr_bpm"] <= 220:
        raise ValueError("Invalid LTHR configuration")
    for key in ("summary_hour", "quiet_start", "quiet_end"):
        if type(config[key]) is not int or not 0 <= config[key] <= 23:
            raise ValueError(f"{key} must be an hour from 0 to 23")
    for key in ("history_days", "detail_days", "recovery_days", "agent_timeout_seconds"):
        if type(config[key]) is not int or config[key] <= 0:
            raise ValueError(f"{key} must be a positive integer")
    validate_metrics_config(config)
    program_for(config)


def read_plan(root: Path, config: dict[str, Any]) -> tuple[dict[str, Any], list[Workout]]:
    raw = json.loads((root / config["plan_file"]).read_text(encoding="utf-8"))
    if raw.get("schema_version") != 1:
        raise ValueError("Unsupported training plan version")
    plan = [Workout.parse(w, program_for(config)) for w in raw["workouts"]]
    validate_plan(plan, config)
    return raw, plan


def approval_hash(raw: dict[str, Any], config: dict[str, Any]) -> str:
    program = program_for(config)
    return digest({
        "plan": raw, "configuration": config,
        "prescriptions": [Workout.parse(w, program).payload(config) for w in raw["workouts"]],
    })


def require_approval(store: Store, raw: dict[str, Any], config: dict[str, Any]) -> None:
    if store.get("approved_hash") != approval_hash(raw, config):
        raise ValueError("Plan/configuration is not approved. Review plan, then explicitly approve its current hash.")


def current_plan(store: Store, draft: list[Workout], config: dict[str, Any] | None = None) -> list[Workout]:
    program = program_for(config)
    return [Workout.parse(w, program) for w in store.get("current_plan", [asdict(w) for w in draft])]


def summarize_training(activities: dict[str, Any], today: date) -> dict[str, Any]:
    weekly: dict[str, dict[str, float]] = {}
    recent = []
    for activity in activities.values():
        summary = activity["summary"]
        day = date.fromisoformat(summary["start_time"][:10])
        if day > today:
            continue
        week = (day - timedelta(days=day.weekday())).isoformat()
        totals = weekly.setdefault(week, {"running_miles": 0, "running_minutes": 0, "other_minutes": 0})
        distance = summary.get("distance_meters") or 0
        seconds = summary.get("duration_seconds") or 0
        if "running" in (summary.get("type") or ""):
            totals["running_miles"] += distance / MILE
            totals["running_minutes"] += seconds / 60
        else:
            totals["other_minutes"] += seconds / 60
        if today - timedelta(days=REVIEW_DAYS - 1) <= day <= today:
            detail = activity.get("detail") or {}
            recent.append({
                **summary, **{
                    key: detail[key] for key in (
                        "elevation_gain_meters", "elevation_loss_meters",
                        "elapsed_duration_seconds", "moving_duration_seconds",
                        "training_effect", "anaerobic_training_effect", "training_load",
                    ) if key in detail
                },
            })
    return {"weekly_history": weekly, "recent_activity_summaries": recent}


def has_numeric_measurement(value: Any, keys: set[str]) -> bool:
    if isinstance(value, dict):
        return any(
            (key.lower() in keys and type(item) in (int, float) and item > 0) or
            has_numeric_measurement(item, keys)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(has_numeric_measurement(item, keys) for item in value)
    return False


def recovery_coverage(recovery: dict[str, Any], today: date) -> dict[str, Any]:
    covered = []
    for day, record in recovery.items():
        if not today - timedelta(days=27) <= date.fromisoformat(day) <= today:
            continue
        if (
            has_numeric_measurement(record.get("hrv"), {"lastnightavg", "weeklyavg"}) and
            has_numeric_measurement(record.get("sleep"), {"sleeptimeseconds"})
        ):
            covered.append(day)
    sufficient = len(covered) >= 14 and max(covered, default="") >= (today - timedelta(days=2)).isoformat()
    return {"days_with_hrv_and_sleep_last_28": len(covered), "sufficient_for_progression_review": sufficient}


def build_context(
    activities: dict[str, Any], recovery: dict[str, Any], plan: list[Workout],
    config: dict[str, Any], now: datetime,
    *, baseline_plan: list[Workout] | None = None,
) -> dict[str, Any]:
    activities = normalize_activity_weather(activities)
    recent_details = sorted(
        (
            a for a in activities.values() if a.get("detail") and
            (now.date() - timedelta(days=REVIEW_DAYS - 1)).isoformat() <= a["summary"]["start_time"][:10] <= now.date().isoformat()
        ),
        key=lambda a: a["summary"]["start_time"], reverse=True,
    )
    program = program_for(config)
    examples: dict[str, Workout] = {}
    for source in (plan_for(config), initial_plan()):
        for w in source:
            examples.setdefault(w.template, w)
    return {
        "as_of": now.isoformat(),
        "program": dict(program.context),
        "athlete": config["athlete"], "limits": config["limits"],
        "subjective_checkins": "Unavailable: no inference of pain, illness, or clearance is possible.",
        "training": summarize_training(activities, now.date()),
        "review_days": REVIEW_DAYS,
        "calculated_metrics": calculate_metrics(activities, recovery, config, now.date()),
        "recent_details": recent_details,
        "recovery": recovery_context(recovery, now.date()),
        "recovery_coverage": recovery_coverage(recovery, now.date()),
        "plan": [asdict(w) for w in plan if w.day >= now.date().isoformat()],
        "baseline_plan": [
            asdict(w) for w in (baseline_plan if baseline_plan is not None else plan_for(config))
        ],
        "volume_policy": {
            "default": "Hold existing easy mileage. Missing evidence blocks increases/intensity, not automatic volume cuts.",
            "reductions": (
                "Reduce mileage for specific adverse recovery/tolerance evidence or a validated "
                "load/calendar conflict, not merely caution=true, absent check-ins, low mileage, "
                "or a prior reduction. Explain the evidence and affected sessions. If only quality "
                "is unsupported, retain the session's miles as easy running when otherwise appropriate."
            ),
            "restoration": (
                "Compare the current plan with baseline_plan and recent decisions; prior reductions "
                "are not permanent new baselines. With progression_allowed=true and repeated "
                "supporting recovery/running evidence, consider gradual restoration of easy miles "
                "within all limits, never automatic return to baseline."
            ),
            "missed_miles": (
                "Missed easy miles may be redistributed among existing future sessions only when "
                "progression_allowed=true and recovery/running evidence supports it. No mileage "
                "debt, mandatory catch-up, missed intensity, compressed quality, or carrying a "
                "shortfall into later weeks. Count actual completed running plus remaining planned "
                "running; preserve protected events, rest/spacing, the 24-hour freeze, per-workout "
                "increase ceiling, weekly caps, recovery, deload, and taper."
            ),
        },
        "templates": {
            template: {
                "example_total_miles": example.miles,
                "example_prescription": render(example, config),
                "note": "All step distances count toward the total. If reducing quality, choose easy/rest or retain enough distance for this recipe.",
            }
            for template in sorted(TEMPLATES)
            if template in examples and (template not in HM_LONG_RECIPES or template in program.hm_long)
            for example in [examples[template]]
        },
        "pace_adaptation": {
            "offset_units": "Integer seconds per mile relative to each recipe's approved baseline; negative is faster, positive slower, zero baseline.",
            "max_faster_step_seconds": PACE_STEP_SECONDS,
            "days_between_faster_family_revisions": PACE_REVIEW_DAYS,
            "families": PACE_FAMILIES,
            "current_targets": {w.id: pace_label(w, program) for w in plan if w.template in PACE_FAMILIES and w.day >= now.date().isoformat()},
            "evidence": "For faster paces cite at least two comparable detailed running activity IDs on different days in the last 28 days; later revisions need a new effort after the previous revision.",
            "scope": (
                "Paced quality work steps only. Ordinary easy/recovery/long runs and warm-up/cool-down remain HR-based. Conditional HM long-run blocks are effort-based, accept no pace offsets, and default to easy without a supporting near-date review; time trial remains self-paced. Never change LTHR."
                if program.hm_long else
                "Paced quality work steps only. Ordinary easy/recovery/long runs and warm-up/cool-down remain HR-based. The goal race or time trial remains self-paced. Never change LTHR."
            ),
            "policy": "No faster paces during recovery/deload/taper, within the next 24 hours, with caution/insufficient recovery, or combined with a mileage increase in that workout. Batch eligible workouts of a family in one revision; holding/slowing does not require the faster-pace cooldown.",
        },
        "sources": SOURCES,
    }


def add_user_context(store: Store, context: dict[str, Any], now: datetime) -> None:
    feedback = [
        item for item in store.get("athlete_feedback", [])
        if datetime.fromisoformat(item["expires_at"]) > now
    ][-30:]
    context["athlete_feedback"] = feedback
    context["reported_caution"] = any(
        item["category"] in {"fatigue", "soreness", "illness"} for item in feedback
    )
    context["subjective_checkins"] = (
        "Optional user-reported feedback is supplied, not medical clearance. "
        "Expired/removed reports do not prove recovery."
        if feedback else
        "No active subjective feedback. Do not infer pain-free, illness-free, or recovered."
    )
    context["evidence_last_refreshed"] = store.get("last_success")
    context["agent_reports_current"] = store.get("agent_evidence_protocol") == AGENT_EVIDENCE_PROTOCOL
    context["pace_history"] = store.get("pace_history", {})
    context["metrics_evidence_last_refreshed"] = store.get("last_metrics_refresh")


def notify_applied_revision(store: Store, now: datetime, config: dict[str, Any] | None = None) -> None:
    pending = store.get("pending_revision")
    if pending:
        program = program_for(config)
        store.enqueue(
            f"applied-{digest(pending)}",
            format_coach(pending, "Applied plan changes") + "\n\n**Updated sessions**\n" +
            "\n".join(
                f"- **{w['day']} | {w['template'].replace('_', ' ').title()}:** {w['miles']} mi | "
                + (
                    pending["previous_paces"][w["id"]] + " -> "
                    if w["id"] in pending.get("previous_paces", {}) else ""
                ) + pace_label(Workout.parse(w, program), program) + f" (`{w['id']}`)"
                for w in pending["changes"]
            ), now, urgent=any(w["template"] == "rest" for w in pending["changes"]),
            reaction=pending.get("reaction", "support"),
        )
        store.put("pending_revision", None)


def migrate_agent_evidence(store: Store) -> None:
    if store.get("agent_evidence_protocol") != AGENT_EVIDENCE_PROTOCOL:
        requests = store.get("discord_requests", {})
        for request in requests.values():
            if request["action"] in {"ask", "review"} and request.get("reply"):
                request["evidence_superseded"] = True
        queued = store.db.execute(
            "SELECT key,message FROM outbox WHERE sent_at IS NULL AND "
            "(key LIKE 'activity-%' OR key LIKE 'daily-%' OR key LIKE 'draft-coach-%')"
        ).fetchall()
        for key, message in queued:
            store.audit("queued_report_weather_superseded", {"key": key, "original_message": message})
            store.db.execute(
                "UPDATE outbox SET message=?,reaction=NULL,reaction_choice=NULL WHERE key=?",
                ("A queued AI report was superseded after correcting Garmin weather units. "
                 "Use a new /ask for current evidence; the next scheduled review will regenerate eligible reports. "
                 "This correction did not change your workouts.", key),
            )
        store.audit("agent_evidence_transport_migration", {
            "from": store.get("agent_evidence_protocol"), "to": AGENT_EVIDENCE_PROTOCOL,
            "reason": "Correct pinned Garmin weather F/mph keys; invalidate reports and conversations based on mislabeled units.",
        })
        store.put_many({
            "activities": normalize_activity_weather(store.get("activities", {})),
            "agent_evidence_protocol": AGENT_EVIDENCE_PROTOCOL, "analyzed": {}, "analyses": {},
            "last_coach": None, "last_coach_day": None, "coach_due": True,
            "last_rejected_coach": None, "discord_conversation": [], "discord_requests": requests,
        })


def poll(
    store: Store, root: Path, config: dict[str, Any], now: datetime,
    *, force_review: bool = False,
) -> None:
    migrate_agent_evidence(store)
    raw, draft = read_plan(root, config)
    approved = store.get("approved_hash") == approval_hash(raw, config)
    published = bool(store.get("published")) and approved
    first = store.get("first_poll")
    if not first:
        first = now.isoformat()
    cached = store.get("activities", {})
    start = now.date() - timedelta(days=REVIEW_DAYS - 1 if cached else config["history_days"] - 1)
    activities = asyncio.run(fetch_garmin(start, now.date(), cached, config))
    recovery = fetch_recovery(now.date(), store.get("recovery", {}), config)
    recovery = {
        day: value for day, value in recovery.items()
        if day >= (now.date() - timedelta(days=config["recovery_days"] - 1)).isoformat()
    }
    store.put("activities", activities)
    store.put("recovery", recovery)
    unavailable = {
        day: [key for key, value in record.items() if isinstance(value, dict) and "unavailable" in value]
        for day, record in recovery.items()
    }
    if any(unavailable.values()):
        store.enqueue(
            f"recovery-gaps-{now.date()}",
            "Some Garmin recovery metrics are unavailable. Analysis will show gaps; "
            "missing data is not a sign of good recovery.", now,
        )
    program = program_for(config)
    plan = current_plan(store, draft, config)
    client = Intervals(program.calendar_window)
    # Only replay pending writes; ordinary manual moves must reach the coach first.
    pending = store.get("pending_revision")
    plan, protected, manual_starts, calendar_safe = sync_calendar(
        store, client, plan, config, now, published and bool(pending),
    )
    if published and pending:
        notify_applied_revision(store, now, config)
    store.put("current_plan", [asdict(w) for w in plan])
    for w in plan:
        if any(
            a["summary"]["start_time"][:10] == w.day and
            (
                (w.running and "running" in (a["summary"].get("type") or "")) or
                (w.template == "bike" and "cycling" in (a["summary"].get("type") or ""))
            )
            for a in activities.values()
        ):
            protected.add(w.id)
    context = build_context(activities, recovery, plan, config, now, baseline_plan=draft)
    store.put_many({
        "calculated_metrics": context["calculated_metrics"],
        "last_metrics_refresh": now.isoformat(),
    })
    add_user_context(store, context, now)
    context["protected_ids"] = sorted(protected)
    context["manual_start_times"] = manual_starts
    context["previous_rejected_proposal"] = store.get("last_rejected_coach")
    try:
        validate_plan(plan, config, manual_starts)
        validate_remaining_load(plan, activities, config, now)
    except ValueError as exc:
        context["existing_plan_constraint_conflict"] = str(exc)
        store.enqueue(
            f"calendar-conflict-{now.date()}-{digest(str(exc))}",
            f"Your calendar edits create a training-limit conflict: {exc}. "
            "The coach may reduce other sessions but will preserve your edits.", now,
        )
    analyzed = store.get("analyzed", {})
    analyses = store.get("analyses", {})
    new_analyses = []
    cutoff = max(
        datetime.fromisoformat(first) - timedelta(hours=36), now - timedelta(days=7),
    )
    for activity_id, activity in activities.items():
        started = datetime.fromisoformat(activity["summary"]["start_time"]).replace(tzinfo=now.tzinfo)
        if started < cutoff or started > now or activity_id in analyzed:
            continue
        analyst_context = {**context, "activity_to_analyze": activity}
        analysis = run_agent("workout-analyst", analyst_context, root, config)
        analyses[activity_id] = {"at": now.isoformat(), **analysis}
        analyzed[activity_id] = digest(activity)
        store.put("analyses", analyses)
        store.put("analyzed", analyzed)
        store.put("coach_due", True)
        store.audit("workout_analysis", {"activity_id": activity_id, **analysis})
        store.enqueue(
            f"activity-{activity_id}-{digest(activity)}",
            format_analysis(analysis, f"Workout analysis | activity {activity_id}"), now,
            reaction="support" if analysis["caution"] else "logged",
        )
        new_analyses.append(analysis)
    daily_review = store.get("last_coach_day") != now.date().isoformat() and now.hour >= 7
    if force_review or store.get("coach_due") or daily_review:
        latest = sorted(
            (analysis for analysis in analyses.values() if analysis["at"][:10] >= (now.date() - timedelta(days=REVIEW_DAYS - 1)).isoformat()),
            key=lambda a: a["at"], reverse=True,
        )
        context["analyst_reports"] = latest
        context["last_coach_report"] = store.get("last_coach")
        context["calendar_dose_validated"] = calendar_safe
        context["publication_enabled"] = published
        recent_run_count = sum(
            "running" in (a["summary"].get("type") or "") and
            (now.date() - timedelta(days=14)).isoformat() <= a["summary"]["start_time"][:10] <= now.date().isoformat()
            for a in activities.values()
        )
        progression = (
            context["recovery_coverage"]["sufficient_for_progression_review"] and
            recent_run_count >= 3 and bool(latest) and not any(a["caution"] for a in latest[:3])
            and "existing_plan_constraint_conflict" not in context
            and not context["reported_caution"]
        )
        context["progression_allowed"] = progression
        coach = run_agent("adaptive-coach", context, root, config)
        store.audit("coach_decision", coach)
        if coach["changes"]:
            try:
                candidate = apply_changes(
                    plan, coach["changes"], config, now, protected, progression, manual_starts,
                )
                pace_history = validate_pace_adaptation(
                    plan, candidate, activities, coach.get("pace_evidence", {}),
                    store.get("pace_history", {}), now, program,
                )
                validate_remaining_load(candidate, activities, config, now)
            except ValueError as exc:
                store.put("last_rejected_coach", {"proposal": coach, "reason": str(exc)})
                raise
            if published and calendar_safe:
                # Persist intent before network writes so retries cannot invent a new revision.
                store.put_many({
                    "current_plan": [asdict(w) for w in candidate],
                    "pace_history": pace_history,
                    "pending_revision": {
                        **coach,
                        "reaction": "support" if (
                            context["reported_caution"] or any(a["caution"] for a in latest[:3]) or
                            any(
                                w.miles < old.miles or w.pace_offset_seconds > old.pace_offset_seconds
                                or old.quality and not w.quality
                                for w, old in zip(candidate, plan)
                            )
                        ) else "steady",
                        "changes": [asdict(w) for w in candidate if w.id in {change["id"] for change in coach["changes"]}],
                        "previous_paces": {w.id: pace_label(w, program) for w in plan if w.id in {change["id"] for change in coach["changes"]}},
                    },
                })
                sync_calendar(store, client, candidate, config, now, True)
                notify_applied_revision(store, now, config)
                plan = candidate
            else:
                store.enqueue(
                    f"draft-coach-{digest(coach)}-{now.date()}",
                    format_coach(coach, "Draft recommendation only; NOT applied"), now,
                    reaction="support",
                )
        store.put("last_coach", {"at": now.isoformat(), **coach})
        store.put("last_coach_day", now.date().isoformat())
        store.put("coach_due", False)
        store.put("last_rejected_coach", None)
    if not force_review and now.hour >= config["summary_hour"]:
        latest_coach = store.get("last_coach", {})
        latest_analysis = sorted(analyses.values(), key=lambda a: a["at"], reverse=True)[:1]
        tomorrow = (now.date() + timedelta(days=1)).isoformat()
        upcoming = [w for w in plan if w.day == tomorrow and w.template != "rest"]
        store.enqueue(
            f"daily-{now.date()}",
            f"**Daily summary {now.date()}**\n\n"
            f"**Calendar status**\n- Publishing: {'enabled' if published and calendar_safe else 'paused for calendar review' if published else 'disabled / awaiting approved initial upload'}\n\n"
            + format_coach(latest_coach, "Coach's take")
            + "\n\n" + format_analysis(latest_analysis[0] if latest_analysis else {}, "Latest workout")
            + "\n\n**Tomorrow**\n" + (
                "\n".join(
                    f"- **{w.template.replace('_', ' ').title()}:** {w.miles:g} mi" + (f" | {pace_label(w, program)}" if w.template in PACE_FAMILIES else "")
                    if w.running else "- Optional easy cycling" for w in upcoming
                )
                or "- Rest"
            ) + "\n\n" + metrics_text(context["calculated_metrics"])
            + "\n\n" + prediction_text(context["calculated_metrics"]["race_prediction"]), now,
            reaction="support" if context["reported_caution"] or any(
                analysis.get("caution", True) for analysis in latest_analysis
            ) else "steady",
        )
    delivered = store.flush(now, config, send_discord)
    store.put("last_success", now.isoformat())
    store.put("first_poll", first)
    store.put("last_error", None)
    write_status = "enabled" if published and calendar_safe else "paused" if published else "disabled"
    print(f"Poll complete: {len(new_analyses)} analyses, {delivered} notifications; writes {write_status}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Guarded local endurance coaching")
    parser.add_argument("--root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("build-plan", "plan", "doctor", "poll", "publish", "test-notification", "status"):
        commands.add_parser(name)
    init = commands.add_parser("init", help="Guided setup: write config.toml for your own goal and plan")
    init.add_argument("--answers", type=Path, help="JSON file of answers for non-interactive setup")
    approve = commands.add_parser("approve-plan")
    approve.add_argument("--sha256", required=True)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    store = None
    config = None
    now = None
    try:
        if args.command == "init":
            from .onboarding import run_init
            return run_init(root, answers_file=args.answers)
        config = load_config(root)
        now = datetime.now(ZoneInfo(config["timezone"]))
        state = root / config["state_directory"]
        program = program_for(config)
        if args.command == "doctor":
            print(f"Python: {sys.version.split()[0]}; Copilot command available: {bool(shutil.which(config['copilot_command']))}")
            print("Garmin tokens present:", Path(os.path.expanduser(os.environ.get("GARMINTOKENS", "~/.garminconnect"))).exists())
            for key in ("INTERVALS_ATHLETE_ID", "INTERVALS_API_KEY", "DISCORD_WEBHOOK_URL"):
                print(f"{key} configured: {bool(os.environ.get(key))}")
            print(
                f"Program: {program.goal_label}, {program.start} to {program.end}"
                + (" (built-in author program; run init for your own)" if program.legacy else " (from [program])")
            )
            print("This is an offline check, not proof of authentication or successful syncing.")
            return 0
        with process_lock(state / "runner.lock"):
            store = Store(state / "workflow.sqlite")
            if args.command == "build-plan":
                path = root / config["plan_file"]
                if path.exists():
                    raise ValueError("Draft already exists; refusing to overwrite it")
                if program.legacy:
                    print(
                        "NOTE: no [program] in config.toml, so this is the built-in author-specific plan. "
                        "Run `init` first to build one for your own goal.", file=sys.stderr,
                    )
                plan = plan_for(config)
                validate_plan(plan, config)
                raw = {
                    "schema_version": 1, "status": "DRAFT_NOT_APPROVED",
                    "start": program.start.isoformat(), "end": program.end.isoformat(),
                    "sources": SOURCES, "workouts": [asdict(w) for w in plan],
                }
                path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
                print(f"Created unpublished draft: {path.name}")
                print("Approval SHA256:", approval_hash(raw, config))
                return 0
            if args.command == "test-notification":
                send_discord("EnduranceAgent notification test. No workouts were uploaded.")
                print("Discord accepted the test message; confirm push delivery on your iPhone.")
                return 0
            if args.command == "status":
                print(json.dumps({
                    key: store.get(key) for key in (
                        "approved_hash", "published", "last_success", "last_error", "last_coach_day",
                    )
                }, indent=2))
                pending = store.db.execute("SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0]
                print("Pending notifications:", pending)
                return 0
            if args.command == "poll":
                poll(store, root, config, now)
                return 0
            raw, plan = read_plan(root, config)
            sha = approval_hash(raw, config)
            if args.command == "plan":
                for week in range(program.weeks):
                    begin = program.start + timedelta(days=7 * week)
                    end = begin + timedelta(days=6)
                    runs = [w for w in plan if w.running and begin.isoformat() <= w.day <= end.isoformat()]
                    print(f"{begin} - {end}: {sum(w.miles for w in runs):g} mi, "
                          f"{len(runs)} runs, {sum(w.quality for w in runs)} quality")
                print("Approval SHA256:", sha)
                return 0
            if args.command == "approve-plan":
                if args.sha256 != sha:
                    raise ValueError("Hash does not match the reviewed plan and configuration")
                store.put("approved_hash", sha)
                store.audit("human_approval", {"sha256": sha})
                print("Approval recorded. No workouts uploaded. Run publish when ready.")
                return 0
            if args.command == "publish":
                require_approval(store, raw, config)
                desired = current_plan(store, plan, config) if store.get("published") else plan
                store.put("current_plan", [asdict(w) for w in desired])
                sync_calendar(store, Intervals(program.calendar_window), desired, config, now, True)
                store.put("published", True)
                store.enqueue(
                    f"initial-published-{sha}",
                    "Approved training plan published to Intervals.icu. Automatic guarded adaptation is enabled.",
                    now,
                )
                store.flush(now, config, send_discord)
                print("Approved plan synchronized; unrelated events preserved.")
                return 0
    except Exception as exc:
        # Boundary handler: report failure, persist it, and notify without leaking API URLs/tokens.
        detail = str(exc) if isinstance(exc, (ValueError, IntegrationError)) else type(exc).__name__
        print(f"ERROR: {detail}", file=sys.stderr)
        if store and now:
            store.put("last_error", {"at": now.isoformat(), "type": type(exc).__name__, "detail": detail})
            store.audit("failure", {"type": type(exc).__name__, "detail": detail})
            if args.command in {"poll", "publish"}:
                store.enqueue(f"error-{now.date()}-{digest(detail)}", f"Workflow failure: {detail}", now, urgent=True)
                if config:
                    try:
                        store.flush(now, config, send_discord)
                    except IntegrationError as notification_error:
                        print(f"ERROR: {notification_error}; alert retained locally.", file=sys.stderr)
        return 1
    finally:
        if store:
            store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
