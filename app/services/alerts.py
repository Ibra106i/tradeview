"""Server-side price-alert evaluation.

Alerts used to be a browser feature: ``localStorage`` plus a check on every
quote refresh. That cannot back an MCP tool, because an agent creating a level
at 02:00 would get nothing with the tab closed.

This service runs inside the server. Each pass reads the active alerts, asks the
existing quote cache for one batch (no extra upstream calls when the UI is also
polling), compares the fresh price with the previous sample, and records fires
in ``alert_events``. Delivery stays in-app: events are marked ``delivered:
false`` because there is no email / push / webhook channel, and the API says so
rather than pretending.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from app.models import Timeframe, utc_now
from app.services.alert_delivery import mask_text_urls, mask_webhook_target
from app.services.expr import ExprError, evaluate_condition
from app.services.quotes import QuoteService
from app.storage.alerts import AlertStore

log = logging.getLogger(__name__)

CONDITIONS = ("cross", "cross_up", "cross_down", "greater", "less")
EXPRESSION_KINDS = ("indicator", "expression")

# How much history an expression alert may pull. Bounded so one 1m alert does
# not ask the provider for a month of bars; the cache makes repeats cheap.
_EXPR_SPANS: dict[Timeframe, timedelta] = {
    Timeframe.M1: timedelta(days=5),
    Timeframe.M5: timedelta(days=20),
    Timeframe.M15: timedelta(days=30),
    Timeframe.M30: timedelta(days=45),
    Timeframe.H1: timedelta(days=90),
    Timeframe.D1: timedelta(days=420),
}


def parse_expiration(value: str | None) -> str | None:
    """Normalise an ISO date or datetime to a UTC ISO timestamp.

    A date-only value means "the end of that day" (23:59:59 UTC), which is what
    a user picking an expiry date expects.
    """
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("expiration must be an ISO date or datetime") from exc
    if parsed.tzinfo is None:
        # Date-only input arrives as midnight; treat the whole day as valid.
        if len(str(value).strip()) <= 10:
            parsed = parsed.replace(hour=23, minute=59, second=59)
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _expired(alert: dict[str, Any], now: datetime) -> bool:
    raw = alert.get("expires_at")
    if not raw:
        return False
    try:
        when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when <= now


def should_fire(
    condition: str, threshold: float, previous: float | None, current: float
) -> bool:
    """Edge-triggered comparison.

    ``previous is None`` is the first sample after creation: level conditions
    (greater/less) fire if already true, crossings never fire because nothing
    has crossed yet.
    """
    if condition == "cross":
        if previous is None:
            return False
        return (previous <= threshold < current) or (previous >= threshold > current)
    if condition == "cross_up":
        return previous is not None and previous <= threshold < current
    if condition == "cross_down":
        return previous is not None and previous >= threshold > current
    if condition == "greater":
        return current > threshold and (previous is None or previous <= threshold)
    if condition == "less":
        return current < threshold and (previous is None or previous >= threshold)
    return False


class AlertService:
    def __init__(
        self,
        store: AlertStore,
        quotes: QuoteService,
        *,
        history: Any | None = None,
        delivery: Any | None = None,
        clock: Callable[[], datetime] = utc_now,
        recheck_seconds: float = 0.0,
    ):
        self.store = store
        self.quotes = quotes
        self.history = history
        self.delivery = delivery
        self._clock = clock
        self._lock = asyncio.Lock()
        # Expression alerts are bar-driven; this stops a 15 s poll from reading
        # parquet once per poll per symbol. The app sets it to ~60 s.
        self._recheck_seconds = max(0.0, float(recheck_seconds))
        self._scan_at: dict[tuple[str, str], datetime] = {}

    async def evaluate(self) -> list[dict[str, Any]]:
        """Check every active alert once and return the events that fired.

        Pending email/webhook deliveries are attempted on the same pass, even
        when no alert fired this time, so a retry does not wait for a new fire.
        """
        async with self._lock:
            fired: list[dict[str, Any]] = []
            alerts = self.store.active()
            if alerts:
                now = self._clock()
                live: list[dict[str, Any]] = []
                expired: list[int] = []
                for alert in alerts:
                    if _expired(alert, now):
                        expired.append(int(alert["id"]))
                    else:
                        live.append(alert)
                if expired:
                    self.store.set_active(expired, False)
                if live:
                    price_alerts = [a for a in live if _is_price_alert(a)]
                    expression_alerts = [a for a in live if not _is_price_alert(a)]
                    fired = await self._evaluate_prices(price_alerts)
                    fired.extend(await self._evaluate_expressions(expression_alerts, now))

            if self.delivery is not None:
                await self.delivery.process_pending()
                for item in fired:
                    event_id = item.get("event_id")
                    if event_id:
                        rows = self.store.event_deliveries(int(event_id))
                        item["delivered"] = bool(rows) and all(
                            row.get("status") == "delivered" for row in rows
                        )
                        item["deliveries"] = [
                            {
                                "channel": row.get("channel"),
                                "status": row.get("status"),
                                "target": (
                                    mask_webhook_target(row.get("target"))
                                    if row.get("channel") == "webhook"
                                    else row.get("target")
                                ),
                                "attempts": row.get("attempts"),
                                "last_error": mask_text_urls(row.get("last_error")),
                            }
                            for row in rows
                        ]

            if fired:
                log.info(
                    "alerts fired: %s", ", ".join(str(item["alert_id"]) for item in fired)
                )
            return fired

    async def _evaluate_prices(self, alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not alerts:
            return []
        symbols = list(dict.fromkeys(alert["symbol"] for alert in alerts))
        try:
            quotes, _errors, _as_of = await self.quotes.get_quotes(symbols)
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            log.warning("alert evaluation could not fetch quotes: %s", exc)
            return []

        fired: list[dict[str, Any]] = []
        for alert in alerts:
            quote = quotes.get(alert["symbol"])
            if quote is None or quote.price is None:
                continue
            price = float(quote.price)
            previous = alert.get("last_price")
            previous = None if previous is None else float(previous)
            alert_id = int(alert["id"])
            if should_fire(
                str(alert["condition"]), float(alert["price"]), previous, price
            ):
                updated = self.store.record_fire(
                    alert_id,
                    price,
                    deactivate=bool(alert.get("auto_deactivate")),
                )
                fired.append(
                    {
                        "alert_id": alert_id,
                        "symbol": alert["symbol"],
                        "kind": alert.get("kind") or "price",
                        "condition": alert["condition"],
                        "expression": alert.get("expression"),
                        "threshold": float(alert["price"]),
                        "price": price,
                        "fired_at": updated.get("fired_at"),
                        "name": alert.get("name"),
                        "message": alert.get("message"),
                        "channels": updated.get("channels") or ["in_app"],
                        "delivered": bool(updated.get("delivered")),
                        "event_id": updated.get("event_id"),
                        "auto_deactivated": bool(updated.get("auto_deactivate"))
                        and not bool(updated.get("active")),
                    }
                )
            else:
                self.store.set_last_price(alert_id, price)
        return fired

    async def _evaluate_expressions(
        self, alerts: list[dict[str, Any]], now: datetime
    ) -> list[dict[str, Any]]:
        if not alerts or self.history is None:
            return []
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for alert in alerts:
            if not alert.get("expression"):
                continue
            key = (str(alert["symbol"]), str(alert.get("resolution") or "1m"))
            groups.setdefault(key, []).append(alert)

        fired: list[dict[str, Any]] = []
        for (symbol, resolution), group in groups.items():
            if self._throttled(symbol, resolution, now, group):
                continue
            self._scan_at[(symbol, resolution)] = now
            try:
                timeframe = Timeframe(resolution)
            except ValueError:
                log.warning("alert %s has unknown resolution %r", group[0]["id"], resolution)
                continue
            try:
                candles = await self._candles(symbol, timeframe, now)
            except Exception as exc:  # noqa: BLE001 - a fetch failure is one pass
                log.warning("alert history for %s %s failed: %s", symbol, resolution, exc)
                continue
            if not candles:
                continue
            for alert in group:
                try:
                    result = evaluate_condition(str(alert["expression"]), candles)
                except ExprError as exc:
                    log.warning(
                        "alert %s has an invalid expression: %s", alert["id"], exc
                    )
                    continue
                bar_key = result.bar_ts.isoformat() if result.bar_ts else None
                if bar_key and alert.get("last_bar_at") and bar_key <= alert["last_bar_at"]:
                    continue  # this bar was already judged
                alert_id = int(alert["id"])
                if bar_key:
                    self.store.set_last_bar(alert_id, bar_key)
                if not result.fires:
                    continue
                if _cooldown_remaining(alert, now) > 0:
                    continue
                price = float(result.close or 0.0)
                updated = self.store.record_fire(
                    alert_id,
                    price,
                    deactivate=bool(alert.get("auto_deactivate")),
                )
                fired.append(
                    {
                        "alert_id": alert_id,
                        "symbol": alert["symbol"],
                        "kind": alert.get("kind") or "expression",
                        "condition": "expression",
                        "expression": alert["expression"],
                        "threshold": None,
                        "value": result.value,
                        "price": price,
                        "fired_at": updated.get("fired_at"),
                        "bar_at": bar_key,
                        "name": alert.get("name"),
                        "message": alert.get("message"),
                        "channels": updated.get("channels") or ["in_app"],
                        "delivered": bool(updated.get("delivered")),
                        "event_id": updated.get("event_id"),
                        "auto_deactivated": bool(updated.get("auto_deactivate"))
                        and not bool(updated.get("active")),
                    }
                )
        return fired

    def _throttled(
        self, symbol: str, resolution: str, now: datetime, group: list[dict[str, Any]]
    ) -> bool:
        if self._recheck_seconds <= 0:
            return False
        # An alert that has never been judged is evaluated immediately: a new
        # alert should not wait a whole minute for its first answer.
        if any(not alert.get("last_bar_at") for alert in group):
            return False
        last = self._scan_at.get((symbol, resolution))
        if last is None:
            return False
        return (now - last).total_seconds() < self._recheck_seconds

    async def _candles(
        self, symbol: str, timeframe: Timeframe, now: datetime
    ) -> list[Any]:
        span = _EXPR_SPANS.get(timeframe, timedelta(days=30))
        result = await self.history.get_history(
            symbol, timeframe, now - span, now, adjusted=True
        )
        return completed_bars(result.candles, timeframe, now)


async def alert_loop(service: AlertService, interval_seconds: float) -> None:
    """Background evaluator started by the app lifespan."""
    interval = max(3.0, float(interval_seconds))
    while True:
        try:
            await service.evaluate()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never let one bad pass kill the loop
            log.exception("alert evaluation pass failed")
        await asyncio.sleep(interval)


def _is_price_alert(alert: dict[str, Any]) -> bool:
    kind = alert.get("kind") or "price"
    return kind not in EXPRESSION_KINDS and bool(alert.get("price"))


def completed_bars(candles: list[Any], timeframe: Timeframe, now: datetime) -> list[Any]:
    """Drop the bar that is still forming.

    Intraday bars close after their duration. A daily bar is only treated as
    closed once the UTC date has rolled over, so the alert never judges a
    session that is still trading (the data feed is delayed but not frozen).
    """
    if not timeframe.is_intraday:
        return [candle for candle in candles if candle.ts.date() < now.date()]
    return [candle for candle in candles if candle.ts + timeframe.duration <= now]


def _cooldown_remaining(alert: dict[str, Any], now: datetime) -> float:
    cooldown = int(alert.get("cooldown_seconds") or 0)
    if cooldown <= 0:
        return 0.0
    raw = alert.get("last_fired_at")
    if not raw:
        return 0.0
    try:
        when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return cooldown - (now - when).total_seconds()


def expression_lookback(timeframe: Timeframe) -> timedelta:
    """Bounded history window for one expression alert."""
    return _EXPR_SPANS.get(timeframe, timedelta(days=30))


__all__ = [
    "CONDITIONS",
    "EXPRESSION_KINDS",
    "AlertService",
    "alert_loop",
    "completed_bars",
    "expression_lookback",
    "parse_expiration",
    "should_fire",
]
