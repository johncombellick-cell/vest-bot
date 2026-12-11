"""Append-only event log plus pair state, in SQLite. Survives restarts."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime

from .models import Kind, Pair


def _pair_to_json(p: Pair) -> str:
    d = asdict(p)
    d["kind"] = p.kind.value
    d["opened_at"] = p.opened_at.isoformat()
    d["closed_at"] = p.closed_at.isoformat() if p.closed_at else None
    return json.dumps(d)


def _pair_from_json(s: str) -> Pair:
    d = json.loads(s)
    d["kind"] = Kind(d["kind"])
    d["opened_at"] = datetime.fromisoformat(d["opened_at"])
    d["closed_at"] = datetime.fromisoformat(d["closed_at"]) if d["closed_at"] else None
    return Pair(**d)


class Ledger:
    def __init__(self, path: str = ":memory:"):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS pairs (id INTEGER PRIMARY KEY, open INTEGER, data TEXT);
        """)

    def log(self, ts: datetime, kind: str, **data) -> None:
        self.db.execute("INSERT INTO events (ts, kind, data) VALUES (?, ?, ?)",
                        (ts.isoformat(), kind, json.dumps(data, default=str)))
        self.db.commit()

    def events(self, kind: str | None = None) -> list[dict]:
        q = "SELECT ts, kind, data FROM events" + (" WHERE kind = ?" if kind else "") + " ORDER BY id"
        rows = self.db.execute(q, (kind,) if kind else ()).fetchall()
        return [{"ts": ts, "kind": k, **json.loads(d)} for ts, k, d in rows]

    def save_pair(self, p: Pair) -> None:
        self.db.execute("INSERT OR REPLACE INTO pairs (id, open, data) VALUES (?, ?, ?)",
                        (p.id, int(p.is_open), _pair_to_json(p)))
        self.db.commit()

    def open_pairs(self) -> list[Pair]:
        return [_pair_from_json(d) for (d,) in self.db.execute("SELECT data FROM pairs WHERE open = 1 ORDER BY id")]

    def max_pair_id(self) -> int:
        return self.db.execute("SELECT COALESCE(MAX(id), 0) FROM pairs").fetchone()[0]
