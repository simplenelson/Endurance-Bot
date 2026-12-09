from __future__ import annotations

from secrets import choice
from typing import Any


REACTIONS = {
    "support": {
        "id": "111ebonMs90YLu",
        "caption": "Recovery and restraint count as training decisions too.",
    },
    "steady": {
        "id": "l3q2K5jinAlChoCLS",
        "caption": "When the coach says: trust the process, not the urge to add miles.",
    },
    "logged": {
        "id": "g9582DNuQppxC",
        "caption": "Workout logged. Now let the evidence do the talking.",
    },
    "cat-notes": {
        "id": "13CoXDiaCcCoyk",
        "caption": "Taking notes. Recovery gets a row in the spreadsheet too.",
    },
    "cat-check": {
        "id": "JIX9t2j0ZTN9S",
        "caption": "Checking the evidence before touching the training plan.",
    },
    "cat-pause": {
        "id": "mlvseq9yvZhba",
        "caption": "Processing the data. A pause is a perfectly valid decision.",
    },
}
REACTION_RECENT_COUNT = 4
REACTION_KINDS = {"support", "steady", "logged"}


def choose_reaction(kind: str, recent: list[str]) -> str:
    if kind not in REACTION_KINDS:
        raise ValueError("Unknown reaction category")
    if not isinstance(recent, list) or any(item not in REACTIONS for item in recent):
        raise ValueError("Invalid reaction history")
    candidates = [
        key for key in REACTIONS
        if key not in recent[-REACTION_RECENT_COUNT:] and (kind != "support" or key != "logged")
    ]
    if not candidates:
        raise ValueError("Curated GIF pool cannot satisfy the no-repeat window")
    return choice(candidates)


def reaction_embed(kind: str) -> dict[str, Any]:
    if kind not in REACTIONS:
        raise ValueError("Unknown curated reaction GIF")
    reaction = REACTIONS[kind]
    return {
        "title": "Reaction break",
        "description": reaction["caption"],
        "url": f"https://giphy.com/gifs/{reaction['id']}",
        "image": {"url": f"https://media.giphy.com/media/{reaction['id']}/giphy.gif"},
        "footer": {"text": "Just for fun. Not training evidence or advice. GIF hosted by GIPHY."},
    }
