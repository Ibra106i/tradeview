"""Paper-trading tools. Simulation only; no broker credentials are ever read."""

from __future__ import annotations

from typing import Any

from app.mcp.format import (
    DATA_NOTICE,
    header,
    markdown_table,
    sanitize_text,
    simulated_notice,
)
from app.mcp.registry import ToolRegistry
from app.mcp.schemas import Outcome, ToolFailure


def _money(value: Any) -> str:
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return "—"


async def get_paper_account() -> Outcome:
    """Return the simulated account overview, positions and equity."""
    ctx = REGISTRY.context
    payload = await ctx.client.get("/paper/account")
    structured = {**payload, "simulated": True, "prices_delayed": True, "data_notice": DATA_NOTICE}
    lines = [
        header("Paper account", simulated_notice()),
        markdown_table(
            ["field", "value"],
            [
                ("equity", _money(payload.get("equity"))),
                ("cash", _money(payload.get("cash"))),
                ("positions value", _money(payload.get("positions_value"))),
                ("realized P&L", _money(payload.get("realized_pnl"))),
                ("unrealized P&L", _money(payload.get("unrealized_pnl"))),
                ("base currency", payload.get("base_currency")),
                ("as of", payload.get("as_of")),
            ],
        ),
    ]
    positions = payload.get("positions") or []
    if positions:
        lines.append("\n### Positions")
        lines.append(
            markdown_table(
                ["symbol", "qty", "avg cost", "price", "market value", "unrealized"],
                [
                    (
                        row.get("symbol"),
                        row.get("qty"),
                        row.get("avg_price"),
                        row.get("price"),
                        row.get("market_value"),
                        row.get("unrealized_pnl"),
                    )
                    for row in positions
                ],
            )
        )
    return Outcome(structured, "\n".join(lines))


async def get_paper_orders(
    status: str | None = None, symbol: str | None = None, limit: int = 50
) -> Outcome:
    """List simulated orders, newest first."""
    ctx = REGISTRY.context
    canonical = ctx.resolve(symbol).symbol if symbol else None
    payload = await ctx.client.get(
        "/paper/orders",
        status=status,
        symbol=canonical,
        limit=max(1, min(int(limit or 50), 500)),
    )
    rows = payload.get("orders") or []
    structured = {
        "count": len(rows),
        "orders": rows,
        "simulated": True,
        "prices_delayed": True,
    }
    lines = [header("Paper orders", simulated_notice())]
    if rows:
        lines.append(
            markdown_table(
                ["id", "symbol", "side", "type", "qty", "status", "filled", "avg fill"],
                [
                    (
                        row.get("id"),
                        row.get("symbol"),
                        row.get("side"),
                        row.get("order_type"),
                        row.get("qty"),
                        row.get("status"),
                        row.get("filled_qty"),
                        row.get("avg_fill_price"),
                    )
                    for row in rows
                ],
                max_rows=60,
            )
        )
    else:
        lines.append("\nNo orders match.")
    return Outcome(structured, "\n".join(lines))


async def get_paper_fills(symbol: str | None = None, limit: int = 50) -> Outcome:
    """List simulated fills."""
    ctx = REGISTRY.context
    canonical = ctx.resolve(symbol).symbol if symbol else None
    payload = await ctx.client.get(
        "/paper/fills", symbol=canonical, limit=max(1, min(int(limit or 50), 500))
    )
    rows = payload.get("fills") or []
    structured = {"count": len(rows), "fills": rows, "simulated": True, "prices_delayed": True}
    lines = [header("Paper fills", simulated_notice())]
    if rows:
        lines.append(
            markdown_table(
                ["time", "symbol", "side", "qty", "price", "order id"],
                [
                    (
                        row.get("filled_at"),
                        row.get("symbol"),
                        row.get("side"),
                        row.get("qty"),
                        row.get("price"),
                        row.get("order_id"),
                    )
                    for row in rows
                ],
                max_rows=60,
            )
        )
    else:
        lines.append("\nNo fills yet.")
    return Outcome(structured, "\n".join(lines))


