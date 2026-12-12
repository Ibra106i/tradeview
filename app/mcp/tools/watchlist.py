"""Watchlist tools, backed by the state DB through the HTTP API."""

from __future__ import annotations

from typing import Any

from app.mcp.format import header, markdown_table, sanitize_text
from app.mcp.registry import ToolRegistry
from app.mcp.schemas import Outcome, ToolFailure
from app.mcp.symbols import SymbolNotFound, tv_symbol


def _watchlist_payload(ctx, row: dict[str, Any]) -> dict[str, Any]:
    items = [str(symbol) for symbol in (row.get("items") or [])]
    return {
        "watchlist_id": row.get("id"),
        "id": row.get("id"),
        "name": sanitize_text(row.get("name"), 80),
        "description": sanitize_text(row.get("description"), 280) or None,
        "items": items,
        "symbols": items,
        "tv_symbols": [
            tv_symbol(symbol, directory=ctx.directory) for symbol in items
        ],
    }


def _resolve_symbols(ctx, symbols: list[str] | None) -> list[str]:
    out: list[str] = []
    for value in symbols or []:
        try:
            out.append(ctx.resolve(value).symbol)
        except SymbolNotFound as exc:
            raise ToolFailure("symbol_not_found", str(exc), details={"suggestions": exc.suggestions}) from exc
    return out


def _markdown(row: dict[str, Any], *, title: str = "Watchlist") -> str:
    lines = [header(title, sanitize_text(row.get("name") or "", 80))]
    items = row.get("items") or []
    if items:
        lines.append(markdown_table(["#", "symbol"], [(index + 1, symbol) for index, symbol in enumerate(items)]))
    else:
        lines.append("\nThis watchlist is empty.")
    if row.get("description"):
        lines.append(f"\n_{sanitize_text(row['description'], 280)}_")
    return "\n".join(lines)


async def list_watchlists() -> Outcome:
    """List every watchlist with its ordered symbols."""
    ctx = REGISTRY.context
    payload = await ctx.client.get("/watchlists")
    rows = [_watchlist_payload(ctx, row) for row in payload.get("watchlists") or []]
    structured = {"count": len(rows), "watchlists": rows}
    lines = [header("Watchlists", f"{len(rows)} list(s)")]
    if rows:
        lines.append(
            markdown_table(
                ["id", "name", "symbols", "description"],
                [
                    (
                        row["watchlist_id"],
                        row["name"],
                        ", ".join(row["items"][:8]) + ("…" if len(row["items"]) > 8 else ""),
                        row["description"],
                    )
                    for row in rows
                ],
            )
        )
    else:
        lines.append("\nNo watchlists yet.")
    return Outcome(structured, "\n".join(lines))


async def get_watchlist(watchlist_id: int) -> Outcome:
    """Return one watchlist and its ordered symbols."""
    ctx = REGISTRY.context
    payload = await ctx.client.get(f"/watchlists/{int(watchlist_id)}")
    row = _watchlist_payload(ctx, payload)
    return Outcome(row, _markdown(row))


async def get_active_watchlist() -> Outcome:
    """Return the first watchlist, creating one when writes are enabled."""
    ctx = REGISTRY.context
    payload = await ctx.client.get("/watchlists")
    rows = payload.get("watchlists") or []
    if rows:
        row = _watchlist_payload(ctx, rows[0])
        return Outcome({**row, "created": False}, _markdown(row, title="Active watchlist"))
    if not ctx.config.allow_writes:
        structured = {
            "watchlist": None,
            "created": False,
            "note": "No watchlist exists. Enable writes and call create_watchlist first.",
        }
        return Outcome(structured, "No watchlist exists. Writes are disabled, so none was created.")
    created = await ctx.client.post("/watchlists", {"name": "Watchlist"})
    row = _watchlist_payload(ctx, created)
    return Outcome({**row, "created": True}, _markdown(row, title="Active watchlist"))


async def create_watchlist(name: str, symbols: list[str] | None = None) -> Outcome:
    """Create a watchlist and append symbols in the order supplied."""
    ctx = REGISTRY.context
    clean = " ".join(str(name or "").split())
    if not clean:
        raise ToolFailure("invalid_argument", "name must not be empty")
    canonical = _resolve_symbols(ctx, symbols)
    created = await ctx.client.post("/watchlists", {"name": clean})
    watchlist_id = created.get("id")
    row = created
    for symbol in canonical:
        row = await ctx.client.post(f"/watchlists/{watchlist_id}/items", {"symbol": symbol})
    payload = _watchlist_payload(ctx, row)
    return Outcome(payload, _markdown(payload, title="Created watchlist"))


