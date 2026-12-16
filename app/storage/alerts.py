"""SQLite storage for server-side price alerts."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

from app.models import utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol          TEXT NOT NULL,
    price           REAL NOT NULL,
    condition       TEXT NOT NULL,
    resolution      TEXT NOT NULL DEFAULT '1m',
    name            TEXT,
    message         TEXT,
    active          INTEGER NOT NULL DEFAULT 1,
    auto_deactivate INTEGER NOT NULL DEFAULT 1,
    expires_at      TEXT,
    created_at      TEXT NOT NULL,
    fired_at        TEXT,
    fire_count      INTEGER NOT NULL DEFAULT 0,
    last_price      REAL,
    kind            TEXT NOT NULL DEFAULT 'price',
    expression      TEXT,
    cooldown_seconds INTEGER NOT NULL DEFAULT 0,
    last_fired_at   TEXT,
    last_bar_at     TEXT,
    channels        TEXT NOT NULL DEFAULT 'in_app',
    webhook_url     TEXT
);

CREATE TABLE IF NOT EXISTS alert_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id  INTEGER NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
    fired_at  TEXT NOT NULL,
    price     REAL NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS alert_deliveries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id        INTEGER NOT NULL REFERENCES alert_events(id) ON DELETE CASCADE,
    alert_id        INTEGER NOT NULL,
    channel         TEXT NOT NULL,
    target          TEXT,
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    next_attempt_at TEXT,
    created_at      TEXT NOT NULL,
    delivered_at    TEXT
);

CREATE INDEX IF NOT EXISTS alerts_active ON alerts(active, symbol);
CREATE INDEX IF NOT EXISTS alert_events_alert ON alert_events(alert_id, fired_at);
CREATE INDEX IF NOT EXISTS alert_deliveries_event ON alert_deliveries(event_id);
CREATE INDEX IF NOT EXISTS alert_deliveries_status ON alert_deliveries(status, next_attempt_at);
"""


class AlertNotFound(LookupError):
    pass


