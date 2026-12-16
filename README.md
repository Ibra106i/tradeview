# Tradeview

**My personal, Rust-optimized alternative to TradingView.**

A self-hosted trading terminal for US, German, UK, Hong Kong, Pakistani and
Taiwanese equities — pro charts, a multi-exchange screener, market breadth,
news, alerts, and a native market-data spine that serves the same JSON as the
Python app in a fraction of the time.

Free delayed data, no paid APIs, no API keys required. Built because a charting
terminal should open instantly and keep 13,000 listings browsable in-process
instead of shipping a 1.4 MB JSON blob to the browser per market tab.

![Tradeview desktop](docs/tradeview-desktop.png)

`Rust 1.8x` · `Python 3.11+` · `FastAPI · axum` · `MIT`

## Why this exists

TradingView is excellent and closed. This is the version I actually want to run
locally: my own data cache, my own watchlists, my own UI, and a backend I can
measure. The Rust binary was not a rewrite for its own sake — profiling showed
the bottleneck was pandas decoding parquet out of the cache, so the fast path
replaced exactly that and stayed byte-compatible with the Python API.

| Measurement (same machine, same `data/`) | Python | Rust | Ratio |
| --- | --- | --- | --- |
| Boot to first `200 /health` | 840–1034 ms | **21 ms** | ~45× |
| Cold boot + first `/history?tf=1d` | 4.47 s | **9.7 ms** | ~460× |
| Cached `/history?tf=1d` p50 | 210 ms | **2.7 ms** | ~78× |
| Cached `/history?tf=1h` p50 | 29.9 ms | **0.8 ms** | ~37× |
| Cached `/quote` p50 | 2.2 ms | **0.45 ms** | ~5× |
| `1d` history over the wire (gzip) | — | **33.9 KB** | 8.7× smaller |

Structural parity: **29/29** endpoint shapes identical between the two servers,
value parity on **31** endpoints. Byte-identical JSON on 17 of 18 representative
endpoints (timestamps normalized; the 18th is live breaker state, not schema).
Method and the remaining eight risks: [`docs/rust-rewrite-review.md`](docs/rust-rewrite-review.md).

## What it does

- **Chart engine** — candles, hollow candles, OHLC bars, line, area and Heikin
  Ashi; volume, SMA 20/50, EMA 21, Bollinger Bands, session VWAP, RSI 14 and
  MACD panes; log scale; split/dividend adjustment toggle; compare overlay.
  Timeframes from 1 minute to daily, plus weekly and monthly bars aggregated
  from daily history in the browser.
- **Drawings** — trend lines, horizontal levels, rectangles, Fibonacci
  retracement and a measure tool, saved per symbol/timeframe, plus PNG export.
- **Navigation** — command palette (`⌘K` / `Ctrl K`), keyboard shortcuts, and
  symbol search across 7.5k US, 2.4k Xetra and 3.4k LSE listings plus a live
  Yahoo fallback.
- **Watchlists** — multiple lists, add/remove/rename/delete, server-backed with a
  local fallback, quote polling, and an optional Alpaca feed.
- **Markets** — index cards and sector heatmaps using real tradable ETF proxies,
  gainers/losers/most-active screens, per-venue session clocks.
- **Screener** — every US, Xetra and LSE listing in one table with market tabs;
  filter by type, sector, currency and text; sort by market cap, change or name;
  CSV export; on-demand quotes.
- **News & alerts** — per-symbol and market headlines, plus server-side price
  alerts stored in SQLite and evaluated on the server, so a level can fire with
  no browser tab open. Delivery is in-app; there is no email or push channel.
- **Paper trading** — your own simulated account in local SQLite: market, limit,
  stop and stop-limit orders, bracket take-profit/stop-loss exits that cancel
  each other (OCO), deposits and withdrawals, one-click position close,
  average-cost P&L, a daily equity curve and honest stats. A TradingView-style
  dock under the chart carries Positions / Orders / History plus Buy/Sell in the
  chart header, and open positions draw their entry, TP and SL on the price
  axis. Fills are the delayed quote plus modelled slippage, gated by the venue
  session, and the UI says `simulated` everywhere.
- **UI** — gold / black / forest-green / white liquid-glass design, responsive
  from phone to widescreen, keyboard and screen-reader friendly.

## Markets

| Code | Venue | Listings | Session |
| --- | --- | --- | --- |
| `US` | NYSE · Nasdaq · AMEX (no OTC) | 7,507 | 09:30–16:00 ET |
| `DE` | Xetra only (no Frankfurt floor) | 2,384 | 09:00–17:30 CET |
| `L` | London Stock Exchange (no CXE) | 3,429 | 08:00–16:30 GMT |
| `HK` | HKEX | on demand | 09:30–16:00 HKT |
| `KA` | Pakistan Stock Exchange | on demand | 09:30–15:30 PKT |
| `TW` | Taiwan Stock Exchange | on demand | 09:00–13:30 CST |

