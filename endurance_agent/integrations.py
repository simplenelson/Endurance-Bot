from __future__ import annotations

import asyncio
import json
import math
import os
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import requests
from garminconnect import (
    Garmin, GarminConnectAuthenticationError, GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from garth.exc import GarthHTTPError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from .reactions import reaction_embed
from .presentation import DISPLAY_UNITS, display_evidence, message_chunks

SECRET_VARS = {
    "INTERVALS_API_KEY", "INTERVALS_ATHLETE_ID", "DISCORD_WEBHOOK_URL",
    "GARMIN_EMAIL", "GARMIN_PASSWORD", "GARMINTOKENS_BASE64",
    "DISCORD_BOT_TOKEN", "DISCORD_GUILD_ID", "DISCORD_CHANNEL_ID", "DISCORD_USER_ID",
}
AGENT_EVIDENCE_PROTOCOL = 3
READ_TOOLS = {
    "get_activities_by_date", "get_activity", "get_activity_splits",
    "get_activity_weather", "get_activity_hr_in_timezones",
}
PRIVATE_KEYS = re.compile(
    r"latitude|longitude|position|coordinate|location|route|polyline|gps|"
    r"email|password|token|secret|address|displayname|username|fullname|"
    r"owner|profile|^name$|^id$|^userid$|^userprofile|(?:lat|lon|lng)$",
    re.I,
)


class IntegrationError(RuntimeError):
    pass


def normalize_garmin_weather(weather: Any) -> dict[str, Any]:
    if not isinstance(weather, dict):
        raise IntegrationError("Garmin weather has an unexpected schema")
    if weather.get("unit_mapping_version") not in (None, 1):
        raise IntegrationError("Unknown Garmin weather unit mapping")
    result = dict(weather)
    # The pinned MCP copies raw Garmin F/mph values into C/mps-named fields.
    for mislabeled, correct in (
        ("temperature_celsius", "temperature_fahrenheit"),
        ("apparent_temperature_celsius", "apparent_temperature_fahrenheit"),
        ("wind_speed_mps", "wind_speed_mph"),
    ):
        if mislabeled in result:
            if correct in result or result.get("unit_mapping_version") == 1:
                raise IntegrationError("Conflicting Garmin weather unit labels")
            result[correct] = result.pop(mislabeled)
    for field, low, high in (
        ("temperature_fahrenheit", -130, 140),
        ("apparent_temperature_fahrenheit", -150, 180),
        ("wind_speed_mph", 0, 300),
    ):
        value = result.get(field)
        if value is not None and (
            type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high
        ):
            raise IntegrationError(f"Garmin weather has invalid/out-of-range {field}; no unit inference attempted")
    result["unit_mapping_version"] = 1
    result["unit_basis"] = "Pinned Garmin MCP raw weather is Fahrenheit and mph; mislabeled keys corrected"
    return result


def normalize_activity_weather(activities: dict[str, Any]) -> dict[str, Any]:
    return {
        key: {**activity, "weather": normalize_garmin_weather(activity["weather"])}
        if "weather" in activity else activity
        for key, activity in activities.items()
    }


def sanitize(value: Any, key: str = "") -> Any:
    """Keep numeric evidence and bounded categorical/time strings, not free text."""
    if isinstance(value, dict):
        return {
            k: sanitize(v, k) for k, v in value.items()
            if not PRIVATE_KEYS.search(k)
        }
    if isinstance(value, list):
        return [sanitize(v, key) for v in value[:500]]
    if isinstance(value, str):
        if re.fullmatch(r"[0-9T: .+Z/-]{4,40}", value):
            return value
        if re.search(r"type|status|unit|quality|level|description", key, re.I):
            # Descriptions are restricted to short categorical values, never prose.
            return value if re.fullmatch(r"[\w -]{1,60}", value) else None
        return None
    if value is None or isinstance(value, (int, float, bool)):
        return value
    raise ValueError("Unexpected value in Garmin response")


def recovery_summary(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: recovery_summary(v) for k, v in value.items()
            if not re.search(r"values|movement|timeline|chart|graph", k, re.I)
        }
    if isinstance(value, list):
        return [recovery_summary(v) for v in value[:5]]
    return value


def safe_environment() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in SECRET_VARS}


def parse_mcp_result(name: str, result: Any) -> Any:
    if result.isError:
        raise IntegrationError(f"Garmin MCP tool failed: {name}")
    text = "\n".join(
        block.text for block in result.content if getattr(block, "type", None) == "text"
    )
    if name == "get_activities_by_date" and text.startswith("No activities found between "):
        return {"activities": []}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        raise IntegrationError(f"Garmin MCP returned non-JSON data: {name}") from None
    if not isinstance(parsed, (dict, list)):
        raise IntegrationError(f"Garmin MCP returned invalid data: {name}")
    return parsed


