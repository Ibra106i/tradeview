"""Build the per-market symbol directory used by `/symbols?market=…`.

Yahoo's screener can enumerate every equity on an exchange, which no static list
in this repo could. One request returns 250 rows. Hong Kong and Taiwan need more
pages; Pakistan is not in Yahoo's screener at all and is read from the PSX data
portal's instrument master instead.

    .venv/bin/python scripts/build_directory.py            # all markets
    .venv/bin/python scripts/build_directory.py --market DE
    .venv/bin/python scripts/build_directory.py --dry-run

Output: ``app/data/directory/{us,de,l,hk,tw,ka}.json`` — same row shape as
``app/data/universe.json`` so both servers deserialize one struct.

Only real exchange listings are included:

* US  — Nasdaq (NMS/NGM/NCM), NYSE (NYQ), NYSE Arca (PCX), NYSE American (ASE),
        Cboe BZX (BTS). OTC/pink-sheet tickers (PNK) are excluded.
* DE  — Xetra (GER). The ``.F`` Frankfurt floor duplicates are excluded.
* L   — London Stock Exchange (LSE). Cboe UK (CXE) is excluded.
* HK  — Hong Kong Stock Exchange (HKG).
* TW  — Taiwan Stock Exchange (TAI).
* KA  — Pakistan Stock Exchange. Debt instruments are excluded; the portal has
        no market cap, so rows sort by symbol.

Everything else on Yahoo (Toronto, Amsterdam, Stuttgart, …) is out of scope for
the app's six venues and would only add rows whose quotes cannot be charted.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "app" / "data" / "directory"
PAGE = 250
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Tradeview/0.3"

# market code -> (label, [(yahoo exchange code, display name)], sort note)
VENUES: dict[str, tuple[str, list[tuple[str, str]]]] = {
    "US": (
        "United States",
        [
            ("NMS", "NASDAQ"),
            ("NGM", "NASDAQ"),
            ("NCM", "NASDAQ"),
            ("NYQ", "NYSE"),
            ("PCX", "NYSE Arca"),
            ("ASE", "NYSE American"),
            ("BTS", "Cboe BZX"),
        ],
    ),
    "DE": ("Germany (Xetra)", [("GER", "XETRA")]),
    "L": ("United Kingdom (LSE)", [("LSE", "LSE")]),
    "HK": ("Hong Kong (HKEX)", [("HKG", "HKEX")]),
    "TW": ("Taiwan (TWSE)", [("TAI", "TWSE")]),
}

# Pakistan has no row on Yahoo's screener (the exchange exists for quotes, but
# enumeration returns total=0), so its list comes from the PSX data portal.
PSX_MARKET = "KA"
PSX_BASE = "https://dps.psx.com.pk"
PSX_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def _opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor()
    )
    opener.addheaders = [("User-Agent", USER_AGENT)]
    return opener


def _crumb(opener: urllib.request.OpenerDirector) -> str:
    # fc.yahoo.com sets the consent cookie the crumb endpoint requires.
    try:
        opener.open("https://fc.yahoo.com", timeout=30).read()
    except urllib.error.HTTPError:
        pass
    with opener.open("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=30) as response:
        crumb = response.read().decode().strip()
    if not crumb:
        raise RuntimeError("Yahoo returned an empty crumb (consent cookie missing)")
    return crumb


def _post(
    opener: urllib.request.OpenerDirector,
    crumb: str,
    exchange: str,
    offset: int,
    attempts: int = 4,
) -> dict:
    body = {
        "size": PAGE,
        "offset": offset,
        "sortField": "intradaymarketcap",
        "sortType": "DESC",
        "quoteType": "EQUITY",
        "query": {
            "operator": "AND",
            "operands": [{"operator": "eq", "operands": ["exchange", exchange]}],
        },
        "userId": "",
        "userIdType": "guid",
    }
    url = (
        "https://query1.finance.yahoo.com/v1/finance/screener"
        f"?crumb={crumb}&lang=en-US&region=US"
    )
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    for attempt in range(attempts):
        try:
            with opener.open(request, timeout=60) as response:
                payload = json.load(response)
            result = (payload.get("finance") or {}).get("result")
            if not result:
                raise RuntimeError(f"empty screener payload: {json.dumps(payload)[:200]}")
            return result[0]
        except (urllib.error.URLError, TimeoutError, RuntimeError) as exc:
            if attempt == attempts - 1:
                raise
            wait = 2 ** (attempt + 1)
            print(f"    retry {exchange}@{offset} in {wait}s: {exc}", file=sys.stderr)
            time.sleep(wait)
    raise AssertionError("unreachable")


def _name(raw: dict) -> str:
    long_name = (raw.get("longName") or "").strip()
    if long_name:
        return long_name
    # Xetra short names are padded and end with a share-class marker ("R").
    short = (raw.get("shortName") or "").strip()
    return short.rstrip(" R") or str(raw.get("symbol", ""))


def _row(raw: dict, display: str) -> dict | None:
    symbol = (raw.get("symbol") or "").strip().upper()
    if not symbol:
        return None
    market_cap = raw.get("marketCap")
    return {
        "symbol": symbol,
        "name": _name(raw),
        "type": "stock",
        "exchange": display,
        "sector": raw.get("sector"),
        "industry": None,
        "category": None,
        "market_cap": int(market_cap) if isinstance(market_cap, (int, float)) else None,
        "currency": raw.get("currency") or "USD",
    }


def _psx_rows() -> list[dict]:
    """PSX instrument master. The portal guards data routes with a rotating key."""
    opener = _opener()
    opener.addheaders = [("User-Agent", PSX_UA)]
    with opener.open(f"{PSX_BASE}/", timeout=45) as response:
        html = response.read().decode("utf-8", "replace")
    match = re.search(r'"_k"\s*:\s*"([^"]+)"', html)
    if not match:
        raise RuntimeError("PSX portal did not expose its request key")
    headers = {
        "User-Agent": PSX_UA,
        "X-Requested-With": "XMLHttpRequest",
        "X-Req-Id": match.group(1),
        "Accept": "application/json",
    }
    request = urllib.request.Request(f"{PSX_BASE}/symbols", headers=headers)
    with opener.open(request, timeout=45) as response:
        payload = json.load(response)
    if not isinstance(payload, list):
        raise RuntimeError(f"PSX returned {type(payload).__name__}, expected a list")

    rows: list[dict] = []
    for raw in payload:
        if raw.get("isDebt"):
            continue
        symbol = str(raw.get("symbol") or "").strip().upper()
        name = str(raw.get("name") or "").strip()
        if not symbol:
            continue
        # Temporary rights and term-finance certificates are not chartable
        # equities; the portal lists them beside ordinary shares.
        lowered = name.lower()
        if "(right" in lowered or "tfc" in lowered:
            continue
        sector = str(raw.get("sectorName") or "").strip().title() or None
        rows.append(
            {
                "symbol": f"{symbol}.{PSX_MARKET}",
                "name": name or symbol,
                "type": "etf" if raw.get("isETF") else "stock",
                "exchange": "PSX",
                "sector": sector,
                "industry": None,
                "category": None,
                "market_cap": None,
                "currency": "PKR",
            }
        )
    rows.sort(key=lambda row: row["symbol"])
    return rows


def build(market: str, dry_run: bool) -> int:
    if market == PSX_MARKET:
        label = "Pakistan (PSX)"
        rows = _psx_rows()
        print(f"{market}: {len(rows)} listings from the PSX portal")
    else:
        label, exchanges = VENUES[market]
        opener = _opener()
        crumb = _crumb(opener)
        seen: dict[str, dict] = {}

        for code, display in exchanges:
            offset = 0
            total = None
            while True:
                result = _post(opener, crumb, code, offset)
                quotes = result.get("quotes") or []
                total = result.get("total", total)
                for raw in quotes:
                    row = _row(raw, display)
                    if row is not None:
                        seen.setdefault(row["symbol"], row)
                print(
                    f"  {market}/{code:4s} offset={offset:5d} "
                    f"+{len(quotes):3d} kept={len(seen):5d}/{total}",
                    flush=True,
                )
                offset += PAGE
                if not quotes or offset >= int(total or 0):
                    break
                time.sleep(0.3)

        rows = sorted(
            seen.values(), key=lambda row: (-(row["market_cap"] or 0), row["symbol"])
        )
        print(f"{market}: {len(rows)} listings")
    if dry_run:
        return len(rows)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "market": market,
        "label": label,
        "source": "Yahoo Finance screener (quoteType=EQUITY, by exchange)",
        "count": len(rows),
        "symbols": rows,
    }
    path = OUT_DIR / f"{market.lower()}.json"
    path.write_text(json.dumps(payload, separators=(",", ":")))
    print(f"wrote {path} ({path.stat().st_size / 1024:.0f} KB)")
    return len(rows)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--market", choices=sorted({*VENUES, PSX_MARKET}), action="append"
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    for market in args.market or sorted({*VENUES, PSX_MARKET}):
        build(market, args.dry_run)


if __name__ == "__main__":
    main()
