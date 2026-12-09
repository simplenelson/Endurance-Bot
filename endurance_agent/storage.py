from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .reactions import REACTION_KINDS, REACTION_RECENT_COUNT, choose_reaction


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                key TEXT PRIMARY KEY, message TEXT NOT NULL, urgent INTEGER NOT NULL,
                sent_at TEXT, created_at TEXT NOT NULL
            );
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(outbox)")}
        if "reaction" not in columns:
            self.db.execute("ALTER TABLE outbox ADD COLUMN reaction TEXT")
        if "reaction_choice" not in columns:
            self.db.execute("ALTER TABLE outbox ADD COLUMN reaction_choice TEXT")
        self.db.commit()

    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key: str, value: Any) -> None:
        self.put_many({key: value})

    def put_many(self, values: dict[str, Any]) -> None:
        self.db.executemany(
            "INSERT INTO kv VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [(key, json.dumps(value, allow_nan=False)) for key, value in values.items()],
        )
        self.db.commit()

    def audit(self, kind: str, data: Any) -> None:
        self.db.execute(
            "INSERT INTO audit (at, kind, data) VALUES (?, ?, ?)",
            (datetime.now().astimezone().isoformat(), kind, json.dumps(data, allow_nan=False)),
        )
        self.db.commit()

    def enqueue(
        self, key: str, message: str, now: datetime, urgent: bool = False,
        *, reaction: str | None = None,
    ) -> None:
        if reaction is not None and reaction not in REACTION_KINDS:
            raise ValueError("Unknown reaction category")
        self.db.execute(
            "INSERT OR IGNORE INTO outbox (key,message,urgent,created_at,reaction) VALUES (?,?,?,?,?)",
            (key, message, int(urgent), now.isoformat(), reaction),
        )
        self.db.commit()

    def next_reaction(self, kind: str) -> str:
        history = self.get("reaction_history", [])
        selected = choose_reaction(kind, history)
        self.put("reaction_history", (history + [selected])[-REACTION_RECENT_COUNT:])
        return selected

    def flush(self, now: datetime, config: dict[str, Any], sender: Any) -> int:
        start, end = config["quiet_start"], config["quiet_end"]
        quiet = (now.hour >= start or now.hour < end) if start > end else start <= now.hour < end
        count = 0
        for key, message, urgent, created, reaction, selected in self.db.execute(
            "SELECT key,message,urgent,created_at,reaction,reaction_choice FROM outbox WHERE sent_at IS NULL ORDER BY rowid"
        ).fetchall():
            if quiet and not urgent:
                continue
            text = f"[{created[:16]}]\n{message}"
            if reaction is None:
                sender(text)
            else:
                if selected is None:
                    selected = self.next_reaction(reaction)
                    self.db.execute("UPDATE outbox SET reaction_choice=? WHERE key=?", (selected, key))
                    self.db.commit()
                sender(text, reaction=selected)
            self.db.execute(
                "UPDATE outbox SET sent_at=? WHERE key=?", (now.isoformat(), key),
            )
            self.db.commit()
            count += 1
        return count

    def close(self) -> None:
        self.db.close()


@contextmanager
def process_lock(path: Path) -> Iterator[None]:
    import msvcrt

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError("Another workflow command is running; retry later") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