async def get_paper_performance(window: str = "all") -> Outcome:
    """Return equity performance for 1m, 3m, 1y or all."""
    ctx = REGISTRY.context
    chosen = str(window or "all").lower()
    if chosen not in ("1m", "3m", "1y", "all"):
        raise ToolFailure("invalid_argument", "window must be 1m, 3m, 1y or all")
    payload = await ctx.client.get("/paper/performance", window=chosen)
    structured = {**payload, "window": chosen, "simulated": True, "prices_delayed": True}
    lines = [header(f"Paper performance · {chosen}", simulated_notice())]
    lines.append(markdown_table(["metric", "value"], [(key, value) for key, value in payload.items() if not isinstance(value, (list, dict))]))
    curve = payload.get("curve") or payload.get("equity_curve") or []
    if curve:
        lines.append(f"\n{len(curve)} snapshot(s) in the curve; full series is in structuredContent.")
    return Outcome(structured, "\n".join(lines))


async def _estimate_notional(ctx, body: dict[str, Any]) -> float | None:
    if body.get("notional") is not None:
        return float(body["notional"])
    qty = body.get("qty")
    if qty is None:
        return None
    price = body.get("limit_price") or body.get("stop_price")
    if price is None:
        try:
            quote = await ctx.quote(body["symbol"])
            price = quote.get("price")
        except Exception:  # noqa: BLE001 - the engine will report the real failure
            return None
    try:
        return float(qty) * float(price)
    except (TypeError, ValueError):
        return None


async def place_paper_order(
    symbol: str,
    side: str,
    order_type: str = "market",
    qty: float | None = None,
    notional: float | None = None,
    limit_price: float | None = None,
    stop_price: float | None = None,
    tif: str = "day",
    take_profit: float | None = None,
    stop_loss: float | None = None,
    client_order_id: str | None = None,
) -> Outcome:
    """Place a simulated order, capped by the adapter's per-order notional limit."""
    ctx = REGISTRY.context
    resolved = ctx.resolve(symbol)
    body: dict[str, Any] = {
        "symbol": resolved.symbol,
        "side": str(side or "").lower(),
        "order_type": str(order_type or "market").lower(),
        "tif": str(tif or "day").lower(),
    }
    for key, value in (
        ("qty", qty),
        ("notional", notional),
        ("limit_price", limit_price),
        ("stop_price", stop_price),
        ("take_profit", take_profit),
        ("stop_loss", stop_loss),
        ("client_order_id", client_order_id),
    ):
        if value is not None:
            body[key] = value
    if body["side"] not in ("buy", "sell"):
        raise ToolFailure("invalid_argument", "side must be buy or sell")
    if body["order_type"] not in ("market", "limit", "stop", "stop_limit"):
        raise ToolFailure("invalid_argument", "order_type must be market, limit, stop or stop_limit")
    if (qty is None) == (notional is None):
        raise ToolFailure("invalid_argument", "provide exactly one of qty or notional")

    estimate = await _estimate_notional(ctx, body)
    if estimate is not None and estimate > ctx.config.max_notional:
        raise ToolFailure(
            "notional_cap",
            f"estimated order value {estimate:,.2f} USD exceeds the "
            f"{ctx.config.max_notional:,.2f} USD cap",
            hint="Set TRADEVIEW_MCP_MAX_NOTIONAL to change the ceiling.",
        )

    order = await ctx.client.post("/paper/orders", body)
    structured = {
        "order": order,
        "simulated": True,
        "prices_delayed": True,
        "notional": estimate,
        "notional_cap": ctx.config.max_notional,
        "data_notice": DATA_NOTICE,
    }
    lines = [
        header(f"Paper order · {order.get('status', 'submitted')}", simulated_notice()),
        markdown_table(
            ["field", "value"],
            [
                ("id", order.get("id")),
                ("symbol", order.get("symbol")),
                ("side", order.get("side")),
                ("type", order.get("order_type")),
                ("qty", order.get("qty")),
                ("status", order.get("status")),
                ("filled qty", order.get("filled_qty")),
                ("avg fill", order.get("avg_fill_price")),
                ("reject reason", order.get("reject_reason")),
            ],
        ),
    ]
    if estimate is not None:
        lines.append(f"\nEstimated notional: **{estimate:,.2f} USD** (cap {ctx.config.max_notional:,.2f}).")
    return Outcome(structured, "\n".join(lines))


