from __future__ import annotations

import math
from typing import Any

from .training import MILE


DISPLAY_UNITS = {
    "temperature": "Fahrenheit (F), never Celsius in user-facing feedback",
    "wind_speed": "mph",
    "distance": "miles",
    "pace": "min/mi",
    "elevation": "feet",
    "note": "Unit conversions only; do not infer missing measurements or weather-adjusted performance.",
}
CONVERSIONS = {
    "temperature_celsius": ("temperature_fahrenheit", 1.8, 32),
    "apparent_temperature_celsius": ("apparent_temperature_fahrenheit", 1.8, 32),
    "dew_point_celsius": ("dew_point_fahrenheit", 1.8, 32),
    "wind_speed_mps": ("wind_speed_mph", 2.2369362921, 0),
    "distance_meters": ("distance_miles", 1 / MILE, 0),
    "elevation_gain_meters": ("elevation_gain_feet", 3.280839895, 0),
    "elevation_loss_meters": ("elevation_loss_feet", 3.280839895, 0),
    "goal_distance_km": ("goal_distance_miles", 1000 / MILE, 0),
}


def display_evidence(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in CONVERSIONS:
                target, multiplier, offset = CONVERSIONS[key]
                if item is not None and (
                    type(item) not in (int, float) or not math.isfinite(item)
                ):
                    raise ValueError(f"Invalid numeric evidence for unit conversion: {key}")
                if target in value:
                    raise ValueError(f"Ambiguous duplicate display units: {key} and {target}")
                result[target] = round(item * multiplier + offset, 6) if item is not None else None
            else:
                result[key] = display_evidence(item)
        return result
    if isinstance(value, list):
        return [display_evidence(item) for item in value]
    return value


def bullets(items: list[str]) -> str:
    output = []
    for item in items:
        lines = [line.strip() for line in item.strip().splitlines() if line.strip()]
        if not lines:
            continue
        first = lines[0]
        if first.startswith(("- ", "* ", "\u2022 ")):
            first = first[2:]
        output.append("- " + first + "".join("\n  " + line for line in lines[1:]))
    return "\n".join(output)


def format_analysis(report: dict[str, Any], title: str = "Workout analysis") -> str:
    parts = [f"**{title}**", report.get("summary", "No analysis available.").strip()]
    if report.get("observations"):
        parts += ["**What the data shows**\n" + bullets(report["observations"])]
    if report.get("limitations"):
        parts += ["**Limits & uncertainty**\n" + bullets(report["limitations"])]
    if report.get("caution"):
        parts += ["**Coach's guardrail**\n- Progression caution is active; this is not medical clearance."]
    return "\n\n".join(parts)


def format_coach(report: dict[str, Any], title: str = "Coaching feedback") -> str:
    parts = [f"**{title}**", report.get("summary", "No coach report available.").strip()]
    if report.get("rationale"):
        parts += ["**Why this decision**\n" + bullets(report["rationale"])]
    return "\n\n".join(parts)


def message_chunks(message: str, limit: int = 1900) -> list[str]:
    if limit < 1:
        raise ValueError("Message chunk limit must be positive")
    chunks = []
    start = 0
    while start < len(message):
        end = min(start + limit, len(message))
        if end < len(message):
            for delimiter in ("\n\n", "\n", " "):
                boundary = message.rfind(delimiter, start, end - len(delimiter) + 1)
                if boundary > start:
                    end = boundary + len(delimiter)
                    break
        chunks.append(message[start:end])
        start = end
    return chunks
