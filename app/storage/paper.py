"""Paper-trading ledger on the same SQLite file as watchlists.

Design rules that keep the numbers honest:

* **Fills are the only truth.** Cash, positions and P&L are replayed from
  ``paper_fills`` on every read instead of being mutated in place, so an
  interrupted request cannot leave a position that disagrees with its ledger.
* **One account.** ``paper_accounts`` is constrained to ``id = 1``; this is a
  personal terminal, not a multi-tenant brokerage.
* **Status changes are compare-and-set.** ``claim``/``cancel`` only update rows
  still in an expected status, so the Python and Rust servers cannot both fill
  the same order when they share ``data/state.db``.
"""

from __future__ import annotations

import math
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

from app.models import utc_now

WORKING_STATUSES = ("new", "accepted", "partially_filled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_accounts (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    base_currency TEXT NOT NULL DEFAULT 'USD',
    starting_cash REAL NOT NULL,
    created_at    TEXT NOT NULL,
    reset_at      TEXT
);

CREATE TABLE IF NOT EXISTS paper_orders (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    client_order_id  TEXT NOT NULL UNIQUE,
    symbol           TEXT NOT NULL,
    side             TEXT NOT NULL,
    order_type       TEXT NOT NULL,
    qty              REAL,
    notional         REAL,
    limit_price      REAL,
    stop_price       REAL,
    tif              TEXT NOT NULL DEFAULT 'day',
    status           TEXT NOT NULL,
    reject_reason    TEXT,
    filled_qty       REAL NOT NULL DEFAULT 0,
    avg_fill_price   REAL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    session_date     TEXT,
    expires_at       TEXT,
    reserved_cash    REAL NOT NULL DEFAULT 0,
    take_profit      REAL,
    stop_loss        REAL,
    oco_group        TEXT,
    parent_id        INTEGER
);

CREATE TABLE IF NOT EXISTS paper_fills (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER NOT NULL REFERENCES paper_orders(id) ON DELETE CASCADE,
    symbol       TEXT NOT NULL,
    side         TEXT NOT NULL,
    qty          REAL NOT NULL,
    price        REAL NOT NULL,
    fees         REAL NOT NULL DEFAULT 0,
    filled_at    TEXT NOT NULL,
    quote_source TEXT,
    slippage_bps REAL
);

CREATE TABLE IF NOT EXISTS paper_snapshots (
    taken_on        TEXT PRIMARY KEY,
    cash            REAL NOT NULL,
    positions_value REAL NOT NULL,
    equity          REAL NOT NULL,
    realized_pnl    REAL NOT NULL,
    unrealized_pnl  REAL NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_cash_flows (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    at     TEXT NOT NULL,
    amount REAL NOT NULL,          -- positive deposit, negative withdrawal
    note   TEXT
);

CREATE TABLE IF NOT EXISTS paper_events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    at       TEXT NOT NULL,
    kind     TEXT NOT NULL,
    order_id INTEGER,
    detail   TEXT
);