The US, Xetra and LSE directories are a Yahoo snapshot committed to the repo, so
browsing works offline. HK, PSX and TW are served through live lookup. Regenerate
the snapshot with `scripts/build_directory.py`.

## Stack

Python 3.11+ · FastAPI · uvicorn · httpx · pydantic v2 · pandas · pyarrow ·
sqlite3 · yfinance · Rust 1.8x · axum · tokio · serde · parquet — frontend is
plain ES-module JavaScript and Canvas, no build step.

## Setup

```bash
git clone https://github.com/Ibra106i/tradeview.git
cd tradeview
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
cp .env.example .env        # optional: no keys needed to start
```

Windows:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy .env.example .env
```

All paths go through `pathlib`, so the same code runs on both platforms.
`data/` (parquet + sqlite) is created on first run and is gitignored.

## Run

```bash
.venv/bin/python -m uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000/>. Runs with **no API keys**: yfinance is the primary
provider, Alpaca registers as disabled and is skipped.

### Rust fast path (recommended)

The same API and the same `data/` directory are served by a native binary. It
boots in milliseconds, keeps decoded candles in memory keyed by file mtime, and
gzips JSON. The Python app stays fully runnable, so you can switch back any time.

```bash
source "$HOME/.cargo/env"
cargo build --release
PORT=8000 WEB_DIR=app/web DATA_DIR=data ./target/release/tradeview
```

`WEB_DIR` and `DATA_DIR` resolve relative to the current directory. Other knobs:
`HOST`, `QUOTE_CACHE_SECONDS` (10), `QUOTE_STALE_SECONDS` (900),
`HTTP_TIMEOUT_SECONDS` (20), `TV_PERSIST_CANDLES` (true), `TV_QUOTE_CONCURRENCY` (6).

Run both at once to check parity:

```bash
.venv/bin/python -m uvicorn app.main:app --port 8000 &
PORT=8001 WEB_DIR=app/web DATA_DIR=data ./target/release/tradeview &
.venv/bin/python scripts/parity_report.py     # must print PASS (0 endpoints differ)
```

## Deploy

The terminal can be published as one container with a private login. A
`Dockerfile` and `fly.toml` are in the repo; `python -m scripts.serve` is the
production entry point and refuses a public bind without `TRADEVIEW_ACCESS_TOKEN`.

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'   # script token
fly launch --no-deploy
fly volumes create tradeview_data --size 1 --region <region>
fly secrets set TRADEVIEW_ACCESS_TOKEN=<token>
fly deploy
```

Everything — chart, REST API and MCP at `/mcp` — sits behind that token. Browsers
do not type it: the sign-in page shows two profiles, **Ibrahim** and **Johnny**.
Each is claimed once with a username and password, then that password is used
every visit. Each profile gets its own `$100,000` paper account and its own
watchlists, alerts and settings; market data is shared. Scripts, curl and MCP
keep using `Authorization: Bearer` and act as `TRADEVIEW_API_PROFILE`
(`ibrahim` by default) — see [`docs/deploy.md`](docs/deploy.md).

## MCP server

`tradeview-mcp` exposes the terminal to Claude, Codex, Cursor and other MCP
clients with **25 TradingView-compatible tool names** plus eight simulated paper
tools, `list_markets` and `run_indicator` — 35 tools in total. It proxies the
running API at `TRADEVIEW_BASE_URL` (`http://127.0.0.1:8000` by default); start
the terminal first. Market data is delayed, paper trading is simulated, and
alerts can deliver in-app, by email (server SMTP) or by webhook. The 13 TradingView capabilities with no local
source return an honest `not_supported` answer instead of invented data.

```bash
.venv/bin/python -m pip install -e ".[mcp]"
# Start the terminal in another shell (see below: keep it alive): uvicorn app.main:app --port 8000
.venv/bin/tradeview-mcp                 # stdio, read tools only
.venv/bin/tradeview-mcp --allow-writes  # register watchlist, paper and alert writes
```

The MCP server is only a proxy; it does no data work itself. The FastAPI
terminal has to be running first or every tool answers `terminal_not_running`.
That error names the port the client is actually dialling, which is the port to
start — not necessarily 8000.

To keep the terminal alive after the shell that started it goes away, detach it.
A plain `&` job dies with its parent shell (and an MCP client that spawns the
terminal as a child sees `terminal_not_running` the moment that job is reaped):

