"""Static US stock + ETF universe.

The universe is a curated JSON file shipped with the app. It powers instant symbol
search, the screener and the markets page without touching the network, and it is
deliberately limited to US-listed equities and ETFs (no crypto, no futures).

A ticker that is not in the universe is still usable: the API falls back to the
live provider and the security is validated normally.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "universe.json"


@dataclass(frozen=True)
class SymbolInfo:
    symbol: str
    name: str
    type: str  # "stock" | "etf"
    exchange: str = "US"
    sector: str | None = None
    industry: str | None = None
    category: str | None = None
    market_cap: int | None = None
    currency: str = "USD"
    market: str = "US"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class Universe:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else DATA_PATH
        self._lock = threading.Lock()
        self._by_symbol: dict[str, SymbolInfo] | None = None
        self._ordered: list[SymbolInfo] = []

    # ------------------------------------------------------------------ loading
    def _load(self) -> None:
        if self._by_symbol is not None:
            return
        with self._lock:
            if self._by_symbol is not None:
                return
            by_symbol: dict[str, SymbolInfo] = {}
            ordered: list[SymbolInfo] = []
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                for raw in payload.get("symbols", []):
                    try:
                        symbol = str(raw["symbol"]).upper()
                        info = SymbolInfo(
                            symbol=symbol,
                            name=str(raw.get("name") or raw["symbol"]),
                            type=str(raw.get("type") or "stock").lower(),
                            exchange=str(raw.get("exchange") or "US"),
                            sector=_opt_str(raw.get("sector")),
                            industry=_opt_str(raw.get("industry")),
                            category=_opt_str(raw.get("category")),
                            market_cap=_opt_int(raw.get("market_cap")),
                            currency=str(raw.get("currency") or "USD"),
                            market=str(raw.get("market") or _market_for(symbol)).upper(),
                        )
                    except (KeyError, TypeError, ValueError):
                        continue
                    by_symbol[info.symbol] = info
                    ordered.append(info)
            except FileNotFoundError:
                log.warning("universe file %s not found; search will be provider-only", self.path)
            except (OSError, ValueError) as exc:
                log.warning("could not read universe file %s: %s", self.path, exc)
            self._by_symbol = by_symbol
            self._ordered = ordered

    # --------------------------------------------------------------------- read
    def all(self) -> list[SymbolInfo]:
        self._load()
        return list(self._ordered)

    def get(self, symbol: str) -> SymbolInfo | None:
        self._load()
        return self._by_symbol.get(symbol.upper()) if self._by_symbol else None

    def __len__(self) -> int:
        self._load()
        return len(self._ordered)

    def search(
        self,
        query: str,
        *,
        limit: int = 20,
        types: tuple[str, ...] | None = None,
    ) -> list[SymbolInfo]:
        self._load()
        if not self._by_symbol:
            return []
        needle = (query or "").strip().upper()
        if not needle:
            pool = self._ordered
        else:
            pool = []
            for info in self._ordered:
                score = _score(info, needle)
                if score is not None:
                    pool.append((score, info))  # type: ignore[arg-type]
            pool = [info for _score_value, info in sorted(pool, key=lambda item: item[0])]  # type: ignore[index]

        if types:
            allowed = {item.lower() for item in types}
            pool = [info for info in pool if info.type in allowed]

        # Exact symbol first even if the caller did not type it in full.
        if needle:
            exact = self._by_symbol.get(needle)
            if exact is not None and exact in pool[limit:]:
                pool.remove(exact)
                pool.insert(0, exact)
        return pool[: max(1, limit)]


def _score(info: SymbolInfo, needle: str) -> int | None:
    """Lower is better. None means no match."""
    symbol = info.symbol.upper()
    name = info.name.upper()
    if symbol == needle:
        return 0
    if symbol.startswith(needle):
        return 10 + (len(symbol) - len(needle))
    if needle in symbol:
        return 30
    words = name.replace(".", " ").replace(",", " ").split()
    if name.startswith(needle):
        return 40
    if any(word.startswith(needle) for word in words):
        return 50
    if needle in name:
        return 70
    return None


def _opt_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _market_for(symbol: str) -> str:
    """Venue code for a ticker; the curated file predates the `market` field."""
    from app.services.markets import market_for_symbol

    return market_for_symbol(symbol).code


def _opt_int(value: object) -> int | None:
    try:
        if value is None:
            return None
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


__all__ = ["SymbolInfo", "Universe", "DATA_PATH"]