async def delete_watchlist(watchlist_id: int) -> Outcome:
    """Delete a watchlist. Destructive: ask the user before calling."""
    ctx = REGISTRY.context
    await ctx.client.delete(f"/watchlists/{int(watchlist_id)}")
    structured = {"watchlist_id": int(watchlist_id), "deleted": True}
    return Outcome(structured, f"Deleted watchlist {watchlist_id}.")


async def add_to_watchlist(watchlist_id: int, symbols: list[str]) -> Outcome:
    """Append symbols; re-added symbols move to the end, as TradingView does."""
    ctx = REGISTRY.context
    canonical = _resolve_symbols(ctx, symbols)
    if not canonical:
        raise ToolFailure("invalid_argument", "symbols must contain at least one ticker")
    row = await ctx.client.get(f"/watchlists/{int(watchlist_id)}")
    for symbol in canonical:
        row = await ctx.client.post(f"/watchlists/{watchlist_id}/items", {"symbol": symbol})
    payload = _watchlist_payload(ctx, row)
    return Outcome(payload, _markdown(payload, title="Updated watchlist"))


async def remove_from_watchlist(watchlist_id: int, symbols: list[str]) -> Outcome:
    """Remove symbols from a watchlist, ignoring ones that are not present."""
    ctx = REGISTRY.context
    canonical = _resolve_symbols(ctx, symbols)
    row = await ctx.client.get(f"/watchlists/{int(watchlist_id)}")
    missing: list[str] = []
    for symbol in canonical:
        try:
            row = await ctx.client.delete(f"/watchlists/{watchlist_id}/items/{symbol}")
        except Exception:  # noqa: BLE001 - keep the batch moving, report the miss
            missing.append(symbol)
    payload = _watchlist_payload(ctx, row)
    payload["missing"] = missing
    markdown = _markdown(payload, title="Updated watchlist")
    if missing:
        markdown += f"\n\n_Not present: {', '.join(missing)}_"
    return Outcome(payload, markdown)


async def update_watchlist(
    watchlist_id: int,
    name: str | None = None,
    description: str | None = None,
) -> Outcome:
    """Rename a watchlist or change its description."""
    ctx = REGISTRY.context
    if name is None and description is None:
        raise ToolFailure("invalid_argument", "provide name or description")
    body: dict[str, Any] = {}
    if name is not None:
        clean = " ".join(str(name).split())
        if not clean:
            raise ToolFailure("invalid_argument", "name must not be empty")
        body["name"] = clean
    if description is not None:
        body["description"] = sanitize_text(description, 280)
    row = await ctx.client.patch(f"/watchlists/{int(watchlist_id)}", body)
    payload = _watchlist_payload(ctx, row)
    return Outcome(payload, _markdown(payload, title="Updated watchlist"))


REGISTRY: ToolRegistry


def register(registry: ToolRegistry) -> None:
    global REGISTRY
    REGISTRY = registry
    registry.add(list_watchlists, description="List every watchlist and its ordered symbols.")
    registry.add(get_watchlist, description="Return one watchlist by id.")
    registry.add(
        get_active_watchlist,
        description=(
            "Return the first watchlist. When writes are enabled and no list exists, "
            "create one named Watchlist (the same side effect TradingView documents). "
            "Marked as a write tool because of that side effect."
        ),
        read_only=False,
    )
    registry.add(
        create_watchlist,
        description="Create a watchlist and optionally append symbols in order.",
        read_only=False,
        write=True,
    )
    registry.add(
        delete_watchlist,
        description="Delete a watchlist. Destructive: confirm with the user first.",
        read_only=False,
        destructive=True,
        write=True,
    )
    registry.add(
        add_to_watchlist,
        description="Append symbols to a watchlist; re-added symbols move to the end.",
        read_only=False,
        write=True,
    )
    registry.add(
        remove_from_watchlist,
        description="Remove symbols from a watchlist.",
        read_only=False,
        write=True,
    )
    registry.add(
        update_watchlist,
        description="Rename a watchlist or change its description.",
        read_only=False,
        write=True,
    )


__all__ = [
    "add_to_watchlist",
    "create_watchlist",
    "delete_watchlist",
    "get_active_watchlist",
    "get_watchlist",
    "list_watchlists",
    "register",
    "remove_from_watchlist",
    "update_watchlist",
]
