"""Paper-trading engine: order validation, simulated fills, portfolio math.

Everything here is a **simulation over delayed quotes**. A fill is the newest
quote plus a modelled slippage, gated by the venue session, and the dashboard
labels it as simulated. No brokerage is contacted and no real order exists.

Free data has no bid/ask, so the quote price is treated as the mid. That is an
approximation and is why fills are described as simulated rather than as
executions.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.models import Quote, validate_symbol
from app.services.markets import MarketInfo, market_for_symbol, market_status_for, venue_for_symbol
from app.services.quotes import QuoteService
from app.storage.paper import PaperStore, new_client_id

log = logging.getLogger(__name__)

# Modelled execution cost. Small enough to be realistic for liquid names, large
# enough that the dashboard does not pretend a delayed mid is a perfect fill.
DEFAULT_SLIPPAGE_BPS = 5.0
TRADABLE_STATUSES = ("open", "post")
USD = "USD"
MAX_QUOTE_ATTEMPTS = 2


class PaperError(Exception):
    code = "paper_error"
    status_code = 400


class NoPaperAccount(PaperError):
    code = "no_account"
    status_code = 404


class PaperOrderNotFound(PaperError):
    code = "order_not_found"
    status_code = 404


class QuoteUnavailable(PaperError):
    code = "quote_unavailable"
    status_code = 503


class NotTradable(PaperError):
    """Venue or currency this simulator cannot account for."""

    code = "not_tradable"
    status_code = 422


def _round(value: float, digits: int = 2) -> float:
    return round(float(value) + 0.0, digits)


def _venue_close_after(info: MarketInfo, now: datetime) -> datetime | None:
    """End of the current-or-next session, used as a day order's expiry.

    Probing at local noon avoids the ambiguity of "is this instant before or
    after the close" for every venue, including US half days.
    """
    tz = ZoneInfo(info.timezone)
    local = now.astimezone(tz)
    for offset in range(0, 9):
        probe = (local + timedelta(days=offset)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        status = market_status_for(info, now=probe)
        if not status.get("is_trading_day", False):
            continue
        closing = status.get("post_close") or status.get("close")
        if not closing:
            continue
        close_at = datetime.fromisoformat(closing.replace("Z", "+00:00"))
        if close_at > now:
            return close_at
    return None


def _session_date(info: MarketInfo, now: datetime) -> str:
    return now.astimezone(ZoneInfo(info.timezone)).date().isoformat()


def _fill_price(order: dict[str, Any], quote: Quote, slippage_bps: float) -> float | None:
    """Price at which this order would fill against ``quote``, or None.

    Buys pay up and sells give up the modelled slippage; limit orders never fill
    worse than their limit.
    """
    px = float(quote.price)
    if px <= 0:
        return None
    slip = slippage_bps / 10_000.0
    side = order["side"]
    order_type = order["order_type"]
    limit = order.get("limit_price")
    stop = order.get("stop_price")

    if order_type in ("limit", "stop_limit") and limit is not None:
        if side == "buy" and px > float(limit):
            return None
        if side == "sell" and px < float(limit):
            return None

    if order_type in ("stop", "stop_limit") and stop is not None:
        if side == "buy" and px < float(stop):
            return None
        if side == "sell" and px > float(stop):
            return None

    if side == "buy":
        price = px * (1.0 + slip)
        if order_type in ("limit", "stop_limit") and limit is not None:
            price = min(price, float(limit))
        return price
    price = px * (1.0 - slip)
    if order_type in ("limit", "stop_limit") and limit is not None:
        price = max(price, float(limit))
    return price


class PaperService:
    def __init__(
        self,
        store: PaperStore,
        quotes: QuoteService,
        *,
        slippage_bps: float = DEFAULT_SLIPPAGE_BPS,
        clock: Any = None,
    ):
        self.store = store
        self.quotes = quotes
        self.slippage_bps = float(slippage_bps)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------ helpers
    def _now(self) -> datetime:
        moment = self._clock()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)

    def _require_account(self) -> dict[str, Any]:
        account = self.store.get_account()
        if account is None:
            raise NoPaperAccount("create a paper account first (POST /paper/account)")
        return account

    async def _quotes_for(self, symbols: list[str]) -> tuple[dict[str, Quote], dict[str, str]]:
        if not symbols:
            return {}, {}
        quotes, errors, _ = await self.quotes.get_quotes(symbols)
        return quotes, errors

    def _ensure_usd(self, symbol: str) -> MarketInfo:
        if symbol.startswith("^"):
            raise NotTradable(f"{symbol} is an index, not a tradable instrument")
        info = venue_for_symbol(symbol)
        if info is None:
            raise NotTradable(
                f"{symbol} is on a venue this terminal cannot quote; paper trading "
                "supports US symbols only"
            )
        if info.currency != USD:
            raise NotTradable(
                f"paper trading is USD-only for now; {symbol} trades in {info.currency} "
                "and multi-currency accounting is not implemented yet"
            )
        return info

    def _working_reservations(self) -> tuple[float, dict[str, float]]:
        """Cash and shares held by working orders.

        Bracket exits (take-profit and stop-loss on one position) are OCO: both
        legs reserve the same shares, so a group counts once at its largest leg
        instead of twice. Counting both would reject every bracket as
        "insufficient position".
        """
        reserved_cash = 0.0
        per_symbol: dict[str, list[tuple[str | None, float]]] = {}
        for order in self.store.working_orders():
            if order["side"] == "buy":
                reserved_cash += float(order.get("reserved_cash") or 0.0)
                continue
            remaining = float(order["qty"] or 0.0) - float(order["filled_qty"] or 0.0)
            if remaining <= 0:
                continue
            per_symbol.setdefault(order["symbol"], []).append(
                (order.get("oco_group"), remaining)
            )

        reserved_qty: dict[str, float] = {}
        for symbol, legs in per_symbol.items():
            plain = sum(qty for group, qty in legs if not group)
            groups: dict[str, float] = {}
            for group, qty in legs:
                if group:
                    groups[group] = max(groups.get(group, 0.0), qty)
            reserved_qty[symbol] = plain + sum(groups.values())
        return reserved_cash, reserved_qty

    # ------------------------------------------------------------------ account
    def create_account(self, starting_cash: float, base_currency: str = "USD") -> dict[str, Any]:
        return self.store.create_account(starting_cash, base_currency, now=self._now())

    def reset_account(self, starting_cash: float | None = None) -> dict[str, Any]:
        return self.store.reset_account(starting_cash, now=self._now())

    def deposit(self, amount: float) -> dict[str, Any]:
        """Add or remove virtual cash.

        Withdrawals may not exceed settled cash, so the account cannot go
        negative through the funds form.
        """
        self._require_account()
        if not math.isfinite(amount) or amount == 0:
            raise PaperError("amount must be a non-zero number")
        if amount < 0:
            cash = self.store.ledger()["cash"]
            if abs(amount) > cash + 1e-9:
                raise PaperError(
                    f"cannot withdraw {abs(amount):,.2f} USD; settled cash is {cash:,.2f} USD"
                )
        return self.store.add_cash_flow(amount, now=self._now())

    def cash_flows(self, limit: int = 50) -> list[dict[str, Any]]:
        self._require_account()
        return self.store.list_cash_flows(limit)

    async def close_position(self, symbol: str) -> dict[str, Any]:
        """Market-sell the whole position, cancelling its working exits first.

        Reserved shares from a bracket would otherwise make the close look like
        an oversell.
        """
        self._require_account()
        symbol = validate_symbol(symbol)
        for order in self.store.working_orders():
            if order["symbol"] == symbol and order["side"] == "sell":
                self.store.cancel(order["id"], now=self._now())
        position = self.store.ledger()["positions"].get(symbol)
        if not position or position["qty"] <= 0:
            raise PaperError(f"no open position in {symbol}")
        return await self.submit(
            {"symbol": symbol, "side": "sell", "order_type": "market", "qty": position["qty"]}
        )

    async def overview(self) -> dict[str, Any]:
        """Account, positions and P&L in one call. Reconciles first, then marks."""
        self._require_account()
        await self.reconcile()
        ledger = self.store.ledger()
        positions = list(ledger["positions"])
        quotes, errors = await self._quotes_for(positions + [
            order["symbol"] for order in self.store.working_orders()
        ])

        bracket_prices: dict[str, dict[str, float]] = {}
        for working in self.store.working_orders():
            if working["side"] != "sell" or not working.get("parent_id"):
                continue
            slot = bracket_prices.setdefault(working["symbol"], {})
            if working["order_type"] == "limit" and working.get("limit_price"):
                slot["take_profit"] = float(working["limit_price"])
            elif working.get("stop_price"):
                slot["stop_loss"] = float(working["stop_price"])

        rows: list[dict[str, Any]] = []
        positions_value = 0.0
        day_pnl = 0.0
        unrealized = 0.0
        for symbol, pos in sorted(ledger["positions"].items()):
            quote = quotes.get(symbol)
            price = float(quote.price) if quote else pos["avg_cost"]
            market_value = pos["qty"] * price
            pos_unrealized = market_value - pos["cost_basis"]
            day_change = 0.0
            if quote and quote.previous_close:
                day_change = pos["qty"] * (price - float(quote.previous_close))
            positions_value += market_value
            unrealized += pos_unrealized
            day_pnl += day_change
            rows.append(
                {
                    "symbol": symbol,
                    "qty": _round(pos["qty"], 6),
                    "avg_cost": _round(pos["avg_cost"], 4),
                    "cost_basis": _round(pos["cost_basis"], 2),
                    "price": _round(price, 4),
                    "market_value": _round(market_value, 2),
                    "unrealized_pnl": _round(pos_unrealized, 2),
                    "unrealized_pct": _round((pos_unrealized / pos["cost_basis"]) * 100, 2)
                    if pos["cost_basis"]
                    else 0.0,
                    "day_change": _round(day_change, 2),
                    "realized_pnl": _round(pos["realized"], 2),
                    "quote_ok": quote is not None,
                    "stale": bool(quote.stale) if quote else True,
                    "currency": (quote.currency if quote else None) or USD,
                    "market": (quote.market if quote else None) or "US",
                    "take_profit": bracket_prices.get(symbol, {}).get("take_profit"),
                    "stop_loss": bracket_prices.get(symbol, {}).get("stop_loss"),
                }
            )

        cash = ledger["cash"]
        equity = cash + positions_value
        starting = float(ledger["account"]["starting_cash"])
        total_pnl = equity - starting

        # Today's realised P&L belongs in the day number too, otherwise a closed
        # winner vanishes from the dashboard at the moment it is booked.
        et = ZoneInfo("America/New_York")
        today = self._now().astimezone(et).date().isoformat()
        for trade in self.store.closed_trades():
            stamp = datetime.fromisoformat(str(trade["filled_at"]).replace("Z", "+00:00"))
            if stamp.astimezone(et).date().isoformat() == today:
                day_pnl += float(trade["realized"])

        if rows:
            for row in rows:
                row["weight"] = _round(row["market_value"] / equity * 100, 2) if equity else 0.0
        else:
            for row in rows:
                row["weight"] = 0.0

        self._maybe_snapshot(equity, cash, positions_value, ledger["realized_pnl"], unrealized)

        return {
            "account": {
                **ledger["account"],
                "cash": _round(cash, 2),
                "equity": _round(equity, 2),
                "buying_power": _round(max(cash, 0.0), 2),
            },
            "cash": _round(cash, 2),
            "equity": _round(equity, 2),
            "positions_value": _round(positions_value, 2),
            "buying_power": _round(max(cash, 0.0), 2),
            "realized_pnl": _round(ledger["realized_pnl"], 2),
            "unrealized_pnl": _round(unrealized, 2),
            "total_pnl": _round(total_pnl, 2),
            "total_return_pct": _round(total_pnl / starting * 100, 2) if starting else 0.0,
            "day_pnl": _round(day_pnl, 2),
            "day_pnl_pct": _round(day_pnl / equity * 100, 2) if equity else 0.0,
            "positions": rows,
            "as_of": self._now().isoformat(),
            "simulated": True,
            "prices_delayed": True,
            "errors": errors,
        }

    def _maybe_snapshot(
        self,
        equity: float,
        cash: float,
        positions_value: float,
        realized: float,
        unrealized: float,
    ) -> None:
        """Keep one row per session day, refreshed at most once a minute.

        Without the throttle a 5 s dashboard poll would rewrite the row twelve
        times a minute for no benefit.
        """
        now = self._now()
        today = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        existing = {row["taken_on"]: row for row in self.store.list_snapshots(limit=2)}
        previous = existing.get(today)
        if previous is not None:
            updated = datetime.fromisoformat(str(previous["updated_at"]).replace("Z", "+00:00"))
            changed = abs(float(previous["equity"]) - equity) > max(1.0, equity * 0.001)
            if (now - updated).total_seconds() < 60 and not changed:
                return
        self.store.upsert_snapshot(
            {
                "taken_on": today,
                "cash": _round(cash, 2),
                "positions_value": _round(positions_value, 2),
                "equity": _round(equity, 2),
                "realized_pnl": _round(realized, 2),
                "unrealized_pnl": _round(unrealized, 2),
            },
            now=now,
        )

    # ------------------------------------------------------------------- orders
    async def submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_account()
        try:
            symbol = validate_symbol(payload["symbol"])
        except ValueError as exc:
            raise PaperError(str(exc)) from exc
        side = payload["side"]
        order_type = payload.get("order_type") or "market"
        qty = payload.get("qty")
        notional = payload.get("notional")
        limit_price = payload.get("limit_price")
        stop_price = payload.get("stop_price")
        tif = payload.get("tif") or "day"
        take_profit = payload.get("take_profit")
        stop_loss = payload.get("stop_loss")
        client_order_id = payload.get("client_order_id")
        replay_price = payload.get("replay_price")

        if client_order_id:
            existing = self.store.get_order_by_client_id(client_order_id)
            if existing is not None:
                return existing

        try:
            info = self._ensure_usd(symbol)
        except NotTradable as exc:
            return self._rejected(
                symbol, side, order_type, qty, notional, limit_price, stop_price,
                tif, "not_tradable", str(exc),
            )

        if (qty is None) == (notional is None):
            raise PaperError("provide exactly one of qty or notional")
        if qty is not None and (not math.isfinite(qty) or qty <= 0):
            raise PaperError("qty must be positive")
        if notional is not None and (not math.isfinite(notional) or notional <= 0):
            raise PaperError("notional must be positive")
        if notional is not None and (side != "buy" or order_type != "market"):
            raise PaperError("notional orders must be market buys; use qty for everything else")
        if order_type in ("limit", "stop_limit") and not limit_price:
            raise PaperError(f"{order_type} orders need limit_price")
        if order_type in ("stop", "stop_limit") and not stop_price:
            raise PaperError(f"{order_type} orders need stop_price")
        if limit_price is not None and limit_price <= 0:
            raise PaperError("limit_price must be positive")
        if stop_price is not None and stop_price <= 0:
            raise PaperError("stop_price must be positive")
        if tif not in ("day", "gtc"):
            raise PaperError("tif must be day or gtc")
        if (take_profit or stop_loss) and side != "buy":
            raise PaperError("take profit / stop loss brackets attach to buys only")
        if take_profit is not None and take_profit <= 0:
            raise PaperError("take_profit must be positive")
        if stop_loss is not None and stop_loss <= 0:
            raise PaperError("stop_loss must be positive")
        if replay_price is not None:
            if not math.isfinite(replay_price) or replay_price <= 0:
                raise PaperError("replay_price must be positive")
            if order_type != "market":
                raise PaperError("replay orders must be market orders")
            if take_profit or stop_loss:
                raise PaperError(
                    "brackets are not supported in replay: exits would be judged "
                    "against the live quote, not the replay bar"
                )

        if replay_price is not None:
            # Replay never consults the live quote: the whole point is that the
            # fill happens at the price on the chart at the cursor.
            price = float(replay_price)
        else:
            quotes, errors = await self._quotes_for([symbol])
            quote = quotes.get(symbol)
            if quote is None:
                reason = errors.get(symbol) or "no provider could serve a quote"
                raise QuoteUnavailable(f"{symbol}: {reason}")
            price = float(quote.price)

        reference = float(limit_price or stop_price or price)
        if take_profit is not None and take_profit <= reference:
            raise PaperError(
                f"take_profit must be above the entry price ({reference:.2f})"
            )
        if stop_loss is not None and stop_loss >= reference:
            raise PaperError(
                f"stop_loss must be below the entry price ({reference:.2f})"
            )
        if notional is not None:
            qty = round(notional / price, 6)
            if qty <= 0:
                raise PaperError("notional is too small for this price")

        now = self._now()
        reserved_cash, reserved_qty = self._working_reservations()

        if side == "sell":
            held = self.store.ledger()["positions"].get(symbol, {}).get("qty", 0.0)
            available = max(0.0, held - reserved_qty.get(symbol, 0.0))
            if qty > available + 1e-9:
                return self._rejected(
                    symbol, side, order_type, qty, notional, limit_price, stop_price,
                    tif, "insufficient_position",
                    f"you hold {available:g} {symbol}; shorting is not supported",
                )
            reservation = 0.0
        else:
            estimate = qty * reference * (1 + self.slippage_bps / 10_000.0)
            available_cash = self.store.ledger()["cash"] - reserved_cash
            if estimate > available_cash + 1e-9:
                return self._rejected(
                    symbol, side, order_type, qty, notional, limit_price, stop_price,
                    tif, "insufficient_cash",
                    f"estimated cost {estimate:,.2f} USD exceeds available cash "
                    f"{available_cash:,.2f} USD",
                )
            reservation = estimate

        session_date = _session_date(info, now)
        expires_at = None
        if tif == "day" and replay_price is None:
            closing = _venue_close_after(info, now)
            expires_at = closing.isoformat() if closing else None

        order = self.store.insert_order(
            {
                "client_order_id": client_order_id,
                "symbol": symbol,
                "side": side,
                "order_type": order_type,
                "qty": qty,
                "notional": notional,
                "limit_price": limit_price,
                "stop_price": stop_price,
                "tif": tif,
                "status": "accepted",
                "session_date": session_date,
                "expires_at": expires_at,
                "reserved_cash": reservation,
                "take_profit": take_profit,
                "stop_loss": stop_loss,
            },
            now=now,
        )
        if replay_price is not None:
            # Fill outside the session gate: a replay can be walked through a
            # weekend or the middle of the night, and the price is historical.
            self.store.fill_order(
                order["id"],
                symbol=symbol,
                side=side,
                qty=float(qty),
                price=_round(float(replay_price), 6),
                fees=0.0,
                quote_source="replay",
                slippage_bps=0.0,
                now=now,
            )
            return self.store.get_order(order["id"])

        await self.reconcile()
        filled = self.store.get_order(order["id"])
        self._place_brackets(filled, self._now())
        return self.store.get_order(order["id"])

    def _place_brackets(self, order: dict[str, Any], now: datetime) -> None:
        """Attach take-profit and stop-loss exits once the entry has filled.

        Both legs are sells of the filled quantity in one OCO group, so whichever
        triggers first cancels the other. They are only created on a fill: a
        working entry has no position to protect yet.
        """
        if order.get("side") != "buy" or order.get("status") != "filled":
            return
        take_profit = order.get("take_profit")
        stop_loss = order.get("stop_loss")
        if not take_profit and not stop_loss:
            return
        if self.store.bracket_children(order["id"]):
            return
        qty = float(order.get("filled_qty") or 0.0)
        if qty <= 0:
            return
        group = new_client_id()
        common = {
            "symbol": order["symbol"],
            "side": "sell",
            "qty": qty,
            "tif": "gtc",
            "status": "accepted",
            "oco_group": group,
            "parent_id": order["id"],
            "session_date": order.get("session_date"),
        }
        if take_profit:
            self.store.insert_order(
                {**common, "order_type": "limit", "limit_price": float(take_profit)},
                now=now,
            )
        if stop_loss:
            self.store.insert_order(
                {**common, "order_type": "stop", "stop_price": float(stop_loss)},
                now=now,
            )

    def _rejected(
        self,
        symbol: str,
        side: str,
        order_type: str,
        qty: float | None,
        notional: float | None,
        limit_price: float | None,
        stop_price: float | None,
        tif: str,
        reason: str,
        message: str,
    ) -> dict[str, Any]:
        now = self._now()
        info = market_for_symbol(symbol)
        order = self.store.insert_order(
            {
                "symbol": symbol,
                "side": side,
                "order_type": order_type,
                "qty": qty,
                "notional": notional,
                "limit_price": limit_price,
                "stop_price": stop_price,
                "tif": tif,
                "status": "rejected",
                "reject_reason": f"{reason}: {message}",
                "session_date": _session_date(info, now),
            },
            now=now,
        )
        return self.store.get_order(order["id"])

    def cancel(self, order_id: int) -> dict[str, Any]:
        self._require_account()
        order = self.store.get_order(order_id)
        if order["status"] not in ("new", "accepted", "partially_filled"):
            raise PaperError(f"order {order_id} is {order['status']} and cannot be canceled")
        if not self.store.cancel(order_id, now=self._now()):
            raise PaperError(f"order {order_id} changed while cancelling; refresh")
        return self.store.get_order(order_id)

    def orders(self, *, status: str | None = None, symbol: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        self._require_account()
        return self.store.list_orders(status=status, symbol=symbol, limit=limit)

    def order(self, order_id: int) -> dict[str, Any]:
        self._require_account()
        return self.store.get_order(order_id)

    def fills(self, *, symbol: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        self._require_account()
        return self.store.list_fills(symbol=symbol, limit=limit)

    # ---------------------------------------------------------------- reconcile
    async def reconcile(self) -> int:
        """Fill or expire working orders. Inline, not a background thread.

        The rest of the app is request-driven, so filling on read keeps one
        process model instead of introducing a scheduler.
        """
        if self.store.get_account() is None:
            return 0
        orders = self.store.working_orders()
        if not orders:
            return 0

        now = self._now()
        quotes, _ = await self._quotes_for(sorted({order["symbol"] for order in orders}))
        filled = 0
        for order in orders:
            expires_at = order.get("expires_at")
            if expires_at:
                expiry = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
                if now >= expiry:
                    self.store.expire(order["id"], now=now)
                    continue
            quote = quotes.get(order["symbol"])
            if quote is None:
                continue
            info = market_for_symbol(order["symbol"])
            status = market_status_for(info, now=now)
            if status.get("status") not in TRADABLE_STATUSES:
                continue
            price = _fill_price(order, quote, self.slippage_bps)
            if price is None:
                continue
            qty = float(order["qty"] or 0.0)
            if qty <= 0:
                continue
            if self.store.fill_order(
                order["id"],
                symbol=order["symbol"],
                side=order["side"],
                qty=qty,
                price=_round(price, 6),
                fees=0.0,
                quote_source=quote.provider,
                slippage_bps=self.slippage_bps,
                now=now,
            ):
                filled += 1
                log.info(
                    "paper fill order=%s %s %s %g @ %.4f",
                    order["id"], order["side"], order["symbol"], qty, price,
                )
                self._place_brackets(self.store.get_order(order["id"]), now)
        return filled

    # -------------------------------------------------------------- performance
    async def performance(self, window: str = "all") -> dict[str, Any]:
        # Marking first means the curve always has a point for today, even before
        # the dashboard has polled `/paper/account`.
        overview = await self.overview()
        ledger = self.store.ledger()
        starting = float(ledger["account"]["starting_cash"])
        snapshots = self.store.list_snapshots(limit=2000)
        points: list[dict[str, Any]] = [
            {
                "date": row["taken_on"],
                "equity": _round(row["equity"], 2),
                "cash": _round(row["cash"], 2),
                "positions_value": _round(row["positions_value"], 2),
                "return_pct": _round((float(row["equity"]) - starting) / starting * 100, 2)
                if starting
                else 0.0,
            }
            for row in snapshots
        ]

        days = {"1m": 31, "3m": 92, "1y": 366}.get(window)
        if days and points:
            cutoff = (self._now().date() - timedelta(days=days)).isoformat()
            points = [point for point in points if point["date"] >= cutoff]

        # The stored snapshot is throttled, so the last point must be today's
        # live mark or the curve would disagree with the account header.
        today = self._now().astimezone(ZoneInfo("America/New_York")).date().isoformat()
        live = {
            "date": today,
            "equity": overview["equity"],
            "cash": overview["cash"],
            "positions_value": overview["positions_value"],
            "return_pct": overview["total_return_pct"],
        }
        if points and points[-1]["date"] == today:
            points[-1] = live
        else:
            points.append(live)
        all_points = points
        equity = overview["equity"]

        trades = self.store.closed_trades()
        wins = [trade for trade in trades if trade["realized"] > 0]
        losses = [trade for trade in trades if trade["realized"] < 0]
        gross_win = sum(trade["realized"] for trade in wins)
        gross_loss = abs(sum(trade["realized"] for trade in losses))

        peak = None
        max_drawdown = 0.0
        for point in points:
            peak = point["equity"] if peak is None else max(peak, point["equity"])
            if peak:
                drawdown = (peak - point["equity"]) / peak * 100
                max_drawdown = max(max_drawdown, drawdown)

        return {
            "range": window,
            "points": points,
            "stats": {
                "closed_trades": len(trades),
                "wins": len(wins),
                "losses": len(losses),
                "win_rate": _round(len(wins) / len(trades) * 100, 2) if trades else None,
                "avg_win": _round(gross_win / len(wins), 2) if wins else 0.0,
                "avg_loss": _round(-gross_loss / len(losses), 2) if losses else 0.0,
                "profit_factor": _round(gross_win / gross_loss, 2) if gross_loss else None,
                "realized_pnl": _round(sum(trade["realized"] for trade in trades), 2),
                "best_trade": _round(max((t["realized"] for t in trades), default=0.0), 2),
                "worst_trade": _round(min((t["realized"] for t in trades), default=0.0), 2),
                "max_drawdown_pct": _round(max_drawdown, 2),
                "starting_cash": _round(starting, 2),
                "equity": equity,
                "total_return_pct": _round((equity - starting) / starting * 100, 2)
                if starting
                else 0.0,
                "enough_history": len(trades) >= 10,
            },
            "recent_trades": [
                {**trade, "realized": _round(trade["realized"], 2)}
                for trade in reversed(trades[-20:])
            ],
        }