async def cancel_paper_order(order_id: int) -> Outcome:
    """Cancel a working simulated order."""
    ctx = REGISTRY.context
    order = await ctx.client.delete(f"/paper/orders/{int(order_id)}")
    structured = {"order": order, "cancelled": True, "simulated": True}
    return Outcome(structured, f"Cancelled paper order {order_id}. Status: {order.get('status')}.")


async def close_paper_position(symbol: str) -> Outcome:
    """Close a simulated position at the latest delayed quote."""
    ctx = REGISTRY.context
    resolved = ctx.resolve(symbol)
    payload = await ctx.client.post(f"/paper/positions/{resolved.symbol}/close")
    structured = {**payload, "closed_symbol": resolved.symbol, "simulated": True, "prices_delayed": True}
    lines = [header(f"Closed {resolved.symbol}", simulated_notice())]
    order = payload.get("order") or payload
    lines.append(markdown_table(["field", "value"], [(key, order.get(key)) for key in ("id", "symbol", "side", "qty", "status", "avg_fill_price")]))
    return Outcome(structured, "\n".join(lines))


async def manage_paper_funds(
    action: str, amount: float, note: str | None = None, confirm: bool = False
) -> Outcome:
    """Deposit or withdraw simulated cash. Requires confirm=true."""
    ctx = REGISTRY.context
    if confirm is not True:
        raise ToolFailure(
            "confirm_required",
            "manage_paper_funds changes the simulated cash balance",
            hint="Call again with confirm=true after the user agrees.",
        )
    verb = str(action or "").strip().lower()
    if verb not in ("deposit", "withdraw"):
        raise ToolFailure("invalid_argument", "action must be deposit or withdraw")
    try:
        value = abs(float(amount))
    except (TypeError, ValueError) as exc:
        raise ToolFailure("invalid_argument", "amount must be a number") from exc
    if value <= 0:
        raise ToolFailure("invalid_argument", "amount must be greater than zero")
    signed = value if verb == "deposit" else -value
    body: dict[str, Any] = {"amount": signed}
    if note:
        body["note"] = sanitize_text(note, 120)
    payload = await ctx.client.post("/paper/account/funds", body)
    structured = {
        **payload,
        "action": verb,
        "amount": value,
        "simulated": True,
        "prices_delayed": True,
    }
    lines = [
        header(f"Paper {verb}", simulated_notice()),
        f"Amount: **{value:,.2f} USD**\nNew cash: **{_money(payload.get('cash'))}**\nEquity: **{_money(payload.get('equity'))}**",
    ]
    return Outcome(structured, "\n".join(lines))


REGISTRY: ToolRegistry


def register(registry: ToolRegistry) -> None:
    global REGISTRY
    REGISTRY = registry
    registry.add(get_paper_account, description="Return the simulated paper account overview.")
    registry.add(get_paper_orders, description="List simulated orders, optionally by status or symbol.")
    registry.add(get_paper_fills, description="List simulated fills.")
    registry.add(get_paper_performance, description="Return simulated performance for 1m, 3m, 1y or all.")
    registry.add(
        place_paper_order,
        description=(
            "Place a simulated paper order (market/limit/stop/stop_limit), capped by "
            "TRADEVIEW_MCP_MAX_NOTIONAL. No real order is placed."
        ),
        read_only=False,
        write=True,
    )
    registry.add(
        cancel_paper_order,
        description="Cancel a working simulated order.",
        read_only=False,
        write=True,
    )
    registry.add(
        close_paper_position,
        description="Close a simulated position at the latest delayed quote.",
        read_only=False,
        write=True,
        destructive=True,
    )
    registry.add(
        manage_paper_funds,
        description=(
            "Deposit or withdraw simulated cash. Requires confirm=true. This changes "
            "the paper balance only; no real money moves."
        ),
        read_only=False,
        write=True,
        destructive=True,
    )


__all__ = [
    "cancel_paper_order",
    "close_paper_position",
    "get_paper_account",
    "get_paper_fills",
    "get_paper_orders",
    "get_paper_performance",
    "manage_paper_funds",
    "place_paper_order",
    "register",
]
