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
from datetime import datetime, timezone
from typing import Any, Callable

from app.models import utc_now
from app.services.quotes import QuoteService
from app.storage.alerts import AlertStore

log = logging.getLogger(__name__)

CONDITIONS = ("cross", "cross_up", "cross_down", "greater", "less")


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
        clock: Callable[[], datetime] = utc_now,
    ):
        self.store = store
        self.quotes = quotes
        self._clock = clock
        self._lock = asyncio.Lock()

    async def evaluate(self) -> list[dict[str, Any]]:
        """Check every active alert once and return the events that fired."""
        async with self._lock:
            alerts = self.store.active()
            if not alerts:
                return []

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
            if not live:
                return []

            symbols = list(dict.fromkeys(alert["symbol"] for alert in live))
            try:
                quotes, _errors, _as_of = await self.quotes.get_quotes(symbols)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                log.warning("alert evaluation could not fetch quotes: %s", exc)
                return []

            fired: list[dict[str, Any]] = []
            for alert in live:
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
                            "condition": alert["condition"],
                            "threshold": float(alert["price"]),
                            "price": price,
                            "fired_at": updated.get("fired_at"),
                            "name": alert.get("name"),
                            "message": alert.get("message"),
                            "delivered": False,
                            "auto_deactivated": bool(updated.get("auto_deactivate"))
                            and not bool(updated.get("active")),
                        }
                    )
                else:
                    self.store.set_last_price(alert_id, price)
            if fired:
                log.info("alerts fired: %s", ", ".join(str(item["alert_id"]) for item in fired))
            return fired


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


__all__ = [
    "CONDITIONS",
    "AlertService",
    "alert_loop",
    "parse_expiration",
    "should_fire",
]
