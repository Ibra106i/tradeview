"""SQLite state: watchlists and persisted provider health.

Uses the stdlib ``sqlite3`` only. Every call opens its own short-lived
connection, so the app is safe to use from FastAPI's threadpool and from CLI
scripts without sharing a connection object.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.models import utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlists (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS watchlist_items (
    watchlist_id INTEGER NOT NULL REFERENCES watchlists(id) ON DELETE CASCADE,
    symbol       TEXT NOT NULL,
    PRIMARY KEY (watchlist_id, symbol)
);

CREATE TABLE IF NOT EXISTS provider_health (
    provider   TEXT PRIMARY KEY,
    state      TEXT NOT NULL,
    last_error TEXT,
    updated_at TEXT NOT NULL
);
"""


class WatchlistNotFound(LookupError):
    pass


class DuplicateWatchlist(ValueError):
    pass


class DuplicateWatchlistItem(ValueError):
    pass


class StateDB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def init_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(SCHEMA)

    # -------------------------------------------------------------- watchlists
    def list_watchlists(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            lists = connection.execute(
                "SELECT id, name FROM watchlists ORDER BY id"
            ).fetchall()
            items = connection.execute(
                "SELECT watchlist_id, symbol FROM watchlist_items ORDER BY symbol"
            ).fetchall()

        grouped: dict[int, list[str]] = {row["id"]: [] for row in lists}
        for item in items:
            grouped.setdefault(item["watchlist_id"], []).append(item["symbol"])
        return [
            {"id": row["id"], "name": row["name"], "items": grouped.get(row["id"], [])}
            for row in lists
        ]

    def get_watchlist(self, watchlist_id: int) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, name FROM watchlists WHERE id = ?", (watchlist_id,)
            ).fetchone()
            if row is None:
                raise WatchlistNotFound(f"watchlist {watchlist_id} not found")
            items = connection.execute(
                "SELECT symbol FROM watchlist_items WHERE watchlist_id = ? ORDER BY symbol",
                (watchlist_id,),
            ).fetchall()
        return {
            "id": row["id"],
            "name": row["name"],
            "items": [item["symbol"] for item in items],
        }

    def create_watchlist(self, name: str) -> dict[str, Any]:
        clean = (name or "").strip()
        if not clean:
            raise ValueError("watchlist name must not be empty")
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    "INSERT INTO watchlists (name) VALUES (?)", (clean,)
                )
                watchlist_id = int(cursor.lastrowid or 0)
        except sqlite3.IntegrityError as exc:
            raise DuplicateWatchlist(f"watchlist {clean!r} already exists") from exc
        return {"id": watchlist_id, "name": clean, "items": []}

    def rename_watchlist(self, watchlist_id: int, name: str) -> dict[str, Any]:
        clean = (name or "").strip()
        if not clean:
            raise ValueError("watchlist name must not be empty")
        self.get_watchlist(watchlist_id)
        try:
            with self._connect() as connection:
                connection.execute(
                    "UPDATE watchlists SET name = ? WHERE id = ?", (clean, watchlist_id)
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateWatchlist(f"watchlist {clean!r} already exists") from exc
        return self.get_watchlist(watchlist_id)

    def delete_watchlist(self, watchlist_id: int) -> None:
        self.get_watchlist(watchlist_id)
        with self._connect() as connection:
            connection.execute("DELETE FROM watchlists WHERE id = ?", (watchlist_id,))

    # ------------------------------------------------------------------- items
    def add_item(self, watchlist_id: int, symbol: str) -> dict[str, Any]:
        # Raises WatchlistNotFound, which routes translate to 404.
        self.get_watchlist(watchlist_id)
        try:
            with self._connect() as connection:
                connection.execute(
                    "INSERT INTO watchlist_items (watchlist_id, symbol) VALUES (?, ?)",
                    (watchlist_id, symbol),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateWatchlistItem(
                f"{symbol} already in watchlist {watchlist_id}"
            ) from exc
        return self.get_watchlist(watchlist_id)

    def remove_item(self, watchlist_id: int, symbol: str) -> dict[str, Any]:
        self.get_watchlist(watchlist_id)
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM watchlist_items WHERE watchlist_id = ? AND symbol = ?",
                (watchlist_id, symbol),
            )
            if cursor.rowcount == 0:
                raise WatchlistNotFound(f"{symbol} not in watchlist {watchlist_id}")
        return self.get_watchlist(watchlist_id)

    # --------------------------------------------------------- provider health
    def upsert_provider_health(
        self,
        provider: str,
        state: str,
        last_error: str | None = None,
        *,
        updated_at: datetime | None = None,
    ) -> None:
        stamp = (updated_at or utc_now()).isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO provider_health (provider, state, last_error, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    state = excluded.state,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (provider, state, last_error, stamp),
            )

    def get_provider_health(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT provider, state, last_error, updated_at FROM provider_health "
                "ORDER BY provider"
            ).fetchall()
        return [dict(row) for row in rows]
