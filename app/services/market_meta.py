"""Symbol search, company profiles, news and market movers.

Everything here is optional enrichment on top of the candle/quote core: each method
degrades to a static universe entry (or an empty list) instead of failing the page.
Blocking yfinance calls live at module level so tests can monkeypatch them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable

from app.providers.yfinance_provider import yahoo_symbol
from app.services.markets import venue_for_symbol
from app.services.universe import SymbolInfo, Universe

log = logging.getLogger(__name__)

# Exchanges we consider US-listed cash equities/ETFs (Yahoo codes).
_EXCHANGE_MARKETS = {
    "NMS": "US",
    "NGM": "US",
    "NCM": "US",
    "NYQ": "US",
    "PCX": "US",
    "ASE": "US",
    "BTS": "US",
    "BAT": "US",
    "PNK": "US",
    "OQB": "US",
    "OQX": "US",
    "GER": "DE",
    "FRA": "DE",
    "STU": "DE",
    "MUN": "DE",
    "BER": "DE",
    "DUS": "DE",
    "HAM": "DE",
    "HAN": "DE",
    "LSE": "L",
    "CXE": "L",
    "HKG": "HK",
    "KAR": "KA",
    "TAI": "TW",
}

_US_EXCHANGES = {
    "NMS", "NGM", "NCM", "NYQ", "PCX", "ASE", "BTS", "BAT", "PNK", "OQB", "OQX",
    "NASDAQ", "NYSE", "NYSEARCA", "AMEX", "BATS", "OTC",
}
_ALLOWED_TYPES = {"EQUITY", "ETF"}
_PROFILE_TTL = 6 * 60 * 60
_NEWS_TTL = 8 * 60
_SEARCH_TTL = 10 * 60
_SCREEN_TTL = 90.0


# --------------------------------------------------------------- blocking calls
def _fetch_info(symbol: str) -> dict[str, Any]:
    import yfinance as yf

    return yf.Ticker(yahoo_symbol(symbol)).get_info() or {}


def _fetch_news(symbol: str) -> list[dict[str, Any]]:
    import yfinance as yf

    return list(yf.Ticker(yahoo_symbol(symbol)).news or [])


def _search_yahoo(query: str, limit: int) -> list[dict[str, Any]]:
    import yfinance as yf

    found = yf.Search(query, max_results=max(limit * 2, 8)).quotes or []
    return [dict(item) for item in found]


def _screen_yahoo(key: str, count: int) -> list[dict[str, Any]]:
    import yfinance as yf

    payload = yf.screen(key, count=count) or {}
    return [dict(item) for item in payload.get("quotes") or []]


# ------------------------------------------------------------------ normalizers
def _num(value: Any) -> float | None:
    try:
        if value is None:
            return None
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _int(value: Any) -> int | None:
    number = _num(value)
    return int(number) if number is not None else None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    return text or None


def _dividend_yield(info: dict[str, Any]) -> float | None:
    direct = _num(info.get("yield"))
    if direct is not None and direct > 0:
        return direct
    trailing = _num(info.get("trailingAnnualDividendYield"))
    if trailing is not None and trailing > 0:
        return trailing
    percent = _num(info.get("dividendYield"))
    if percent is not None and percent > 0:
        # Yahoo reports this key as a percentage (0.32 == 0.32%).
        return percent / 100.0
    return None


def _venue_for(exchange: str, symbol: str) -> MarketInfo | None:
    """The venue a Yahoo search row belongs to, or None if it is not ours.

    The exchange code is authoritative (``SAP.F`` is the Frankfurt floor copy of
    ``SAP.DE`` and must not be shown as a German listing). When Yahoo omits the
    code, the ticker suffix decides, and unsupported suffixes are rejected.
    """
    info = venue_for_symbol(symbol)
    if info is None:
        return None
    venue = _EXCHANGE_MARKETS.get(exchange.strip().upper())
    if venue is None:
        # Display names such as "NasdaqGS" only ever describe US venues.
        if "nasdaq" in exchange.lower() or "nyse" in exchange.lower():
            venue = "US"
    if venue is None:
        return info
    return info if info.code == venue else None


def _normalize_search_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    symbol = _text(raw.get("symbol"))
    quote_type = (_text(raw.get("quoteType")) or "").upper()
    exchange = _text(raw.get("exchange")) or _text(raw.get("exchDisp")) or "US"
    if not symbol or quote_type not in _ALLOWED_TYPES:
        return None
    if any(ch in symbol for ch in ("=", "^", "/")) or symbol.upper().endswith("-USD"):
        return None
    venue = _venue_for(exchange, symbol)
    if venue is None:
        return None
    return {
        "symbol": symbol.upper(),
        "name": _text(raw.get("shortname")) or _text(raw.get("longname")) or symbol.upper(),
        "type": "etf" if quote_type == "ETF" else "stock",
        "exchange": exchange,
        "market": venue.code,
        "currency": venue.currency,
        "sector": _text(raw.get("sector")),
    }


def _normalize_screen_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    symbol = _text(raw.get("symbol"))
    quote_type = (_text(raw.get("quoteType")) or "").upper()
    if not symbol or quote_type not in _ALLOWED_TYPES:
        return None
    if any(ch in symbol for ch in ("=", "^", "/")) or symbol.upper().endswith("-USD"):
        return None
    price = _num(raw.get("regularMarketPrice"))
    if price is None:
        return None
    return {
        "symbol": symbol.upper(),
        "name": _text(raw.get("shortName")) or _text(raw.get("longName")) or symbol.upper(),
        "type": "etf" if quote_type == "ETF" else "stock",
        "exchange": _text(raw.get("fullExchangeName")) or _text(raw.get("exchange")) or "US",
        "price": price,
        "change": _num(raw.get("regularMarketChange")),
        "change_percent": _num(raw.get("regularMarketChangePercent")),
        "volume": _int(raw.get("regularMarketVolume")),
        "market_cap": _int(raw.get("marketCap")),
        "sector": _text(raw.get("sector")),
    }


def _normalize_news(items: list[dict[str, Any]], limit: int = 12) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items:
        content = raw.get("content") if isinstance(raw.get("content"), dict) else raw
        title = _text(content.get("title"))
        if not title or title in seen:
            continue
        seen.add(title)
        provider = content.get("provider")
        publisher = None
        if isinstance(provider, dict):
            publisher = _text(provider.get("displayName"))
        if not publisher:
            publisher = _text(raw.get("publisher"))
        url = None
        for key in ("canonicalUrl", "clickThroughUrl"):
            link = content.get(key)
            if isinstance(link, dict) and _text(link.get("url")):
                url = _text(link.get("url"))
                break
        if not url:
            url = _text(raw.get("link"))
        thumb = None
        thumbnail = content.get("thumbnail")
        if isinstance(thumbnail, dict):
            thumb = _text(thumbnail.get("originalUrl"))
            if not thumb and thumbnail.get("resolutions"):
                try:
                    thumb = _text(thumbnail["resolutions"][0].get("url"))
                except (KeyError, IndexError, TypeError):
                    thumb = None
        rows.append(
            {
                "title": title,
                "publisher": publisher or "Yahoo Finance",
                "url": url,
                "published_at": _date(content.get("pubDate") or content.get("displayTime"))
                or _date(raw.get("providerPublishTime")),
                "thumbnail": thumb,
                "kind": _text(content.get("contentType")) or "STORY",
                "summary": _text(content.get("summary")) or _text(content.get("description")),
            }
        )
        if len(rows) >= limit:
            break
    return rows


class MarketMetaService:
    def __init__(
        self,
        universe: Universe,
        *,
        directory: Directory | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.universe = universe
        self.directory = directory
        self._clock = clock
        self._profile_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._news_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._search_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._screen_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    # ------------------------------------------------------------------- search
    async def search(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        needle = (query or "").strip()
        if not needle:
            return []
        key = f"{needle.lower()}|{limit}"
        cached = self._search_cache.get(key)
        if cached and self._clock() - cached[0] < _SEARCH_TTL:
            return cached[1]

        if self.directory is not None:
            local_infos = self.directory.search(needle, limit=limit)
        else:
            local_infos = self.universe.search(needle, limit=limit)
        local = [info.as_dict() for info in local_infos]
        seen = {row["symbol"] for row in local}

        remote: list[dict[str, Any]] = []
        try:
            raw = await asyncio.to_thread(_search_yahoo, needle, limit)
            remote = [item for item in (_normalize_search_item(row) for row in raw) if item]
        except Exception as exc:  # noqa: BLE001 - search must work offline
            log.info("live symbol search unavailable for %r: %s", needle, exc)

        merged = list(local)
        for row in remote:
            if row["symbol"] in seen:
                continue
            static = None
            if self.directory is not None:
                static = self.directory.get(row["symbol"])
            if static is None:
                static = self.universe.get(row["symbol"])
            if static is not None:
                row = {**static.as_dict(), **{k: v for k, v in row.items() if v}}
            seen.add(row["symbol"])
            merged.append(row)
            if len(merged) >= limit:
                break

        # A full ticker the directory does not know is still a valid search result.
        symbol = needle.upper().replace(" ", "")
        venue = venue_for_symbol(symbol)
        if (
            merged == []
            and venue is not None
            and all(ch.isalnum() or ch in ".-" for ch in symbol)
            and len(symbol) <= 10
        ):
            merged.append(
                {
                    "symbol": symbol,
                    "name": f"{symbol} (live lookup)",
                    "type": "stock",
                    "exchange": venue.code,
                    "market": venue.code,
                    "currency": venue.currency,
                    "sector": None,
                }
            )

        self._search_cache[key] = (self._clock(), merged)
        return merged

    # ------------------------------------------------------------------ profile
    async def profile(self, symbol: str) -> dict[str, Any]:
        static = self.universe.get(symbol)
        cached = self._profile_cache.get(symbol)
        if cached and self._clock() - cached[0] < _PROFILE_TTL:
            return cached[1]

        base: dict[str, Any] = (
            static.as_dict()
            if static
            else {
                "symbol": symbol,
                "name": symbol,
                "type": "stock",
                "exchange": "US",
                "sector": None,
                "currency": "USD",
            }
        )
        base.update(
            {
                "description": None,
                "website": None,
                "country": None,
                "enterprise_value": None,
                "pe": None,
                "forward_pe": None,
                "peg": None,
                "price_to_book": None,
                "price_to_sales": None,
                "eps": None,
                "forward_eps": None,
                "dividend_yield": None,
                "beta": None,
                "week52_high": None,
                "week52_low": None,
                "avg_volume": None,
                "shares_outstanding": None,
                "employees": None,
                "recommendation": None,
                "target_mean": None,
                "ex_dividend_date": None,
                "profit_margin": None,
                "return_on_equity": None,
                "total_revenue": None,
                "total_assets": None,
                "partial": True,
            }
        )

        try:
            info = await asyncio.to_thread(_fetch_info, symbol)
        except Exception as exc:  # noqa: BLE001 - degrade to the static entry
            log.info("profile unavailable for %s: %s", symbol, exc)
            info = None

        if info:
            base.update(
                {
                    "name": _text(info.get("longName") or info.get("shortName")) or base["name"],
                    "type": "etf" if (_text(info.get("quoteType")) or "").upper() == "ETF" else base["type"],
                    "exchange": _text(info.get("fullExchangeName") or info.get("exchange")) or base["exchange"],
                    "sector": _text(info.get("sector")) or base["sector"],
                    "industry": _text(info.get("industry")),
                    "category": _text(info.get("category")) or base.get("category"),
                    "currency": _text(info.get("currency")) or "USD",
                    "country": _text(info.get("country")),
                    "website": _text(info.get("website")),
                    "description": _text(info.get("longBusinessSummary")),
                    "market_cap": _int(info.get("marketCap")) or base.get("market_cap"),
                    "enterprise_value": _int(info.get("enterpriseValue")),
                    "pe": _num(info.get("trailingPE")),
                    "forward_pe": _num(info.get("forwardPE")),
                    "peg": _num(info.get("trailingPegRatio") or info.get("pegRatio")),
                    "price_to_book": _num(info.get("priceToBook")),
                    "price_to_sales": _num(info.get("priceToSalesTrailing12Months")),
                    "eps": _num(info.get("trailingEps")),
                    "forward_eps": _num(info.get("forwardEps")),
                    "dividend_yield": _dividend_yield(info),
                    "beta": _num(info.get("beta")),
                    "week52_high": _num(info.get("fiftyTwoWeekHigh")),
                    "week52_low": _num(info.get("fiftyTwoWeekLow")),
                    "avg_volume": _int(info.get("averageVolume")),
                    "shares_outstanding": _int(info.get("sharesOutstanding")),
                    "employees": _int(info.get("fullTimeEmployees")),
                    "recommendation": _text(info.get("recommendationKey")),
                    "target_mean": _num(info.get("targetMeanPrice")),
                    "ex_dividend_date": _date(info.get("exDividendDate")),
                    "profit_margin": _num(info.get("profitMargins")),
                    "return_on_equity": _num(info.get("returnOnEquity")),
                    "total_revenue": _int(info.get("totalRevenue")),
                    "total_assets": _int(info.get("totalAssets")),
                    "partial": False,
                }
            )

        self._profile_cache[symbol] = (self._clock(), base)
        return base

    # --------------------------------------------------------------------- news
    async def news(self, symbol: str | None = None) -> list[dict[str, Any]]:
        key = (symbol or "MARKET").upper()
        cached = self._news_cache.get(key)
        if cached and self._clock() - cached[0] < _NEWS_TTL:
            return cached[1]
        try:
            raw = await asyncio.to_thread(_fetch_news, symbol or "SPY")
            rows = _normalize_news(raw)
        except Exception as exc:  # noqa: BLE001 - news is optional
            log.info("news unavailable for %s: %s", key, exc)
            rows = []
        self._news_cache[key] = (self._clock(), rows)
        return rows

    # ------------------------------------------------------------------ movers
    async def movers(self) -> dict[str, list[dict[str, Any]]]:
        screens = {
            "gainers": ("day_gainers", 12),
            "losers": ("day_losers", 12),
            "active": ("most_actives", 12),
        }
        result: dict[str, list[dict[str, Any]]] = {}
        for label, (screen_key, count) in screens.items():
            cached = self._screen_cache.get(screen_key)
            if cached and self._clock() - cached[0] < _SCREEN_TTL:
                result[label] = cached[1]
                continue
            try:
                raw = await asyncio.to_thread(_screen_yahoo, screen_key, count)
                rows = [row for row in (_normalize_screen_item(item) for item in raw) if row]
            except Exception as exc:  # noqa: BLE001 - markets page stays usable
                log.info("screener %s unavailable: %s", screen_key, exc)
                rows = []
            self._screen_cache[screen_key] = (self._clock(), rows)
            result[label] = rows
        return result


__all__ = ["MarketMetaService", "SymbolInfo"]
