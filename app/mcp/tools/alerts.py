"""Alert tools backed by the server-side ``/alerts`` API.

Alerts are evaluated by the server, so a creation at 02:00 still fires with no
browser tab open. Delivery is in-app only: no email, push or webhook exists, and
every payload says so with ``delivered: false``.
"""

from __future__ import annotations

from typing import Any

from app.mcp.format import header, markdown_table, sanitize_text
from app.mcp.registry import ToolRegistry
from app.mcp.schemas import Outcome, ToolFailure
from app.mcp.symbols import SymbolNotFound, tv_symbol

CONDITIONS = ("cross", "cross_up", "cross_down", "greater", "less")
RESOLUTIONS = ("1m", "5m", "15m", "30m", "1h", "1d")


def _condition(value: str) -> str:
    chosen = str(value or "").strip().lower()
    if chosen not in CONDITIONS:
        raise ToolFailure(
            "invalid_argument",
            f"condition must be one of {', '.join(CONDITIONS)}",
        )
    return chosen


def _alert_payload(ctx, row: dict[str, Any]) -> dict[str, Any]:
    symbol = str(row.get("symbol") or "")
    return {
        "alert_id": row.get("id"),
        "id": row.get("id"),
        "symbol": symbol,
        "tv_symbol": tv_symbol(symbol, directory=ctx.directory) if symbol else None,
        "price": row.get("price"),
        "condition": row.get("condition"),
        "resolution": row.get("resolution"),
        "name": sanitize_text(row.get("name"), 120) or None,
        "message": sanitize_text(row.get("message"), 500) or None,
        "active": bool(row.get("active")),
        "auto_deactivate": bool(row.get("auto_deactivate")),
        "expiration": row.get("expires_at"),
        "expires_at": row.get("expires_at"),
        "created_at": row.get("created_at"),
        "fired_at": row.get("fired_at"),
        "fire_count": row.get("fire_count"),
        "last_price": row.get("last_price"),
        "delivered": False,
        "delivery": "in_app",
    }


def _resolve(ctx, symbol: str) -> tuple[str, dict[str, Any]]:
    try:
        resolved = ctx.resolve(symbol)
    except SymbolNotFound as exc:
        raise ToolFailure(
            "symbol_not_found", str(exc), details={"suggestions": exc.suggestions}
        ) from exc
    return resolved.symbol, resolved.fields()


def _markdown(rows: list[dict[str, Any]], *, title: str, note: str | None = None) -> str:
    lines = [header(title, "Evaluated by the server; delivery is in-app only.")]
    if rows:
        lines.append(
            markdown_table(
                ["id", "symbol", "condition", "price", "active", "fired", "note"],
                [
                    (
                        row.get("alert_id"),
                        row.get("symbol"),
                        row.get("condition"),
                        row.get("price"),
                        row.get("active"),
                        row.get("fired_at"),
                        row.get("name") or row.get("message"),
                    )
                    for row in rows
                ],
            )
        )
    else:
        lines.append("\nNo alerts match.")
    if note:
        lines.append(f"\n_{note}_")
    return "\n".join(lines)


def _single_markdown(row: dict[str, Any], *, title: str) -> str:
    lines = [header(title, "Evaluated by the server; delivery is in-app only.")]
    lines.append(
        markdown_table(
            ["field", "value"],
            [
                ("id", row.get("alert_id")),
                ("symbol", row.get("symbol")),
                ("condition", row.get("condition")),
                ("price", row.get("price")),
                ("resolution", row.get("resolution")),
                ("active", row.get("active")),
                ("auto deactivate", row.get("auto_deactivate")),
                ("expiration", row.get("expiration")),
                ("fired at", row.get("fired_at")),
                ("fire count", row.get("fire_count")),
                ("last price", row.get("last_price")),
                ("name", row.get("name")),
                ("message", row.get("message")),
            ],
        )
    )
    lines.append("\n_No email, push or webhook is sent; check the alerts page or alerts log._")
    return "\n".join(lines)


