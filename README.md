# Trading Terminal — Phase 1 Backend

Headless FastAPI backend for a US-equity trading terminal built on free data.
It caches raw candles in parquet, applies split/dividend adjustment at read time,
and falls back across providers behind per-provider circuit breakers.

No frontend, no websockets, no auth, no paid APIs.

## Stack

Python 3.11+ · FastAPI · uvicorn · httpx · pydantic v2 · pandas · pyarrow ·
duckdb (declared, unused in Phase 1) · sqlite3 (stdlib) · yfinance

## Setup

Linux / macOS:

```bash
cd terminal
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
cp .env.example .env        # optional: no keys needed to start
```

Windows (PowerShell):

```powershell
cd terminal
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy .env.example .env
```

All paths go through `pathlib`, so the same code runs on both platforms.
`data/` (parquet + sqlite) is created on first run and is gitignored.

## Run

```bash
.venv/bin/python -m uvicorn app.main:app --reload
# Windows: .venv\Scripts\python -m uvicorn app.main:app --reload
```

Runs with **no API keys**: yfinance is the primary provider, Alpaca registers as
disabled and is skipped.

## Endpoints

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/health` | `{"status":"ok"}` |
| GET | `/health/providers` | breaker state, last error, capabilities per provider |
| GET | `/history?symbol=AAPL&tf=1d&start=...&end=...&adjusted=true` | cache-first, gap fill |
| GET | `/quote?symbol=AAPL` | delayed quote, `stale=true` if served from cache |
| GET | `/watchlists` | all watchlists with items |
| POST | `/watchlists` | `{"name": "momo"}` |
| POST | `/watchlists/{id}/items` | `{"symbol": "AAPL"}` |
| DELETE | `/watchlists/{id}/items/{symbol}` | removes one item |

Timeframes: `1m`, `5m`, `15m`, `1h`, `1d`. Symbols must match `^[A-Z.\-]{1,10}$`
(lowercase is uppercased for you). All timestamps are UTC ISO-8601.

Errors are JSON: `{"detail": {"code": "...", "message": "..."}}` (HTTPException) or
`{"error": {"code": "...", "message": "..."}}` (registry-level 503).

```bash
curl "http://127.0.0.1:8000/history?symbol=AAPL&tf=1d&adjusted=true"
curl "http://127.0.0.1:8000/quote?symbol=AAPL"
curl "http://127.0.0.1:8000/health/providers"
```

## Backfill

```bash
.venv/bin/python -m scripts.backfill AAPL MSFT --tf 1d --years 5
.venv/bin/python -m scripts.backfill AAPL --tf 5m --years 1   # cron-friendly
```

Prints rows added per symbol. Intraday history on free sources is short
(~7 days for 1m, ~60 days for 5m/15m/1h), so schedule intraday backfills
repeatedly — the local cache is what accumulates.

## Storage layout

```
data/
  candles/{SYMBOL}/{timeframe}.parquet          # ts, open, high, low, close, volume, provider
  candles/{SYMBOL}/{timeframe}.coverage.json    # ranges already requested upstream
  corporate_actions.parquet                     # symbol, ts, action_type, ratio, cash_amount, provider
  state.db                                      # watchlists, watchlist_items, provider_health
```

Raw prices are never overwritten with adjusted values; merging dedupes on `ts`
and writes atomically (temp file + `os.replace`).

## Tests

```bash
.venv/bin/python -m pytest
```

No live network calls: HTTP is mocked with `httpx.MockTransport`, yfinance is
monkeypatched. Covers provider normalization, cache idempotency, gap-only fetching,
split adjustment on raw data, and the breaker lifecycle (open → fallback →
half-open → recovery).

## Providers

* **yfinance** — unofficial Yahoo wrapper, no keys. Intraday depth is shallow.
  All exceptions are converted to `ProviderError`; blocking calls run in a thread.
* **Alpaca** — REST via httpx (no SDK), free "Basic" plan: IEX feed, history since
  2016, latest 15 minutes blocked, 200 req/min enforced by a token bucket.
  Disabled automatically when `ALPACA_KEY_ID`/`ALPACA_SECRET` are unset.

See `NOTES.md` for the Alpaca research, design rationale and every assumption.