```bash
setsid .venv/bin/uvicorn app.main:app --port 8000 \
  --log-level warning > /tmp/tradeview-terminal.log 2>&1 < /dev/null &
curl -fsS http://127.0.0.1:8000/health   # {"status":"ok"} when it is up
```

Client snippets (use absolute paths). The config *shape* differs per client —
`mcpServers` is Claude Desktop/Cursor, `mcp.servers` is OpenCode, `[mcp_servers]`
is Codex. Check the client's own docs rather than assuming.

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "tradeview": {
      "command": "/absolute/path/to/tradeview/.venv/bin/python",
      "args": ["-m", "app.mcp.server"],
      "env": { "TRADEVIEW_BASE_URL": "http://127.0.0.1:8000" }
    }
  }
}
```

**Claude Code:**

```bash
claude mcp add tradeview -- /absolute/path/to/tradeview/.venv/bin/python -m app.mcp.server
```

**Codex** (`~/.codex/config.toml`):

```toml
[mcp_servers.tradeview]
command = "/absolute/path/to/tradeview/.venv/bin/python"
args = ["-m", "app.mcp.server"]
```

**Cursor** (`.cursor/mcp.json`): same `mcpServers` object as Claude Desktop.

**OpenCode** (`~/.config/opencode/opencode.json`, or the path its
`XDG_CONFIG_HOME` points at). Note `mcp.servers`, `type: "local"`, `command` as
an argument array, and `environment` rather than `env`:

```json
{
  "mcp": {
    "servers": {
      "tradeview": {
        "type": "local",
        "command": ["/absolute/path/to/tradeview/.venv/bin/tradeview-mcp"],
        "environment": { "TRADEVIEW_BASE_URL": "http://127.0.0.1:8000" }
      }
    }
  }
}
```

`opencode mcp list` should show `tradeview` connected. Most clients only read
their config at startup, so restart the client (or use its reload command) before
the tools appear in a session.

Writes stay off unless `--allow-writes` or `TRADEVIEW_MCP_ALLOW_WRITES=true` is
set. Other limits: `TRADEVIEW_MCP_MAX_NOTIONAL` (25000), `TRADEVIEW_MCP_MAX_ROWS`
(5000), `TRADEVIEW_MCP_MAX_BYTES` (262144), `TRADEVIEW_MCP_RPS` (5), and
`TRADEVIEW_MCP_AUDIT` (`data/mcp-audit.jsonl`, hashed arguments). For Streamable
HTTP, pass `--transport http --port 8765`; binding a non-loopback address
requires `TRADEVIEW_MCP_TOKEN`, and the endpoint is `/mcp` with
`Authorization: Bearer <token>`. Full catalog and design notes:
[`docs/mcp-server-plan.md`](docs/mcp-server-plan.md).

## Project layout

```
app/                 Python API
  api/               route modules
  providers/         yfinance, Alpaca, circuit breaker, registry
  services/          history, quotes, directory, markets, calendar
  storage/           parquet candle store, SQLite state
  web/               the terminal (no bundler)
crates/tv-core/      shared types: Symbol, Timeframe, Candle, Quote
crates/tv-server/    axum server: router, parquet cache, directory, providers
scripts/             directory build, backfill, latency, parity, coverage repair
tests/               pytest suite (no live network)
docs/                rewrite review, plan, screenshot
```

## Endpoints

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/` | Tradeview terminal |
| GET | `/static/*` | frontend assets |
| GET | `/health` | `{"status":"ok"}` |
| GET | `/health/providers` | breaker state, last error, capabilities per provider |
| GET | `/history?symbol=AAPL&tf=1d&start=...&end=...&adjusted=true` | cache-first, gap fill |
| GET | `/quote?symbol=AAPL` | delayed quote, `stale=true` if served from cache |
| GET | `/quotes?symbols=AAPL,SPY,QQQ` | batch quotes (max 100) |
| GET | `/market/status` | session clock (pre / open / post / closed), `?market=DE` |
| GET | `/market/movers` | gainers, losers, most active |
| GET | `/market/sectors` | sector heatmap + index proxies |
| GET | `/symbols` | curated US stock/ETF universe |
| GET | `/symbols?market=DE&q=siemens` | exchange directory page, `US`/`DE`/`L` |
| GET | `/symbols/markets` | directory markets with labels and counts |
| GET | `/symbols/search?q=nvidia` | search across every venue (live fallback) |
| GET | `/symbols/{symbol}` | universe or directory metadata |
| GET | `/profile/{symbol}` | company/ETF profile and fundamentals |
| GET | `/news?symbol=AAPL` | headlines (market-wide without symbol) |
| GET/POST/PATCH/DELETE | `/watchlists…` | lists and items, SQLite-backed |
| GET | `/paper/account` | cash, equity, day P&L, positions (simulated) |
| POST | `/paper/account` | create the account, `{"starting_cash": 100000}` |
| POST | `/paper/account/reset` | `{"confirm": true}`, keeps watchlists |
| GET/POST | `/paper/account/funds` | deposits/withdrawals and their history |
| POST | `/paper/orders` | market/limit/stop/stop_limit, qty or notional, optional `take_profit`/`stop_loss` |
| POST | `/paper/positions/{symbol}/close` | market-sell the whole position, cancelling its exits |
| GET/DELETE | `/paper/orders[/{id}]` | list, inspect or cancel working orders |
| GET | `/paper/positions` · `/paper/fills` | ledger views |
| GET | `/paper/performance?window=1m` | equity curve, win rate, drawdown |