class AlertStore:
    def __init__(self, path: Path | str, *, clock=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or utc_now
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
            self._migrate(connection)

    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        """Add Phase 6 columns to databases created by earlier versions."""
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(alerts)")
        }
        additions = {
            "kind": "TEXT NOT NULL DEFAULT 'price'",
            "expression": "TEXT",
            "cooldown_seconds": "INTEGER NOT NULL DEFAULT 0",
            "last_fired_at": "TEXT",
            "last_bar_at": "TEXT",
            "channels": "TEXT NOT NULL DEFAULT 'in_app'",
            "webhook_url": "TEXT",
        }
        for name, ddl in additions.items():
            if name not in columns:
                connection.execute(f"ALTER TABLE alerts ADD COLUMN {name} {ddl}")

    # ------------------------------------------------------------------- writes
    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = self._clock()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO alerts
                    (symbol, price, condition, resolution, name, message, active,
                     auto_deactivate, expires_at, created_at, last_price, kind,
                     expression, cooldown_seconds, channels, webhook_url)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, NULL, ?, ?, ?, ?, ?)
                """,
                (
                    payload["symbol"],
                    float(payload.get("price") or 0.0),
                    payload["condition"],
                    payload.get("resolution") or "1m",
                    payload.get("name"),
                    payload.get("message"),
                    1 if payload.get("auto_deactivate", True) else 0,
                    payload.get("expires_at"),
                    now.isoformat(),
                    payload.get("kind") or "price",
                    payload.get("expression"),
                    max(0, int(payload.get("cooldown_seconds") or 0)),
                    ",".join(_channel_list(payload.get("channels"))) or "in_app",
                    payload.get("webhook_url"),
                ),
            )
            alert_id = int(cursor.lastrowid or 0)
        return self.get(alert_id)

    def update(self, alert_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        current = self.get(alert_id)
        fields: dict[str, Any] = {}
        for key in ("name", "message", "resolution", "expires_at", "expression", "webhook_url"):
            if key in payload:
                fields[key] = payload[key]
        if "channels" in payload:
            fields["channels"] = ",".join(_channel_list(payload["channels"])) or "in_app"
        if "cooldown_seconds" in payload:
            fields["cooldown_seconds"] = max(0, int(payload["cooldown_seconds"] or 0))
        if "auto_deactivate" in payload:
            fields["auto_deactivate"] = 1 if payload["auto_deactivate"] else 0
        if not fields:
            return current
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE alerts SET {assignments} WHERE id = ?",
                (*fields.values(), alert_id),
            )
        return self.get(alert_id)

    def delete(self, ids: Iterable[int]) -> int:
        cleaned = [int(item) for item in ids]
        if not cleaned:
            return 0
        placeholders = ",".join("?" for _ in cleaned)
        with self._connect() as connection:
            cursor = connection.execute(
                f"DELETE FROM alerts WHERE id IN ({placeholders})", cleaned
            )
        return int(cursor.rowcount)

    def set_active(self, ids: Iterable[int], active: bool) -> int:
        cleaned = [int(item) for item in ids]
        if not cleaned:
            return 0
        placeholders = ",".join("?" for _ in cleaned)
        with self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE alerts SET active = ? WHERE id IN ({placeholders})",
                (1 if active else 0, *cleaned),
            )
        return int(cursor.rowcount)

    def record_fire(self, alert_id: int, price: float, *, deactivate: bool) -> dict[str, Any]:
        now = self._clock()
        stamp = now.isoformat()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT channels, webhook_url FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()
            if row is None:
                raise AlertNotFound(f"alert {alert_id} not found")
            channels = _channel_list(row["channels"])
            connection.execute(
                """
                UPDATE alerts SET fire_count = fire_count + 1, fired_at = ?,
                    last_fired_at = ?, last_price = ?,
                    active = CASE WHEN ? THEN 0 ELSE active END
                WHERE id = ?
                """,
                (stamp, stamp, float(price), 1 if deactivate else 0, alert_id),
            )
            cursor = connection.execute(
                "INSERT INTO alert_events (alert_id, fired_at, price, delivered) VALUES (?, ?, ?, 0)",
                (alert_id, stamp, float(price)),
            )
            event_id = int(cursor.lastrowid or 0)
            for channel in channels:
                target = row["webhook_url"] if channel == "webhook" else None
                # In-app delivery is the event row itself: it is complete at once.
                delivered = channel == "in_app"
                connection.execute(
                    """
                    INSERT INTO alert_deliveries
                        (event_id, alert_id, channel, target, status, attempts,
                         created_at, delivered_at, next_attempt_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        alert_id,
                        channel,
                        target,
                        "delivered" if delivered else "pending",
                        1 if delivered else 0,
                        stamp,
                        stamp if delivered else None,
                        None if delivered else stamp,
                    ),
                )
            if all(channel == "in_app" for channel in channels):
                connection.execute(
                    "UPDATE alert_events SET delivered = 1 WHERE id = ?", (event_id,)
                )
            alert = connection.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        data = _alert(alert)
        data["event_id"] = event_id
        data["delivered"] = all(channel == "in_app" for channel in channels)
        return data

    def set_last_price(self, alert_id: int, price: float) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE alerts SET last_price = ? WHERE id = ?",
                (float(price), alert_id),
            )

    def set_last_bar(self, alert_id: int, bar_at: str | None) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE alerts SET last_bar_at = ? WHERE id = ?",
                (bar_at, alert_id),
            )

    # -------------------------------------------------------------------- reads
    def get(self, alert_id: int) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()
        if row is None:
            raise AlertNotFound(f"alert {alert_id} not found")
        return _alert(row)

    def list(
        self,
        *,
        symbol: str | None = None,
        active: bool | None = None,
        ids: Iterable[int] | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol)
        if active is not None:
            clauses.append("active = ?")
            params.append(1 if active else 0)
        if ids:
            cleaned = [int(item) for item in ids]
            clauses.append(f"id IN ({','.join('?' for _ in cleaned)})")
            params.extend(cleaned)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM alerts {where} ORDER BY created_at DESC, id DESC", params
            ).fetchall()
        return [_alert(row) for row in rows]

    def active(self) -> list[dict[str, Any]]:
        return self.list(active=True)

    def events(
        self,
        *,
        days: int = 7,
        symbol: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["e.fired_at >= ?"]
        params: list[Any] = [_days_ago(days)]
        if symbol:
            clauses.append("a.symbol = ?")
            params.append(symbol)
        params.append(max(1, min(int(limit), 1000)))
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT e.id, e.alert_id, e.fired_at, e.price, e.delivered,
                       a.symbol, a.condition, a.name, a.message, a.price AS threshold,
                       a.kind, a.expression, a.channels
                FROM alert_events e JOIN alerts a ON a.id = e.alert_id
                WHERE {' AND '.join(clauses)}
                ORDER BY e.fired_at DESC, e.id DESC LIMIT ?
                """,
                params,
            ).fetchall()
        events = []
        for row in rows:
            event = dict(row)
            event["delivered"] = bool(event["delivered"])
            event["channels"] = _channel_list(event.get("channels"))
            event["delivery"] = ",".join(event["channels"])
            if event.get("kind") in ("indicator", "expression"):
                event["threshold"] = None
            events.append(event)
        return events

    # -------------------------------------------------------------- deliveries
    def pending_deliveries(
        self, now_iso: str | None = None, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Pending email/webhook deliveries that are due for an attempt."""
        stamp = now_iso or self._clock().isoformat()
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT d.id, d.event_id, d.alert_id, d.channel, d.target,
                       d.status, d.attempts, d.last_error, d.next_attempt_at,
                       d.created_at, d.delivered_at,
                       e.fired_at, e.price, a.symbol, a.kind, a.expression,
                       a.name, a.message, a.price AS threshold, a.channels
                FROM alert_deliveries d
                JOIN alert_events e ON e.id = d.event_id
                JOIN alerts a ON a.id = d.alert_id
                WHERE d.status = 'pending'
                  AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?)
                ORDER BY d.id ASC LIMIT ?
                """,
                (stamp, max(1, min(int(limit), 500))),
            ).fetchall()
        return [_delivery(row) for row in rows]

    def finish_delivery(
        self,
        delivery_id: int,
        *,
        status: str,
        error: str | None = None,
        target: str | None = None,
        next_attempt_at: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock().isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE alert_deliveries SET status = ?, attempts = attempts + 1,
                    last_error = ?, target = COALESCE(?, target),
                    next_attempt_at = ?, delivered_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    error,
                    target,
                    next_attempt_at if status == "pending" else None,
                    now if status == "delivered" else None,
                    int(delivery_id),
                ),
            )
            row = connection.execute(
                "SELECT event_id FROM alert_deliveries WHERE id = ?", (int(delivery_id),)
            ).fetchone()
            if row is not None:
                self._refresh_event_delivered(connection, int(row["event_id"]))
            delivery = connection.execute(
                "SELECT * FROM alert_deliveries WHERE id = ?", (int(delivery_id),)
            ).fetchone()
        return dict(delivery) if delivery is not None else {}

    @staticmethod
    def _refresh_event_delivered(connection: sqlite3.Connection, event_id: int) -> None:
        pending = connection.execute(
            "SELECT COUNT(*) AS n FROM alert_deliveries WHERE event_id = ? AND status != 'delivered'",
            (event_id,),
        ).fetchone()["n"]
        connection.execute(
            "UPDATE alert_events SET delivered = ? WHERE id = ?",
            (1 if int(pending) == 0 else 0, event_id),
        )

    def event_deliveries(self, event_id: int) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM alert_deliveries WHERE event_id = ? ORDER BY id ASC",
                (int(event_id),),
            ).fetchall()
        return [dict(row) for row in rows]

    def deliveries(
        self,
        *,
        days: int = 7,
        alert_id: int | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses = ["e.fired_at >= ?"]
        params: list[Any] = [_days_ago(days, self._clock)]
        if alert_id is not None:
            clauses.append("d.alert_id = ?")
            params.append(int(alert_id))
        params.append(max(1, min(int(limit), 1000)))
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT d.id, d.event_id, d.alert_id, d.channel, d.target, d.status,
                       d.attempts, d.last_error, d.next_attempt_at, d.created_at,
                       d.delivered_at, e.fired_at, e.price, a.symbol
                FROM alert_deliveries d
                JOIN alert_events e ON e.id = d.event_id
                JOIN alerts a ON a.id = d.alert_id
                WHERE {' AND '.join(clauses)}
                ORDER BY d.id DESC LIMIT ?
                """,
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def retry_deliveries(self, event_ids: Iterable[int] | None = None) -> int:
        """Put failed deliveries back in the queue."""
        now = self._clock().isoformat()
        cleaned = [int(item) for item in (event_ids or [])]
        clauses = ["status = 'failed'"]
        params: list[Any] = []
        if cleaned:
            clauses.append(f"event_id IN ({','.join('?' for _ in cleaned)})")
            params.extend(cleaned)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT DISTINCT event_id FROM alert_deliveries WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()
            cursor = connection.execute(
                f"UPDATE alert_deliveries SET status = 'pending', attempts = 0, "
                f"last_error = NULL, next_attempt_at = ? WHERE {' AND '.join(clauses)}",
                (now, *params),
            )
            for row in rows:
                self._refresh_event_delivered(connection, int(row["event_id"]))
        return int(cursor.rowcount)


def _channel_list(raw: Any) -> list[str]:
    """Normalise stored channels (comma text or list) to a clean list."""
    if raw is None:
        return ["in_app"]
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(part).strip() for part in raw if str(part).strip()]
    else:
        items = []
    seen: list[str] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen or ["in_app"]


def _delivery(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["channels"] = _channel_list(data.get("channels"))
    return data


def _alert(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["active"] = bool(data["active"])
    data["auto_deactivate"] = bool(data["auto_deactivate"])
    data["channels"] = _channel_list(data.get("channels"))
    data["delivery"] = ",".join(data["channels"])
    data["delivered"] = False
    data.setdefault("kind", "price")
    data["cooldown_seconds"] = int(data.get("cooldown_seconds") or 0)
    if data["kind"] in ("indicator", "expression"):
        # There is no single threshold price: the condition lives in `expression`.
        data["price"] = None
    return data


def _days_ago(days: int, clock=None) -> str:
    from datetime import timedelta

    current = (clock or utc_now)()
    return (current - timedelta(days=max(1, int(days)))).isoformat()


__all__ = ["AlertNotFound", "AlertStore"]