def add_elevation(detail: dict[str, Any], splits: Any) -> None:
    laps = splits.get("laps", []) if isinstance(splits, dict) else []
    distance = detail.get("distance_meters")
    if not laps or type(distance) not in (int, float) or distance <= 0:
        detail["elevation_coverage"] = "Unavailable: no complete lap coverage"
        return
    covered = sum(lap.get("distance_meters", 0) for lap in laps)
    if abs(covered - distance) > max(50, .01 * distance):
        detail["elevation_coverage"] = "Partial laps only; no total elevation inferred"
        return
    for key in ("elevation_gain_meters", "elevation_loss_meters"):
        if all(type(lap.get(key)) in (int, float) and lap[key] >= 0 for lap in laps):
            detail[key] = sum(lap[key] for lap in laps)
    detail["elevation_coverage"] = (
        "Complete lap distance coverage; summed reported lap elevation"
        if "elevation_gain_meters" in detail else
        "Lap elevation unavailable; no total elevation inferred"
    )


async def _fetch_garmin(
    start: date, today: date, cached: dict[str, Any], config: dict[str, Any],
) -> dict[str, Any]:
    params = StdioServerParameters(
        command=str(Path(sys.executable).with_name("garmin-workouts-mcp.exe")),
        args=[], env=safe_environment(),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=90)) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            if not READ_TOOLS <= tools:
                raise IntegrationError("Garmin MCP is missing required read-only tools")

            async def call(name: str, args: dict[str, Any]) -> Any:
                if name not in READ_TOOLS:
                    raise IntegrationError("Garmin write tools are prohibited")
                return parse_mcp_result(name, await session.call_tool(name, args))

            listing = await call("get_activities_by_date", {
                "start_date": start.isoformat(), "end_date": today.isoformat(),
            })
            if not isinstance(listing, dict) or not isinstance(listing.get("activities"), list):
                raise IntegrationError("Garmin activity listing has an unexpected schema")
            listed_ids = {str(item.get("id")) for item in listing["activities"]}
            activities = normalize_activity_weather({
                key: value for key, value in cached.items()
                if key in listed_ids or not (
                    start.isoformat() <= value["summary"]["start_time"][:10] <= today.isoformat()
                )
            })
            for item in listing["activities"]:
                if not isinstance(item, dict) or item.get("id") is None or not item.get("start_time"):
                    raise IntegrationError("Garmin activity is missing its ID or date")
                activity_id = str(item["id"])
                summary = {
                    "activity_id": activity_id,
                    **{k: sanitize(v, k) for k, v in item.items() if k not in {"id", "name"}},
                }
                previous = activities.get(activity_id)
                activity_day = date.fromisoformat(item["start_time"][:10])
                recent = activity_day >= today - timedelta(days=config["detail_days"] - 1)
                refresh = (
                    not previous or not previous.get("detail") or previous["summary"] != summary or
                    activity_day >= today - timedelta(days=2)
                )
                if recent and refresh:
                    detail = await call("get_activity", {"activity_id": int(activity_id)})
                    if (
                        not isinstance(detail, dict) or "duration_seconds" not in detail or
                        "running" in (summary.get("type") or "") and "distance_meters" not in detail
                    ):
                        raise IntegrationError("Garmin activity detail schema changed")
                    extras = {}
                    for tool in ("get_activity_splits", "get_activity_weather", "get_activity_hr_in_timezones"):
                        try:
                            extras[tool.removeprefix("get_activity_")] = sanitize(
                                await call(tool, {"activity_id": int(activity_id)})
                            )
                            if tool == "get_activity_weather":
                                extras["weather"] = normalize_garmin_weather(extras["weather"])
                        except IntegrationError as exc:
                            extras[tool.removeprefix("get_activity_")] = {
                                "unavailable": str(exc),
                            }
                    safe_detail = sanitize(detail)
                    add_elevation(safe_detail, extras.get("splits"))
                    activities[activity_id] = {
                        "summary": summary, "detail": safe_detail, **extras,
                    }
                elif not previous:
                    activities[activity_id] = {"summary": summary, "detail": None}
                elif previous["summary"] != summary:
                    activities[activity_id] = {**previous, "summary": summary}
            return activities