async def create_alert(
    symbol: str,
    price: float,
    condition: str = "cross",
    name: str | None = None,
    message: str | None = None,
    resolution: str = "1m",
    expiration: str | None = None,
    auto_deactivate: bool = True,
) -> Outcome:
    """Create a server-side price alert on a symbol and level."""
    ctx = REGISTRY.context
    canonical, symbol_fields = _resolve(ctx, symbol)
    chosen_condition = _condition(condition)
    chosen_resolution = str(resolution or "1m").lower()
    if chosen_resolution not in RESOLUTIONS:
        raise ToolFailure("invalid_argument", f"resolution must be one of {', '.join(RESOLUTIONS)}")
    try:
        price_value = float(price)
    except (TypeError, ValueError) as exc:
        raise ToolFailure("invalid_argument", "price must be a number") from exc
    if price_value <= 0:
        raise ToolFailure("invalid_argument", "price must be greater than zero")
    body: dict[str, Any] = {
        "symbol": canonical,
        "price": price_value,
        "condition": chosen_condition,
        "resolution": chosen_resolution,
        "auto_deactivate": bool(auto_deactivate),
    }
    if name:
        body["name"] = sanitize_text(name, 120)
    if message:
        body["message"] = sanitize_text(message, 500)
    if expiration:
        body["expiration"] = sanitize_text(expiration, 40)
    row = _alert_payload(ctx, await ctx.client.post("/alerts", body))
    structured = {**symbol_fields, **row, "created": True}
    return Outcome(structured, _single_markdown(row, title=f"Created alert · {canonical}"))


async def update_alert(
    alert_id: int,
    name: str | None = None,
    message: str | None = None,
    expiration: str | None = None,
    resolution: str | None = None,
    auto_deactivate: bool | None = None,
) -> Outcome:
    """Change an alert's name, message, expiration, resolution or auto-deactivate flag."""
    ctx = REGISTRY.context
    body: dict[str, Any] = {}
    if name is not None:
        body["name"] = sanitize_text(name, 120)
    if message is not None:
        body["message"] = sanitize_text(message, 500)
    if expiration is not None:
        body["expiration"] = sanitize_text(expiration, 40)
    if resolution is not None:
        chosen_resolution = str(resolution).lower()
        if chosen_resolution not in RESOLUTIONS:
            raise ToolFailure("invalid_argument", f"resolution must be one of {', '.join(RESOLUTIONS)}")
        body["resolution"] = chosen_resolution
    if auto_deactivate is not None:
        body["auto_deactivate"] = bool(auto_deactivate)
    if not body:
        raise ToolFailure(
            "invalid_argument",
            "provide at least one of name, message, expiration, resolution or auto_deactivate",
        )
    row = _alert_payload(ctx, await ctx.client.patch(f"/alerts/{int(alert_id)}", body))
    structured = {**row, "updated": True}
    return Outcome(structured, _single_markdown(row, title=f"Updated alert {alert_id}"))


async def delete_alert(alert_ids: list[int]) -> Outcome:
    """Delete one or more alerts. Destructive: confirm with the user first."""
    ctx = REGISTRY.context
    ids = _alert_ids(alert_ids)
    payload = await ctx.client.delete("/alerts", {"alert_ids": ids})
    structured = {
        "deleted": payload.get("deleted", 0),
        "alert_ids": ids,
        "delivery": "in_app",
    }
    return Outcome(
        structured,
        f"Deleted {structured['deleted']} of {len(ids)} alert(s): {', '.join(map(str, ids))}.",
    )


async def stop_alerts(alert_ids: list[int]) -> Outcome:
    """Deactivate alerts without deleting them."""
    ctx = REGISTRY.context
    ids = _alert_ids(alert_ids)
    payload = await ctx.client.post("/alerts/stop", {"alert_ids": ids})
    rows = [_alert_payload(ctx, row) for row in payload.get("alerts") or []]
    structured = {
        "updated": payload.get("updated", 0),
        "alert_ids": ids,
        "alerts": rows,
        "active": False,
        "delivery": "in_app",
    }
    return Outcome(structured, _markdown(rows, title="Stopped alerts"))


async def restart_alerts(alert_ids: list[int]) -> Outcome:
    """Reactivate alerts, keeping their original levels."""
    ctx = REGISTRY.context
    ids = _alert_ids(alert_ids)
    payload = await ctx.client.post("/alerts/restart", {"alert_ids": ids})
    rows = [_alert_payload(ctx, row) for row in payload.get("alerts") or []]
    structured = {
        "updated": payload.get("updated", 0),
        "alert_ids": ids,
        "alerts": rows,
        "active": True,
        "delivery": "in_app",
    }
    return Outcome(structured, _markdown(rows, title="Restarted alerts"))


async def list_alerts(symbol: str | None = None, active: bool | None = None) -> Outcome:
    """List alerts, optionally filtered by symbol or active state."""
    ctx = REGISTRY.context
    params: dict[str, Any] = {}
    symbol_fields: dict[str, Any] = {}
    if symbol:
        canonical, symbol_fields = _resolve(ctx, symbol)
        params["symbol"] = canonical
    if active is not None:
        params["active"] = bool(active)
    payload = await ctx.client.get("/alerts", **params)
    rows = [_alert_payload(ctx, row) for row in payload.get("alerts") or []]
    structured = {
        **symbol_fields,
        "count": len(rows),
        "alerts": rows,
        "delivery": payload.get("delivery", "in_app"),
        "as_of": payload.get("as_of"),
    }
    return Outcome(structured, _markdown(rows, title="Alerts"))


