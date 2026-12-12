"""News tools. Stories are summaries and links; we never fetch article bodies."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from app.mcp.format import DATA_NOTICE, header, markdown_table, sanitize_text
from app.mcp.registry import ToolRegistry
from app.mcp.schemas import Outcome, ToolFailure

_STORIES: dict[str, dict[str, Any]] = {}


def _story_id(url: str | None, title: str) -> str:
    seed = (url or title).encode("utf-8", "replace")
    return hashlib.sha1(seed).hexdigest()[:16]


def _published_unix(value: Any) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _normalise(item: dict[str, Any], symbol: str | None) -> dict[str, Any]:
    title = sanitize_text(item.get("title") or "Untitled", 300)
    url = str(item.get("url") or "").strip() or None
    story_id = _story_id(url, title)
    row = {
        "id": story_id,
        "title": title,
        "published": _published_unix(item.get("published_at") or item.get("published")),
        "provider": sanitize_text(item.get("publisher") or item.get("provider") or "Yahoo Finance", 80),
        "urgency": "regular",
        "link": url,
        "relatedSymbols": [symbol] if symbol else [],
        "summary": sanitize_text(item.get("summary") or "", 1200) or None,
        "short_description": sanitize_text(item.get("summary") or "", 240) or None,
        "full_text_available": False,
    }
    _STORIES[story_id] = row
    return row


async def get_news(symbol: str | None = None, limit: int = 25, offset: int = 0) -> Outcome:
    """Headlines for a symbol, or market news when symbol is omitted."""
    ctx = REGISTRY.context
    canonical = None
    if symbol:
        canonical = ctx.resolve(symbol).symbol
    payload = await ctx.client.get("/news", symbol=canonical)
    items = [_normalise(item, canonical) for item in payload.get("items") or []]
    start = max(0, int(offset or 0))
    size = max(1, min(int(limit or 25), 50))
    page = items[start : start + size]
    structured = {
        "symbol": canonical or "MARKET",
        "count": len(page),
        "total_available": len(items),
        "has_more": start + len(page) < len(items),
        "offset": start,
        "items": page,
        "data_notice": DATA_NOTICE,
    }
    title = f"News · {canonical}" if canonical else "Market news"
    lines = [header(title, f"{len(page)} of {len(items)} headline(s)")]
    for item in page:
        stamp = (
            datetime.fromtimestamp(item["published"]).strftime("%Y-%m-%d %H:%M")
            if item["published"]
            else "undated"
        )
        link = f" · [link]({item['link']})" if item["link"] else ""
        lines.append(f"\n**{item['title']}**\n{item['provider']} · {stamp}{link}")
        if item["summary"]:
            lines.append(f"> {item['short_description']}")
    if not page:
        lines.append("\nNo headlines available.")
    lines.append(f"\n_{DATA_NOTICE}_")
    return Outcome(structured, "\n".join(lines))


async def get_news_story(id: str) -> Outcome:
    """Return a cached news summary by id. Article bodies are not available."""
    story_id = str(id or "").strip()
    if not story_id:
        raise ToolFailure("invalid_argument", "id must not be empty")
    story = _STORIES.get(story_id)
    if story is None:
        # A fresh process may not have called get_news yet. Market news is a cheap
        # warm-up, and ids are deterministic so this can still hit.
        ctx = REGISTRY.context
        payload = await ctx.client.get("/news")
        for item in payload.get("items") or []:
            _normalise(item, None)
        story = _STORIES.get(story_id)
    if story is None:
        raise ToolFailure(
            "not_found",
            f"no cached story with id {story_id!r}",
            hint="Call get_news first in this process, then use the id it returns.",
        )
    structured = {
        **story,
        "full_text_available": False,
        "notice": "The feed carries a summary, not the publisher's article body.",
        "data_notice": DATA_NOTICE,
    }
    lines = [
        header(story["title"], f"{story['provider']} · summary only"),
        story.get("summary") or story.get("short_description") or "No summary was supplied.",
    ]
    if story.get("link"):
        lines.append(f"\n[Read at the publisher]({story['link']})")
    lines.append("\n_This terminal does not fetch publisher pages; only the summary and link are available._")
    return Outcome(structured, "\n".join(lines))


REGISTRY: ToolRegistry


def register(registry: ToolRegistry) -> None:
    global REGISTRY
    REGISTRY = registry
    registry.add(
        get_news,
        description=(
            "Headlines for a symbol, or market news when symbol is omitted. Returns "
            "TradingView-shaped id/title/published/provider/link fields. Feeds are delayed."
        ),
    )
    registry.add(
        get_news_story,
        description=(
            "Return the cached summary and link for a news id. full_text_available is "
            "false: this terminal does not scrape publisher article bodies."
        ),
    )


__all__ = ["get_news", "get_news_story", "register"]