async def fetch_garmin(
    start: date, today: date, cached: dict[str, Any], config: dict[str, Any],
) -> dict[str, Any]:
    try:
        return await _fetch_garmin(start, today, cached, config)
    except ExceptionGroup as exc:
        cause: BaseException = exc
        while isinstance(cause, BaseExceptionGroup) and len(cause.exceptions) == 1:
            cause = cause.exceptions[0]
        if isinstance(cause, IntegrationError):
            raise IntegrationError(str(cause)) from exc
        raise IntegrationError(
            "Garmin MCP process/connection failed; this does not establish an authentication "
            "failure. Check local diagnostics and run garmin-mcp-auth --verify locally "
            "before deciding whether reauthentication is needed."
        ) from exc


def fetch_recovery(
    today: date, cached: dict[str, Any], config: dict[str, Any],
) -> dict[str, Any]:
    client = Garmin()
    token_path = os.path.expanduser(os.environ.get("GARMINTOKENS", "~/.garminconnect"))
    if not Path(token_path).exists():
        raise IntegrationError("Garmin authentication is required: run garmin-mcp-auth locally")
    client.login(token_path)
    methods = {
        "stats": client.get_stats, "hrv": client.get_hrv_data,
        "sleep": client.get_sleep_data, "readiness": client.get_training_readiness,
        "training_status": client.get_training_status,
    }
    recovery = dict(cached)
    for offset in range(config["recovery_days"] - 1, -1, -1):
        day = (today - timedelta(days=offset)).isoformat()
        if day in recovery and offset > 2:
            continue
        record = {}
        for name, method in methods.items():
            try:
                value = method(day)
                record[name] = (
                    recovery_summary(sanitize(value)) if value else
                    {"unavailable": "No data returned"}
                )
            except (
                GarminConnectConnectionError, GarminConnectTooManyRequestsError,
                GarminConnectAuthenticationError, GarthHTTPError, requests.RequestException,
            ) as exc:
                record[name] = {"unavailable": type(exc).__name__}
        recovery[day] = record
    return recovery


