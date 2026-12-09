from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .integrations import IntegrationError
from .program import program_for
from .storage import Store
from .training import Workout, apply_changes, digest, validate_plan, validate_remaining_load

SNAPSHOT_FIELDS = (
    "uid", "external_id", "start_date_local", "category", "type", "name", "description",
    "distance", "moving_time", "workout_doc",
)


def snapshot(event: dict[str, Any]) -> dict[str, Any]:
    return {key: event.get(key) for key in SNAPSHOT_FIELDS}


def payload_matches(event: dict[str, Any], payload: dict[str, Any]) -> bool:
    for key, value in payload.items():
        actual = event.get(key)
        if key == "description" and isinstance(actual, str):
            if actual.replace("\r\n", "\n").strip() != value.replace("\r\n", "\n").strip():
                return False
        elif actual != value:
            return False
    return True


def sync_calendar(
    store: Store, client: Any, plan: list[Workout], config: dict[str, Any],
    now: datetime, write: bool,
) -> tuple[list[Workout], set[str], dict[str, str], bool]:
    if write:
        effective, _, manual_starts, safe = sync_calendar(store, client, plan, config, now, False)
        if not safe:
            raise IntegrationError("Unvalidated manual/unrelated workout dose; calendar writes paused")
        validate_plan(effective, config, manual_starts)
        validate_remaining_load(effective, store.get("activities", {}), config, now)
        plan = effective
    events = client.events()
    program = program_for(config)
    by_id = {str(event["id"]): event for event in events}
    mappings = store.get("calendar_mappings", {})
    own_ids = {str(mapping["remote_id"]) for mapping in mappings.values()}
    by_external_id: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        # Completed copies can inherit a future recipe's external ID.
        if (
            str(event["id"]) not in own_ids and event.get("start_date_local") and
            datetime.fromisoformat(event["start_date_local"]).replace(tzinfo=now.tzinfo) <= now and
            any(event.get(key) for key in ("paired_activity_id", "activity_id", "_activity_id"))
        ):
            continue
        by_external_id.setdefault(event.get("external_id", ""), []).append(event)
    effective = []
    protected: set[str] = set()
    starts = {}
    safe = True
    # Unrelated runs are never edited; unknown dose prevents automatic adaptation.
    for event in events:
        if (
            str(event["id"]) not in own_ids and event.get("type") == "Run" and
            event.get("category") in {"WORKOUT", "RACE_A", "RACE_B", "RACE_C"} and
            now.date().isoformat() <= event.get("start_date_local", "")[:10] <= program.end.isoformat() and
            not str(event.get("external_id", "")).startswith("endurance-agent-")
        ):
            safe = False
            store.enqueue(
                f"unrelated-{event['id']}",
                "Calendar contains an unrelated running workout. It is preserved; automatic "
                "adaptation is paused because its training dose is not validated.", now,
            )
    for workout in plan:
        mapping = mappings.get(workout.id)
        payload = workout.payload(config)
        matches = by_external_id.get(payload["external_id"], [])
        if len(matches) > 1:
            raise IntegrationError("Duplicate managed calendar external IDs; resolve manually before publishing")
        remote = None
        if mapping:
            remote = by_id.get(str(mapping["remote_id"]))
            if remote is None:
                remote = client.request("GET", f"/{mapping['remote_id']}")
            # Our own previously requested cancellation must not look like manual deletion.
            if remote is None and workout.template == "rest":
                mapping["cancelled"] = True
                effective.append(workout)
                continue
            if (
                (remote is None and not mapping.get("cancelled")) or
                (remote is not None and snapshot(remote) != mapping["snapshot"])
            ):
                mapping["protected"] = True
                store.enqueue(
                    f"manual-{workout.id}-{digest(snapshot(remote) if remote else None)}",
                    f"Preserving your calendar edit/deletion for {workout.id}. "
                    "The coach will not overwrite this workout.", now,
                )
        elif matches:
            remote = matches[0]
            mapping = {
                "remote_id": remote["id"], "snapshot": snapshot(remote),
                "protected": not payload_matches(remote, payload),
                "workout": asdict(workout),
            }
            mappings[workout.id] = mapping
        if remote and any(remote.get(key) for key in ("paired_activity_id", "activity_id", "_activity_id")):
            mapping["protected"] = True
        if mapping and mapping.get("protected"):
            protected.add(workout.id)
            if remote:
                starts[workout.id] = remote["start_date_local"]
                changed = replace(workout, day=remote["start_date_local"][:10])
                if remote["start_date_local"][:10] >= now.date().isoformat() and (
                    remote.get("description") != mapping["snapshot"].get("description") or
                    remote.get("type") != payload["type"] or
                    remote.get("category") != "WORKOUT" or
                    remote.get("workout_doc") != mapping["snapshot"].get("workout_doc")
                ):
                    safe = False
                effective.append(changed)
            else:
                effective.append(replace(workout, template="rest", miles=0, pace_offset_seconds=0))
            continue
        effective.append(workout)
        start = datetime.fromisoformat(payload["start_date_local"]).replace(
            tzinfo=ZoneInfo(config["timezone"])
        )
        if not write or start <= now:
            continue
        if mapping and mapping.get("workout") and Workout.parse(mapping["workout"], program) != workout:
            # Recheck the freeze when retrying a previously interrupted publication.
            apply_changes(
                [Workout.parse(mapping["workout"], program)], [asdict(workout)], config, now,
                set(), True,
            )
        if workout.template == "rest":
            if remote:
                client.delete(remote["id"])
                mapping["cancelled"] = True
                store.audit("calendar_delete", {"id": workout.id, "remote_id": remote["id"]})
            store.put("calendar_mappings", mappings)
            continue
        if remote is None:
            remote = client.create(payload)
        elif payload_matches(remote, payload):
            continue
        else:
            remote = client.update(remote["id"], payload)
        if not isinstance(remote, dict) or not remote.get("id") or not payload_matches(remote, payload):
            raise IntegrationError("Calendar write response did not confirm the requested workout")
        mappings[workout.id] = {
            "remote_id": remote["id"], "snapshot": snapshot(remote), "protected": False,
            "workout": asdict(workout),
        }
        store.put("calendar_mappings", mappings)
        store.audit("calendar_write", {"id": workout.id, "payload": payload})
    store.put("calendar_mappings", mappings)
    return effective, protected, starts, safe