CREATE INDEX IF NOT EXISTS paper_orders_status ON paper_orders(status);
CREATE INDEX IF NOT EXISTS paper_orders_symbol ON paper_orders(symbol, created_at);
CREATE INDEX IF NOT EXISTS paper_fills_symbol ON paper_fills(symbol, filled_at);
"""

# Columns added after the first release. ``CREATE TABLE IF NOT EXISTS`` cannot
# alter an existing table, and this file ships in a repo people clone over their
# own data/ directory, so the migration is explicit and idempotent.
_ADDED_COLUMNS = (
    ("reserved_cash", "REAL NOT NULL DEFAULT 0"),
    ("take_profit", "REAL"),
    ("stop_loss", "REAL"),
    ("oco_group", "TEXT"),
    ("parent_id", "INTEGER"),
)


class PaperNotFound(LookupError):
    pass


class PaperConflict(ValueError):
    pass


def new_client_id() -> str:
    return uuid.uuid4().hex


class PaperStore:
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
            existing = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(paper_orders)")
            }
            for name, ddl in _ADDED_COLUMNS:
                if name not in existing:
                    connection.execute(f"ALTER TABLE paper_orders ADD COLUMN {name} {ddl}")
            # Indexes on migrated columns must come after the ALTER statements.
            connection.executescript(
                """
                CREATE INDEX IF NOT EXISTS paper_orders_oco ON paper_orders(oco_group);
                CREATE INDEX IF NOT EXISTS paper_orders_parent ON paper_orders(parent_id);
                """
            )

    # ----------------------------------------------------------------- account
    def get_account(self) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, base_currency, starting_cash, created_at, reset_at "
                "FROM paper_accounts WHERE id = 1"
            ).fetchone()
        return dict(row) if row else None

    def create_account(
        self, starting_cash: float, base_currency: str = "USD", *, now: datetime | None = None
    ) -> dict[str, Any]:
        if starting_cash <= 0:
            raise ValueError("starting_cash must be positive")
        stamp = (now or utc_now()).isoformat()
        with self._connect() as connection:
            try:
                connection.execute(
                    "INSERT INTO paper_accounts "
                    "(id, base_currency, starting_cash, created_at) VALUES (1, ?, ?, ?)",
                    (base_currency.upper(), float(starting_cash), stamp),
                )
            except sqlite3.IntegrityError as exc:
                raise PaperConflict("a paper account already exists") from exc
        account = self.get_account()
        assert account is not None
        return account

    def reset_account(
        self, starting_cash: float | None = None, *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Wipe orders, fills, snapshots and events; keep the account row.

        Watchlists live in separate tables, so a reset never touches them.
        """
        stamp = (now or utc_now()).isoformat()
        with self._connect() as connection:
            account = connection.execute(
                "SELECT starting_cash FROM paper_accounts WHERE id = 1"
            ).fetchone()
            if account is None:
                raise PaperNotFound("no paper account")
            cash = float(starting_cash) if starting_cash is not None else account["starting_cash"]
            if cash <= 0:
                raise ValueError("starting_cash must be positive")
            connection.execute("DELETE FROM paper_fills")
            connection.execute("DELETE FROM paper_orders")
            connection.execute("DELETE FROM paper_snapshots")
            connection.execute("DELETE FROM paper_events")
            connection.execute(
                "UPDATE paper_accounts SET starting_cash = ?, reset_at = ? WHERE id = 1",
                (cash, stamp),
            )
            connection.execute(
                "INSERT INTO paper_events (at, kind, detail) VALUES (?, 'reset', ?)",
                (stamp, f"starting_cash={cash:.2f}"),
            )
        result = self.get_account()
        assert result is not None
        return result

    def add_cash_flow(
        self, amount: float, *, note: str | None = None, now: datetime | None = None
    ) -> dict[str, Any]:
        """Deposit (positive) or withdraw (negative) virtual cash.

        ``starting_cash`` is treated as **total contributed capital**, so equity
        minus it stays the true profit after a deposit. Returns are then simple
        return on contributions, documented as such in the UI.
        """
        if not math.isfinite(amount) or amount == 0:
            raise ValueError("amount must be a non-zero number")
        stamp = (now or utc_now()).isoformat()
        with self._connect() as connection:
            account = connection.execute(
                "SELECT starting_cash FROM paper_accounts WHERE id = 1"
            ).fetchone()
            if account is None:
                raise PaperNotFound("no paper account")
            total = float(account["starting_cash"]) + amount
            if total <= 0:
                raise ValueError("withdrawal exceeds contributed capital")
            connection.execute(
                "UPDATE paper_accounts SET starting_cash = ? WHERE id = 1", (total,)
            )
            connection.execute(
                "INSERT INTO paper_cash_flows (at, amount, note) VALUES (?, ?, ?)",
                (stamp, float(amount), note),
            )
            connection.execute(
                "INSERT INTO paper_events (at, kind, detail) VALUES (?, ?, ?)",
                (stamp, "deposit" if amount > 0 else "withdraw", f"{amount:.2f}"),
            )
        result = self.get_account()
        assert result is not None
        return result

    def list_cash_flows(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM paper_cash_flows ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ orders
    def insert_order(self, order: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
        stamp = (now or utc_now()).isoformat()
        values = {
            "client_order_id": order.get("client_order_id") or new_client_id(),
            "symbol": order["symbol"],
            "side": order["side"],
            "order_type": order["order_type"],
            "qty": order.get("qty"),
            "notional": order.get("notional"),
            "limit_price": order.get("limit_price"),
            "stop_price": order.get("stop_price"),
            "tif": order.get("tif") or "day",
            "status": order.get("status") or "new",
            "reject_reason": order.get("reject_reason"),
            "session_date": order.get("session_date"),
            "expires_at": order.get("expires_at"),
            "reserved_cash": order.get("reserved_cash") or 0.0,
            "take_profit": order.get("take_profit"),
            "stop_loss": order.get("stop_loss"),
            "oco_group": order.get("oco_group"),
            "parent_id": order.get("parent_id"),
        }
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO paper_orders
                        (client_order_id, symbol, side, order_type, qty, notional,
                         limit_price, stop_price, tif, status, reject_reason,
                         created_at, updated_at, session_date, expires_at,
                         reserved_cash, take_profit, stop_loss, oco_group, parent_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        values["client_order_id"], values["symbol"], values["side"],
                        values["order_type"], values["qty"], values["notional"],
                        values["limit_price"], values["stop_price"], values["tif"],
                        values["status"], values["reject_reason"], stamp, stamp,
                        values["session_date"], values["expires_at"],
                        values["reserved_cash"], values["take_profit"],
                        values["stop_loss"], values["oco_group"], values["parent_id"],
                    ),
                )
                order_id = int(cursor.lastrowid or 0)
                connection.execute(
                    "INSERT INTO paper_events (at, kind, order_id, detail) "
                    "VALUES (?, 'submit', ?, ?)",
                    (stamp, order_id, f"{values['side']} {values['symbol']} {values['order_type']}"),
                )
        except sqlite3.IntegrityError as exc:
            raise PaperConflict("client_order_id already used") from exc
        return self.get_order(order_id)

    def get_order(self, order_id: int) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM paper_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise PaperNotFound(f"order {order_id} not found")
            fills = connection.execute(
                "SELECT * FROM paper_fills WHERE order_id = ? ORDER BY id", (order_id,)
            ).fetchall()
        order = dict(row)
        order["fills"] = [dict(fill) for fill in fills]
        return order

    def get_order_by_client_id(self, client_order_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id FROM paper_orders WHERE client_order_id = ?", (client_order_id,)
            ).fetchone()
        return self.get_order(int(row["id"])) if row else None

    def list_orders(
        self,
        *,
        status: str | None = None,
        symbol: str | None = None,
        limit: int = 200,
        top_level_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if top_level_only:
            clauses.append("parent_id IS NULL")
        if status == "working":
            clauses.append(f"status IN ({','.join('?' * len(WORKING_STATUSES))})")
            params.extend(WORKING_STATUSES)
        elif status:
            clauses.append("status = ?")
            params.append(status)
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 1000)))
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM paper_orders {where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
        return [dict(row) for row in rows]

    def working_orders(self) -> list[dict[str, Any]]:
        return self.list_orders(status="working", limit=1000)

    def bracket_children(self, parent_id: int) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM paper_orders WHERE parent_id = ? ORDER BY id", (parent_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def fill_order(
        self,
        order_id: int,
        *,
        symbol: str,
        side: str,
        qty: float,
        price: float,
        fees: float,
        quote_source: str | None,
        slippage_bps: float | None,
        now: datetime | None = None,
    ) -> bool:
        """Atomically claim a working order and record its fill.

        The status update is a compare-and-set inside the same transaction as the
        insert, so two servers sharing this file cannot both fill one order and a
        failure cannot leave a filled order without its fill row.
        """
        stamp = (now or utc_now()).isoformat()
        placeholders = ",".join("?" * len(WORKING_STATUSES))
        with self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE paper_orders SET status = 'filled', filled_qty = ?, "
                f"avg_fill_price = ?, updated_at = ?, reserved_cash = 0 "
                f"WHERE id = ? AND status IN ({placeholders})",
                (qty, price, stamp, order_id, *WORKING_STATUSES),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                """
                INSERT INTO paper_fills
                    (order_id, symbol, side, qty, price, fees, filled_at,
                     quote_source, slippage_bps)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (order_id, symbol, side, qty, price, fees, stamp, quote_source, slippage_bps),
            )
            oco = connection.execute(
                "SELECT oco_group FROM paper_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if oco and oco["oco_group"]:
                # OCO: the other leg of a bracket is dead the moment one fills.
                connection.execute(
                    "UPDATE paper_orders SET status = 'canceled', updated_at = ? "
                    "WHERE oco_group = ? AND id != ? AND status IN ('new','accepted')",
                    (stamp, oco["oco_group"], order_id),
                )
            connection.execute(
                "INSERT INTO paper_events (at, kind, order_id, detail) "
                "VALUES (?, 'fill', ?, ?)",
                (stamp, order_id, f"{qty} @ {price:.4f}"),
            )
            return True

    def reject(self, order_id: int, reason: str, *, now: datetime | None = None) -> None:
        stamp = (now or utc_now()).isoformat()
        with self._connect() as connection:
            connection.execute(
                "UPDATE paper_orders SET status = 'rejected', reject_reason = ?, "
                "updated_at = ? WHERE id = ?",
                (reason, stamp, order_id),
            )
            connection.execute(
                "INSERT INTO paper_events (at, kind, order_id, detail) "
                "VALUES (?, 'reject', ?, ?)",
                (stamp, order_id, reason),
            )

    def cancel(self, order_id: int, *, now: datetime | None = None) -> bool:
        stamp = (now or utc_now()).isoformat()
        placeholders = ",".join("?" * len(WORKING_STATUSES))
        with self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE paper_orders SET status = 'canceled', updated_at = ? "
                f"WHERE id = ? AND status IN ({placeholders})",
                (stamp, order_id, *WORKING_STATUSES),
            )
            if cursor.rowcount == 1:
                connection.execute(
                    "INSERT INTO paper_events (at, kind, order_id, detail) "
                    "VALUES (?, 'cancel', ?, 'user canceled')",
                    (stamp, order_id),
                )
                return True
            return False

    def expire(self, order_id: int, *, now: datetime | None = None) -> bool:
        stamp = (now or utc_now()).isoformat()
        placeholders = ",".join("?" * len(WORKING_STATUSES))
        with self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE paper_orders SET status = 'expired', updated_at = ? "
                f"WHERE id = ? AND status IN ({placeholders})",
                (stamp, order_id, *WORKING_STATUSES),
            )
            return cursor.rowcount == 1

    # ------------------------------------------------------------------- fills
    def add_fill(
        self,
        *,
        order_id: int,
        symbol: str,
        side: str,
        qty: float,
        price: float,
        fees: float = 0.0,
        quote_source: str | None = None,
        slippage_bps: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        stamp = (now or utc_now()).isoformat()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO paper_fills
                    (order_id, symbol, side, qty, price, fees, filled_at,
                     quote_source, slippage_bps)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (order_id, symbol, side, qty, price, fees, stamp, quote_source, slippage_bps),
            )
            fill_id = int(cursor.lastrowid or 0)
            row = connection.execute(
                "SELECT * FROM paper_fills WHERE id = ?", (fill_id,)
            ).fetchone()
        assert row is not None
        return dict(row)

    def list_fills(self, *, symbol: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        where = "WHERE symbol = ?" if symbol else ""
        params: list[Any] = [symbol] if symbol else []
        params.append(max(1, min(int(limit), 1000)))
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM paper_fills {where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
        return [dict(row) for row in rows]

    def all_fills(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM paper_fills ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ ledger
    def ledger(self) -> dict[str, Any]:
        """Replay every fill into cash, positions and realized P&L.

        Average cost per symbol; a sell realises against the running average and
        reduces the cost basis proportionally. Fees reduce cash and realized P&L.
        """
        account = self.get_account()
        if account is None:
            raise PaperNotFound("no paper account")

        positions: dict[str, dict[str, float]] = {}
        realized_total = 0.0
        fees_total = 0.0
        cash = float(account["starting_cash"])

        for fill in self.all_fills():
            qty = float(fill["qty"])
            price = float(fill["price"])
            fees = float(fill["fees"] or 0.0)
            fees_total += fees
            pos = positions.setdefault(fill["symbol"], {"qty": 0.0, "cost": 0.0, "realized": 0.0})
            if fill["side"] == "buy":
                cash -= qty * price + fees
                pos["qty"] += qty
                pos["cost"] += qty * price + fees
            else:
                cash += qty * price - fees
                if pos["qty"] > 0:
                    avg = pos["cost"] / pos["qty"]
                    closed = min(qty, pos["qty"])
                    realized = closed * (price - avg) - fees
                    pos["realized"] += realized
                    realized_total += realized
                    pos["cost"] -= avg * closed
                    pos["qty"] -= closed
                if pos["qty"] <= 1e-9:
                    pos["qty"] = 0.0
                    pos["cost"] = 0.0

        positions = {symbol: pos for symbol, pos in positions.items() if pos["qty"] > 1e-9}
        return {
            "account": account,
            "cash": cash,
            "realized_pnl": realized_total,
            "fees": fees_total,
            "positions": {
                symbol: {
                    "qty": pos["qty"],
                    "avg_cost": pos["cost"] / pos["qty"] if pos["qty"] else 0.0,
                    "cost_basis": pos["cost"],
                    "realized": pos["realized"],
                }
                for symbol, pos in positions.items()
            },
        }

    def closed_trades(self) -> list[dict[str, Any]]:
        """Every sell fill with the realized P&L it booked, in fill order."""
        positions: dict[str, dict[str, float]] = {}
        trades: list[dict[str, Any]] = []
        for fill in self.all_fills():
            qty = float(fill["qty"])
            price = float(fill["price"])
            fees = float(fill["fees"] or 0.0)
            pos = positions.setdefault(fill["symbol"], {"qty": 0.0, "cost": 0.0})
            if fill["side"] == "buy":
                pos["qty"] += qty
                pos["cost"] += qty * price + fees
                continue
            if pos["qty"] <= 0:
                continue
            avg = pos["cost"] / pos["qty"]
            closed = min(qty, pos["qty"])
            trades.append(
                {
                    "symbol": fill["symbol"],
                    "qty": closed,
                    "price": price,
                    "avg_cost": avg,
                    "realized": closed * (price - avg) - fees,
                    "filled_at": fill["filled_at"],
                }
            )
            pos["cost"] -= avg * closed
            pos["qty"] -= closed
            if pos["qty"] <= 1e-9:
                pos["qty"] = 0.0
                pos["cost"] = 0.0
        return trades

    # --------------------------------------------------------------- snapshots
    def upsert_snapshot(self, snapshot: dict[str, Any], *, now: datetime | None = None) -> None:
        stamp = (now or utc_now()).isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO paper_snapshots
                    (taken_on, cash, positions_value, equity, realized_pnl,
                     unrealized_pnl, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(taken_on) DO UPDATE SET
                    cash = excluded.cash,
                    positions_value = excluded.positions_value,
                    equity = excluded.equity,
                    realized_pnl = excluded.realized_pnl,
                    unrealized_pnl = excluded.unrealized_pnl,
                    updated_at = excluded.updated_at
                """,
                (
                    snapshot["taken_on"], snapshot["cash"], snapshot["positions_value"],
                    snapshot["equity"], snapshot["realized_pnl"],
                    snapshot["unrealized_pnl"], stamp,
                ),
            )

    def list_snapshots(self, limit: int = 400) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT taken_on, cash, positions_value, equity, realized_pnl, "
                "unrealized_pnl, updated_at FROM paper_snapshots "
                "ORDER BY taken_on DESC LIMIT ?",
                (max(1, min(int(limit), 5000)),),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    # ------------------------------------------------------------------ events
    def log_event(
        self, kind: str, *, order_id: int | None = None, detail: str | None = None,
        now: datetime | None = None,
    ) -> None:
        stamp = (now or utc_now()).isoformat()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO paper_events (at, kind, order_id, detail) VALUES (?, ?, ?, ?)",
                (stamp, kind, order_id, detail),
            )

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM paper_events ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [dict(row) for row in rows]


def sum_filled(fills: Iterable[dict[str, Any]]) -> float:
    return sum(float(fill["qty"]) for fill in fills)