class Intervals:
    def __init__(self, window: tuple[str, str] = ("2026-10-01", "2027-03-01")) -> None:
        athlete = os.environ.get("INTERVALS_ATHLETE_ID", "")
        key = os.environ.get("INTERVALS_API_KEY", "")
        if not re.fullmatch(r"i?\d+", athlete) or not key:
            raise IntegrationError("Configure local Intervals athlete ID and API key")
        self.window = window
        self.base = f"https://intervals.icu/api/v1/athlete/{athlete}/events"
        self.auth = ("API_KEY", key)

    def request(self, method: str, suffix: str = "", **kwargs: Any) -> Any:
        try:
            response = requests.request(
                method, self.base + suffix, auth=self.auth, timeout=(15, 60), **kwargs,
            )
        except requests.RequestException:
            raise IntegrationError(f"Intervals transport failed during {method}; retry next poll") from None
        if response.status_code == 404 and method == "GET" and suffix:
            return None
        if not response.ok:
            raise IntegrationError(f"Intervals HTTP {response.status_code} during {method}")
        if not response.content:
            return None
        try:
            return response.json()
        except requests.JSONDecodeError:
            raise IntegrationError("Intervals returned invalid JSON") from None

    def events(self) -> list[dict[str, Any]]:
        result = self.request("GET", params={"oldest": self.window[0], "newest": self.window[1]})
        if not isinstance(result, list):
            raise IntegrationError("Intervals calendar listing schema changed")
        return result

    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Intervals assigns uid itself; external_id is the writable idempotency key.
        result = self.request(
            "POST", "/bulk",
            params={"upsert": "true", "upsertOnUid": "false", "updatePlanApplied": "false"},
            json=[payload],
        )
        if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
            raise IntegrationError("Intervals bulk creation did not return one event")
        return result[0]

    def update(self, event_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("PUT", f"/{event_id}", json=payload)

    def delete(self, event_id: int) -> None:
        self.request("DELETE", f"/{event_id}", params={"others": "false"})


def send_discord(message: str, *, reaction: str | None = None) -> None:
    url = os.environ.get("DISCORD_WEBHOOK_URL", "")
    if not re.fullmatch(r"https://(?:discord\.com|discordapp\.com)/api/webhooks/\d+/[\w-]+", url):
        raise IntegrationError("Configure a valid local Discord incoming webhook URL")
    embed = reaction_embed(reaction) if reaction is not None else None
    # Disable mentions; split at Discord's 2000-character message limit.
    chunks = message_chunks(message)
    for index, chunk in enumerate(chunks):
        payload: dict[str, Any] = {
            "content": chunk, "allowed_mentions": {"parse": []},
        }
        if embed is not None and index == len(chunks) - 1:
            payload["embeds"] = [embed]
        try:
            response = requests.post(
                url, params={"wait": "true"}, timeout=(15, 30),
                json=payload,
            )
        except requests.RequestException:
            raise IntegrationError("Discord transport failed; message remains queued") from None
        if not response.ok:
            raise IntegrationError(f"Discord HTTP {response.status_code}; message remains queued")


def parse_agent_output(output: str, role: str) -> dict[str, Any]:
    try:
        events = [json.loads(line) for line in output.splitlines() if line.strip()]
    except json.JSONDecodeError:
        raise IntegrationError(f"{role} returned invalid CLI JSONL; no plan changes applied") from None
    if not events or not all(isinstance(event, dict) for event in events):
        raise IntegrationError(f"{role} returned invalid CLI events; no plan changes applied")
    if any(event.get("type") == "session.error" for event in events):
        raise IntegrationError(f"{role} reported a CLI session error; no plan changes applied")
    results = [event for event in events if event.get("type") == "result"]
    if len(results) != 1 or results[0].get("exitCode") != 0:
        raise IntegrationError(f"{role} CLI did not confirm successful completion")
    messages = [
        event["data"] for event in events
        if event.get("type") == "assistant.message" and
        isinstance(event.get("data"), dict) and
        event["data"].get("phase") == "final_answer"
    ]
    if len(messages) != 1 or not isinstance(messages[0].get("content"), str):
        raise IntegrationError(f"{role} CLI must return exactly one final assistant message")
    if messages[0].get("toolRequests"):
        raise IntegrationError(f"{role} requested prohibited tools; no plan changes applied")
    text = messages[0]["content"].strip()
    if text.startswith("```json\n") and text.endswith("\n```"):
        text = text[8:-4]
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        raise IntegrationError(f"{role} returned invalid JSON; no plan changes applied") from None
    if not isinstance(value, dict):
        raise IntegrationError(f"{role} must return one JSON object")
    return value


def run_agent(
    role: str, context: dict[str, Any], root: Path, config: dict[str, Any],
) -> dict[str, Any]:
    instructions = (root / ".github" / "agents" / f"{role}.agent.md").read_text(encoding="utf-8")
    prompt = instructions.split("---", 2)[2] + "\n\nSUPPLIED EVIDENCE JSON:\n" + json.dumps(
        {**display_evidence(context), "display_units": DISPLAY_UNITS},
        allow_nan=False, separators=(",", ":"),
    )
    command = [
        config["copilot_command"], "-s",
        "--agent", role, "--disable-builtin-mcps", "--disable-mcp-server", "*",
        "--available-tools=",
        "--log-level", "none", "--stream", "off", "--output-format", "json",
    ]
    if config["model"]:
        command += ["--model", config["model"]]
    env = safe_environment()
    # Do not let inherited permissive flags override the no-tools role.
    env.pop("COPILOT_ALLOW_ALL", None)
    try:
        result = subprocess.run(
            command, cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
            input=prompt,
            timeout=config["agent_timeout_seconds"], check=False,
        )
    except subprocess.TimeoutExpired:
        raise IntegrationError(f"{role} timed out; no plan changes applied") from None
    except OSError:
        raise IntegrationError("Copilot CLI could not start; check the configured command") from None
    if result.returncode:
        raise IntegrationError(f"{role} CLI failed (exit {result.returncode}); check local Copilot login")
    value = parse_agent_output(result.stdout, role)
    required = (
        {"summary", "observations", "limitations", "caution"} if role == "workout-analyst"
        else {"summary", "rationale", "changes"}
    )
    optional = {"pace_evidence"} if role == "adaptive-coach" else set()
    if not required <= set(value) or set(value) - required - optional or not isinstance(value.get("summary"), str) or not 1 <= len(value["summary"]) <= 1800:
        raise IntegrationError(f"{role} response does not match the output contract")
    text_lists = ("observations", "limitations") if role == "workout-analyst" else ("rationale",)
    for key in text_lists:
        if not isinstance(value[key], list) or not all(isinstance(s, str) for s in value[key]):
            raise IntegrationError(f"{role} returned invalid {key}")
    if role == "workout-analyst" and type(value["caution"]) is not bool:
        raise IntegrationError("Analyst caution must be boolean")
    if role == "adaptive-coach" and (
        not isinstance(value["changes"], list) or
        not all(isinstance(change, dict) for change in value["changes"])
    ):
        raise IntegrationError("Coach changes must be an array of workout objects")
    if "pace_evidence" in value and (
        not isinstance(value["pace_evidence"], dict) or
        any(
            family not in {"interval", "tempo"} or not isinstance(ids, list) or
            not 2 <= len(ids) <= 6 or not all(isinstance(activity_id, str) for activity_id in ids)
            for family, ids in value["pace_evidence"].items()
        )
    ):
        raise IntegrationError("Pace evidence must map interval/tempo to 2-6 activity ID strings")
    return value