async def get_alerts(alert_ids: list[int]) -> Outcome:
    """Return specific alerts by id."""
    ctx = REGISTRY.context
    ids = _alert_ids(alert_ids)
    payload = await ctx.client.get("/alerts", ids=",".join(str(item) for item in ids))
    rows = [_alert_payload(ctx, row) for row in payload.get("alerts") or []]
    found = {int(row["alert_id"]) for row in rows}
    missing = [item for item in ids if item not in found]
    structured = {
        "count": len(rows),
        "alerts": rows,
        "missing_alert_ids": missing,
        "delivery": payload.get("delivery", "in_app"),
        "as_of": payload.get("as_of"),
    }
    markdown = _markdown(rows, title="Alerts")
    if missing:
        markdown += f"\n\n_Not found: {', '.join(map(str, missing))}_"
    return Outcome(structured, markdown)


async def get_alerts_log(days: int = 7, symbol: str | None = None, limit: int = 100) -> Outcome:
    """Return recent alert firings, newest first."""
    ctx = REGISTRY.context
    if days < 1 or days > 90:
        raise ToolFailure("invalid_argument", "days must be between 1 and 90")
    symbol_fields: dict[str, Any] = {}
    canonical = None
    if symbol:
        canonical, symbol_fields = _resolve(ctx, symbol)
    payload = await ctx.client.get(
        "/alerts/log",
        days=int(days),
        symbol=canonical,
        limit=max(1, min(int(limit or 100), 1000)),
    )
    events = payload.get("events") or []
    structured = {
        **symbol_fields,
        "count": len(events),
        "days": payload.get("days", days),
        "events": events,
        "delivery": payload.get("delivery", "in_app"),
        "as_of": payload.get("as_of"),
    }
    lines = [header("Alert log", "In-app delivery only; no external notification was sent.")]
    if events:
        lines.append(
            markdown_table(
                ["fired at", "symbol", "condition", "threshold", "price", "delivered"],
                [
                    (
                        row.get("fired_at"),
                        row.get("symbol"),
                        row.get("condition"),
                        row.get("threshold"),
                        row.get("price"),
                        bool(row.get("delivered")),
                    )
                    for row in events
                ],
                max_rows=60,
            )
        )
    else:
        lines.append("\nNo alert events in this window.")
    return Outcome(structured, "\n".join(lines))


def _alert_ids(values: list[int] | None) -> list[int]:
    if not values:
        raise ToolFailure("invalid_argument", "alert_ids must contain at least one id")
    try:
        ids = [int(value) for value in values]
    except (TypeError, ValueError) as exc:
        raise ToolFailure("invalid_argument", "alert_ids must be integers") from exc
    if any(value <= 0 for value in ids):
        raise ToolFailure("invalid_argument", "alert_ids must be positive")
    if len(ids) > 500:
        raise ToolFailure("invalid_argument", "at most 500 alert ids per call")
    return ids


REGISTRY: ToolRegistry


def register(registry: ToolRegistry) -> None:
    global REGISTRY
    REGISTRY = registry
    registry.add(
        create_alert,
        description=(
            "Create a server-side price alert. Conditions: cross, cross_up, "
            "cross_down, greater, less. Delivery is in-app only."
        ),
        read_only=False,
        write=True,
    )
    registry.add(
        update_alert,
        description="Change an alert's name, message, expiration, resolution or auto-deactivate flag.",
        read_only=False,
        write=True,
    )
    registry.add(
        delete_alert,
        description="Delete alerts by id. Destructive: confirm with the user first.",
        read_only=False,
        destructive=True,
        write=True,
    )
    registry.add(
        stop_alerts,
        description="Deactivate alerts without deleting them.",
        read_only=False,
        write=True,
    )
    registry.add(
        restart_alerts,
        description="Reactivate alerts at their original levels.",
        read_only=False,
        write=True,
    )
    registry.add(list_alerts, description="List alerts, optionally filtered by symbol or active state.")
    registry.add(get_alerts, description="Return specific alerts by id.")
    registry.add(get_alerts_log, description="Return recent alert firings, newest first.")


__all__ = [
    "create_alert",
    "delete_alert",
    "get_alerts",
    "get_alerts_log",
    "list_alerts",
    "register",
    "restart_alerts",
    "stop_alerts",
    "update_alert",
]
