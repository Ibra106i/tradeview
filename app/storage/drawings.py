"""SQLite storage for per-profile chart drawings.

Drawings are stored as one JSON document per drawing, grouped by symbol and
adjustment mode. ``drawing_sets`` marks a series as initialized so the browser
can tell "never synced" apart from "the user deleted every drawing".
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.models import utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS drawing_sets (
    symbol     TEXT NOT NULL,
    adjust     TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, adjust)
);

CREATE TABLE IF NOT EXISTS drawings (
    symbol     TEXT NOT NULL,
    adjust     TEXT NOT NULL,
    id         TEXT NOT NULL,
    position   INTEGER NOT NULL DEFAULT 0,
    payload    TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, adjust, id)
);
"""


class DrawingStore:
    def __init__(self, path: Path | str, *, clock=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or utc_now
        self.init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode = WAL")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def init_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(SCHEMA)

    def get(self, symbol: str, adjust: str = "adj") -> dict[str, Any]:
        with self._connect() as connection:
            meta = connection.execute(
                "SELECT updated_at FROM drawing_sets WHERE symbol = ? AND adjust = ?",
                (symbol, adjust),
            ).fetchone()
            if meta is None:
                return {
                    "symbol": symbol,
                    "adjust": adjust,
                    "initialized": False,
                    "drawings": [],
                    "count": 0,
                    "updated_at": None,
                }
            rows = connection.execute(
                "SELECT payload FROM drawings WHERE symbol = ? AND adjust = ? "
                "ORDER BY position, id",
                (symbol, adjust),
            ).fetchall()
        drawings = [json.loads(row["payload"]) for row in rows]
        return {
            "symbol": symbol,
            "adjust": adjust,
            "initialized": True,
            "drawings": drawings,
            "count": len(drawings),
            "updated_at": meta["updated_at"],
        }

    def replace(
        self, symbol: str, adjust: str, drawings: list[dict[str, Any]]
    ) -> dict[str, Any]:
        now = self._clock().isoformat()
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM drawings WHERE symbol = ? AND adjust = ?",
                (symbol, adjust),
            )
            for position, drawing in enumerate(drawings):
                connection.execute(
                    "INSERT INTO drawings (symbol, adjust, id, position, payload, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        symbol,
                        adjust,
                        str(drawing["id"]),
                        position,
                        json.dumps(drawing, ensure_ascii=False),
                        now,
                    ),
                )
            connection.execute(
                "INSERT INTO drawing_sets (symbol, adjust, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(symbol, adjust) DO UPDATE SET updated_at = excluded.updated_at",
                (symbol, adjust, now),
            )
        return self.get(symbol, adjust)


__all__ = ["DrawingStore"]
