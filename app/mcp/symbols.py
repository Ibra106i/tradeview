"""``EXCHANGE:TICKER`` compatibility resolver.

TradingView prompts every tool with ``NASDAQ:AAPL``-style symbols; this app uses
Yahoo tickers (``AAPL``, ``SAP.DE``). The resolver accepts both, normalises to
the canonical listing and echoes enough context that an agent can see when a
bare ticker was inferred rather than supplied.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from app.mcp.client import TerminalError
from app.services.directory import Directory
from app.services.markets import MARKETS

# TradingView exchange code -> (Yahoo suffix, internal market code).
EXCHANGE_SUFFIX: dict[str, tuple[str, str]] = {
    "NASDAQ": ("", "US"),
    "NYSE": ("", "US"),
    "AMEX": ("", "US"),
    "ARCA": ("", "US"),
    "NYSEARCA": ("", "US"),
    "BATS": ("", "US"),
    "OTC": ("", "US"),
    "XETR": (".DE", "DE"),
    "XETRA": (".DE", "DE"),
    "FWB": (".DE", "DE"),
    "FRA": (".DE", "DE"),
    "GETTEX": (".DE", "DE"),
    "GER": (".DE", "DE"),
    "BER": (".DE", "DE"),
    "MUN": (".DE", "DE"),
    "STU": (".DE", "DE"),
    "DUS": (".DE", "DE"),
    "HAM": (".DE", "DE"),
    "HAN": (".DE", "DE"),
    "LSE": (".L", "L"),
    "LSIN": (".L", "L"),
    "LON": (".L", "L"),
    "UKEX": (".L", "L"),
    "HKEX": (".HK", "HK"),
    "HKG": (".HK", "HK"),
    "PSX": (".KA", "KA"),
    "KSE": (".KA", "KA"),
    "KHI": (".KA", "KA"),
    "TWSE": (".TW", "TW"),
    "TAI": (".TW", "TW"),
}

SUFFIX_MARKET = {
    ".DE": "DE",
    ".L": "L",
    ".HK": "HK",
    ".KA": "KA",
    ".TW": "TW",
}

# Every venue the resolver accepts, in presentation order. Same set as
# ``MARKET_ALIASES`` values; kept explicit because ``list_markets`` reports a
# venue that has no built directory row too.
VENUES: tuple[str, ...] = ("US", "DE", "L", "HK", "KA", "TW")

MARKET_ALIASES = {
    "AMERICA": "US",
    "USA": "US",
    "UNITED STATES": "US",
    "US": "US",
    "UK": "L",
    "UNITED KINGDOM": "L",
    "LONDON": "L",
    "L": "L",
    "GERMANY": "DE",
    "XETRA": "DE",
    "DE": "DE",
    "HK": "HK",
    "HONG KONG": "HK",
    "PAKISTAN": "KA",
    "PSX": "KA",
    "KA": "KA",
    "TAIWAN": "TW",
    "TWSE": "TW",
    "TW": "TW",
}

_TV_EXCHANGE = {
    "NASDAQ": "NASDAQ",
    "NYSE": "NYSE",
    "NYSEARCA": "AMEX",
    "ARCA": "AMEX",
    "AMEX": "AMEX",
    "BATS": "BATS",
    "OTC": "OTC",
    "XETRA": "XETRA",
    "XETR": "XETRA",
    "FRA": "XETRA",
    "GER": "XETRA",
    "LSE": "LSE",
    "LSIN": "LSE",
    "LON": "LSE",
    "HKEX": "HKEX",
    "HKG": "HKEX",
    "PSX": "PSX",
    "KSE": "PSX",
    "KHI": "PSX",
    "TWSE": "TWSE",
    "TAI": "TWSE",
}


class SymbolNotFound(TerminalError):
    code = "symbol_not_found"

    def __init__(self, message: str, suggestions: Iterable[str] = ()):  # noqa: D401
        self.suggestions = list(suggestions)[:5]
        super().__init__(message, details={"suggestions": self.suggestions})


@dataclass(slots=True)
class ResolvedSymbol:
    symbol: str
    requested: str
    market: str
    exchange: str
    name: str | None = None
    currency: str | None = None
    type: str | None = None
    note: str | None = None

    def fields(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"symbol": self.symbol}
        if self.requested.upper() != self.symbol.upper():
            payload["symbol_requested"] = self.requested
        if self.note:
            payload["symbol_note"] = self.note
        return payload


def market_code(value: str | None, default: str | None = None) -> str | None:
    """Map a TradingView market name or our own code to an internal code."""
    if value is None or not str(value).strip():
        return default
    key = str(value).strip().upper()
    return MARKET_ALIASES.get(key, default)


def tv_symbol(symbol: str, *, exchange: str | None = None, directory: Directory | None = None) -> str:
    """Render a canonical ticker in ``EXCHANGE:TICKER`` form."""
    row = directory.get(symbol) if directory is not None else None
    raw = (exchange or (row.exchange if row else "")).strip().upper()
    rendered = _TV_EXCHANGE.get(raw, raw or _infer_exchange(symbol))
    return f"{rendered}:{symbol}" if rendered else symbol


def _infer_exchange(symbol: str) -> str:
    for suffix, market in SUFFIX_MARKET.items():
        if symbol.upper().endswith(suffix):
            return "XETRA" if market == "DE" else {"L": "LSE", "HK": "HKEX", "KA": "PSX", "TW": "TWSE"}[market]
    return "NASDAQ"


def _normalise_exchange(value: str) -> tuple[str, str] | None:
    key = "".join(ch for ch in value.upper() if ch.isalnum())
    return EXCHANGE_SUFFIX.get(key)


def _clean_ticker(value: str) -> str:
    ticker = value.strip().upper().replace(" ", "")
    if not ticker:
        raise SymbolNotFound("symbol is empty")
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-^")
    if any(ch not in allowed for ch in ticker):
        raise SymbolNotFound(
            f"invalid ticker {value!r}; use letters, digits, '.', '-' or '^'"
        )
    if len(ticker) > 16:
        raise SymbolNotFound(f"ticker {value!r} is too long")
    return ticker


def _strip_known_suffix(ticker: str) -> tuple[str, str | None]:
    for suffix, market in SUFFIX_MARKET.items():
        if ticker.endswith(suffix) and len(ticker) > len(suffix):
            return ticker[: -len(suffix)], market
    return ticker, None


def market_currency(market: str) -> str | None:
    """Quoted currency for a venue, e.g. ``GBp`` for the LSE.

    Used when a listing has no directory row: the venue still dictates the units
    prices are quoted in, and an agent pricing an order needs to know them.
    """
    info = MARKETS.get(market.upper())
    return info.currency if info is not None else None


class SymbolResolver:
    def __init__(self, directory: Directory | None = None):
        self.directory = directory

    def _row(self, symbol: str):
        return self.directory.get(symbol) if self.directory is not None else None

    def _suggest(self, ticker: str, requested: str) -> list[str]:
        out: list[str] = []
        if self.directory is not None:
            for row in self.directory.search(ticker, limit=8):
                out.append(tv_symbol(row.symbol, exchange=row.exchange, directory=self.directory))
                if len(out) >= 5:
                    break
        if not out:
            base, _market = _strip_known_suffix(ticker)
            for exchange in ("NASDAQ", "XETRA", "LSE", "HKEX", "PSX", "TWSE"):
                suffix, _ = EXCHANGE_SUFFIX[exchange]
                candidate = f"{base}{suffix}"
                if candidate != requested.upper():
                    out.append(f"{exchange}:{base}")
                if len(out) >= 5:
                    break
        return out

    def resolve(self, value: str) -> ResolvedSymbol:
        requested = (value or "").strip()
        if not requested:
            raise SymbolNotFound("symbol is required")

        if ":" in requested:
            exchange_raw, ticker_raw = requested.split(":", 1)
            exchange = _normalise_exchange(exchange_raw)
            if exchange is None:
                ticker = _clean_ticker(ticker_raw)
                raise SymbolNotFound(
                    f"unknown exchange {exchange_raw!r} in {requested!r}",
                    self._suggest(ticker, requested),
                )
            suffix, market = exchange
            ticker = _clean_ticker(ticker_raw)
            base, existing_market = _strip_known_suffix(ticker)
            if suffix and existing_market != market:
                ticker = f"{base}{suffix}"
            elif not suffix and existing_market and existing_market != "US":
                # A US exchange cannot host a .DE/.L listing.
                raise SymbolNotFound(
                    f"{requested!r} names a {existing_market} ticker on a US exchange",
                    self._suggest(base, requested),
                )
            row = self._row(ticker)
            if row is not None and row.market != market:
                raise SymbolNotFound(
                    f"{requested!r} resolved to {ticker}, but that listing is on "
                    f"{row.market}, not {market}",
                    self._suggest(base, requested),
                )
            if row is None and self.directory is not None and self._has_market(market):
                raise SymbolNotFound(
                    f"no {market} listing matches {requested!r}",
                    self._suggest(base, requested),
                )
            return ResolvedSymbol(
                symbol=ticker,
                requested=requested,
                market=row.market if row else market,
                exchange=row.exchange if row else _display_exchange(exchange_raw, market),
                name=row.name if row else None,
                currency=row.currency if row else market_currency(market),
                type=row.type if row else None,
            )

        # Bare Yahoo-style ticker (or a bare TV ticker). Keep it unchanged.
        ticker = _clean_ticker(requested)
        row = self._row(ticker)
        if row is not None:
            return ResolvedSymbol(
                symbol=ticker,
                requested=requested,
                market=row.market,
                exchange=row.exchange,
                name=row.name,
                currency=row.currency,
                type=row.type,
            )
        _base, suffix_market = _strip_known_suffix(ticker)
        if suffix_market is not None:
            return ResolvedSymbol(
                symbol=ticker,
                requested=requested,
                market=suffix_market,
                exchange=_infer_exchange(ticker),
                currency=market_currency(suffix_market),
            )
        # Unknown bare ticker: let the quote/history provider decide. A note makes
        # the inference explicit, because we could not prove the listing.
        return ResolvedSymbol(
            symbol=ticker,
            requested=requested,
            market="US",
            exchange="NASDAQ",
            currency=market_currency("US"),
            note=(
                "bare ticker not found in the local directory; treated as a US "
                "listing. Use EXCHANGE:TICKER to disambiguate."
            ),
        )

    def _has_market(self, market: str) -> bool:
        if self.directory is None:
            return False
        return any(info["market"] == market for info in self.directory.markets())


def _display_exchange(exchange: str, market: str) -> str:
    raw = exchange.upper()
    if raw == "FWB":
        return "XETRA"
    if raw == "LSIN":
        return "LSE"
    return raw if raw else {"US": "NASDAQ", "DE": "XETRA", "L": "LSE", "HK": "HKEX", "KA": "PSX", "TW": "TWSE"}[market]


__all__ = [
    "EXCHANGE_SUFFIX",
    "MARKET_ALIASES",
    "ResolvedSymbol",
    "SymbolNotFound",
    "SymbolResolver",
    "market_code",
    "tv_symbol",
]
