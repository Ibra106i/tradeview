"""Per-market symbol directories built from Yahoo's screener.

``app/data/universe.json`` is a curated 424-name US list: enough for instant
search, far too small to browse a market. The directory files next to it are
full exchange listings built by ``scripts/build_directory.py``:

    app/data/directory/us.json   7,373 US exchange listings (no OTC)
    app/data/directory/de.json   2,384 Xetra listings
    app/data/directory/l.json    3,429 LSE listings
    app/data/directory/hk.json   HKEX listings
    app/data/directory/ka.json   PSX listings (via the PSX data portal)
    app/data/directory/tw.json   TWSE listings

Rows use the same shape as the universe, so ``/symbols``, ``/symbols/{symbol}``
and search all read one type. The curated universe is merged into the US list:
it carries ETFs and sector labels the screener does not return.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from app.services.universe import SymbolInfo, Universe, _opt_int, _opt_str, _score

log = logging.getLogger(__name__)

DIRECTORY_DIR = Path(__file__).resolve().parents[1] / "data" / "directory"

# Display order of the venue tabs. Only venues the app can quote and chart.
MARKET_ORDER = ("US", "DE", "L", "HK", "KA", "TW")

MARKET_LABELS = {
    "US": "United States",
    "DE": "Germany (Xetra)",
    "L": "United Kingdom (LSE)",
    "HK": "Hong Kong (HKEX)",
    "KA": "Pakistan (PSX)",
    "TW": "Taiwan (TWSE)",
}


@dataclass(frozen=True)
class MarketDirectory:
    market: str
    label: str
    generated_at: str | None
    rows: list[SymbolInfo]

    def as_dict(self) -> dict[str, Any]:
        return {
            "market": self.market,
            "label": self.label,
            "generated_at": self.generated_at,
            "count": len(self.rows),
        }


class Directory:
    def __init__(self, root: Path | None = None, universe: Universe | None = None):
        self.root = Path(root) if root else DIRECTORY_DIR
        self.universe = universe
        self._lock = threading.Lock()
        self._markets: dict[str, MarketDirectory] | None = None
        self._by_symbol: dict[str, SymbolInfo] = {}

    # ------------------------------------------------------------------ loading
    def _load(self) -> None:
        if self._markets is not None:
            return
        with self._lock:
            if self._markets is not None:
                return
            markets: dict[str, MarketDirectory] = {}
            for code in MARKET_ORDER:
                rows = self._read(code)
                if rows is None:
                    continue
                payload = self._meta(code)
                markets[code] = MarketDirectory(
                    market=code,
                    label=str(payload.get("label") or MARKET_LABELS[code]),
                    generated_at=_opt_str(payload.get("generated_at")),
                    rows=rows,
                )
            by_symbol = {
                row.symbol: row for info in markets.values() for row in info.rows
            }
            markets = self._merge_universe(markets, by_symbol)
            # Rebuild after the merge so enriched US rows (sector/industry) are
            # the ones `get()` and `search()` see, not the raw screener rows.
            by_symbol = {
                row.symbol: row for info in markets.values() for row in info.rows
            }
            self._markets = markets
            self._by_symbol = by_symbol

    def _meta(self, code: str) -> dict[str, Any]:
        try:
            return json.loads((self.root / f"{code.lower()}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _read(self, code: str) -> list[SymbolInfo] | None:
        path = self.root / f"{code.lower()}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            log.info("directory %s not found; run scripts/build_directory.py", path)
            return None
        except (OSError, ValueError) as exc:
            log.warning("could not read directory %s: %s", path, exc)
            return None
        rows: list[SymbolInfo] = []
        for raw in payload.get("symbols", []):
            try:
                rows.append(
                    SymbolInfo(
                        symbol=str(raw["symbol"]).upper(),
                        name=str(raw.get("name") or raw["symbol"]),
                        type=str(raw.get("type") or "stock").lower(),
                        exchange=str(raw.get("exchange") or code),
                        sector=_opt_str(raw.get("sector")),
                        industry=_opt_str(raw.get("industry")),
                        category=_opt_str(raw.get("category")),
                        market_cap=_opt_int(raw.get("market_cap")),
                        currency=str(raw.get("currency") or "USD"),
                        market=code,
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return rows

    def _merge_universe(
        self, markets: dict[str, MarketDirectory], by_symbol: dict[str, SymbolInfo]
    ) -> dict[str, MarketDirectory]:
        """Add the curated US list: ETFs and sector labels the screener lacks."""
        if self.universe is None:
            return markets
        us = markets.get("US")
        rows = list(us.rows) if us else []
        seen = {row.symbol for row in rows}
        known = {row.symbol: index for index, row in enumerate(rows)}
        for info in self.universe.all():
            # The curated list also carries a few non-US symbols used by the
            # watchlist; they belong to their own venue, not the US directory.
            if info.market != "US":
                continue
            index = known.get(info.symbol)
            if index is not None:
                rows[index] = replace(
                    rows[index],
                    sector=rows[index].sector or info.sector,
                    industry=rows[index].industry or info.industry,
                    category=rows[index].category or info.category,
                )
            elif info.symbol not in seen:
                rows.append(info)
                seen.add(info.symbol)
        rows.sort(key=lambda row: (-(row.market_cap or 0), row.symbol))
        markets["US"] = MarketDirectory(
            market="US",
            label=us.label if us else MARKET_LABELS["US"],
            generated_at=us.generated_at if us else None,
            rows=rows,
        )
        return markets

    # --------------------------------------------------------------------- read
    def markets(self) -> list[dict[str, Any]]:
        self._load()
        assert self._markets is not None
        return [self._markets[code].as_dict() for code in MARKET_ORDER if code in self._markets]

    def market(self, code: str) -> MarketDirectory | None:
        self._load()
        assert self._markets is not None
        return self._markets.get(code.upper())

    def get(self, symbol: str) -> SymbolInfo | None:
        self._load()
        return self._by_symbol.get(symbol.upper())

    def list(
        self,
        market: str,
        *,
        kind: str | None = None,
        query: str = "",
        limit: int = 1000,
        offset: int = 0,
    ) -> tuple[int, list[SymbolInfo]] | None:
        """Filtered page of one market, or ``None`` for a market we do not serve."""
        info = self.market(market)
        if info is None:
            return None
        rows = info.rows
        kind = (kind or "").strip().lower()
        needle = (query or "").strip().upper()
        if kind:
            rows = [row for row in rows if row.type == kind]
        if needle:
            rows = [
                row
                for row in rows
                if needle in row.symbol.upper() or needle in row.name.upper()
            ]
        return len(rows), rows[offset : offset + limit]

    def search(self, query: str, *, limit: int = 20) -> list[SymbolInfo]:
        """Ranked matches across every venue, best first."""
        self._load()
        needle = (query or "").strip().upper()
        if not needle:
            return []
        scored: list[tuple[int, SymbolInfo]] = []
        for row in self._by_symbol.values():
            score = _score(row, needle)
            if score is not None:
                scored.append((score, row))
        scored.sort(key=lambda item: (item[0], -(item[1].market_cap or 0), item[1].symbol))
        return [row for _score_value, row in scored[: max(1, limit)]]


__all__ = ["DIRECTORY_DIR", "MARKET_LABELS", "MARKET_ORDER", "Directory", "MarketDirectory"]