Timeframes: `1m`, `5m`, `15m`, `30m`, `1h`, `1d`, `1w`, `1M`. Symbols must match
`^[A-Z0-9.\-^]{1,12}$` (lowercase is uppercased). All timestamps are UTC ISO-8601.

Errors are JSON: `{"detail": {"code": "...", "message": "..."}}` (HTTPException)
or `{"error": {"code": "...", "message": "..."}}` (registry-level 503).

## Storage

```
data/
  candles/{SYMBOL}/{timeframe}.parquet          # ts, open, high, low, close, volume, provider
  candles/{SYMBOL}/{timeframe}.coverage.json    # ranges already requested upstream
  corporate_actions.parquet                     # symbol, ts, action_type, ratio, cash_amount, provider
  state.db                                      # provider_health only (system-level)
  accounts.db                                   # the two profiles' usernames + scrypt digests
  profiles/ibrahim.db                           # owner: watchlists, alerts, paper_* ledger
  profiles/johnny.db                            # guest: same tables, separate file
app/data/universe.json                          # curated US stocks + ETFs
app/data/directory/{us,de,l}.json               # full exchange listings (script-built)
```

The Python app is the one with profiles and password sign-in. The Rust binary is
a local data server: it still reads `state.db` for watchlists and does not
implement the two-profile split, so it is not the surface to deploy publicly.

Raw prices are never overwritten with adjusted values; daily bars are stamped at
venue-local midnight, merging dedupes on the venue trading day, and every write is
atomic (temp file + `os.replace`).

## Tests

```bash
.venv/bin/python -m pytest        # Python: 376 passed, 1 skipped
cargo test                        # Rust: 23 passed
cargo clippy -- -D warnings
```

No live network calls: HTTP is mocked with `httpx.MockTransport`, yfinance is
monkeypatched. Covers provider normalization, cache idempotency, gap-only
fetching, split adjustment on raw data, directory paging and venue detection, API
routes, calendars and the breaker lifecycle (open → fallback → half-open → recovery).

## Providers

- **yfinance** — unofficial Yahoo wrapper, no keys. Intraday depth is shallow.
  All exceptions convert to `ProviderError`; blocking calls run in a thread.
- **Alpaca** — REST via httpx (no SDK), free Basic plan: IEX feed, history since
  2016, latest 15 minutes blocked, 200 req/min token bucket. Disabled
  automatically when `ALPACA_KEY_ID`/`ALPACA_SECRET` are unset.

## Roadmap

- [x] Python data spine, cache-first history, provider fallback
- [x] Multi-exchange directory + screener
- [x] Rust backend at full API parity
- [x] **Paper trading** — account, orders, positions, P&L and a personal
      dashboard ([plan and limits](docs/paper-trading-plan.md))
- [ ] Rust port of the paper engine with parity fixtures
- [x] **MCP server** so other AI agents can read the terminal and trade the
      simulated book, with TradingView-compatible tool names
      ([plan](docs/mcp-server-plan.md))
- [ ] Multi-currency paper accounting (Xetra/LSE positions)
- [ ] Leptos/Wasm UI (deferred: the browser was never the bottleneck)

## Notes & limits

- Quotes are **delayed** free data and every surface says so.
- Intraday depth is provider-limited; charts show `partial coverage` when a range
  is not fully cached.
- Alerts are stored and evaluated on the server, so they fire with no tab open.
  Delivery channels are in-app, email (SMTP settings on the server) and webhook
  (URL per alert), with a delivery log and retries. Drawings sync to the profile
  database and stay cached in the browser (localStorage).
- Paper trading is a **simulation over delayed quotes**. It never contacts a
  broker, needs no keys, and its fills are the last delayed price plus 5 bps of
  modelled slippage — not real executions. Nothing in Tradeview is investment
  advice. It does not place real orders.

See [`NOTES.md`](NOTES.md) for Alpaca research, design rationale and assumptions.

## License

MIT © Ibra106i
