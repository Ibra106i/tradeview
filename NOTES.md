# NOTES

Phase 1 backend only. Every ambiguity below was resolved by picking the simplest
option that satisfies the spec; nothing else was added.

---

## 1. Alpaca free tier — findings before coding

Checked against Alpaca's own docs on 2026-11-21:

| Fact | Free "Basic" plan |
| --- | --- |
| Price | $0 |
| Equities real-time feed | **IEX only** (`wss://stream.data.alpaca.markets/v2/iex`) |
| IEX coverage | ~2.5% of consolidated US equity volume |
| Historical depth | Since **2016** |
| Recent data | **Latest 15 minutes unavailable** on historical endpoints |
| REST rate limit | **200 requests/minute** per account (429 on excess) |
| SIP / all-exchange data | Requires Algo Trader Plus ($99/mo) — out of scope |
| Corporate actions | Available on free plan (`/v1/corporate-actions`) |

Sources: `docs.alpaca.markets/docs/market-data`, `docs.alpaca.markets/docs/market-data-faq`,
`alpaca.markets/data`.

How the provider reflects this:

* `feed=iex` is hardcoded from `ALPACA_FEED` (default `iex`); SIP is never requested.
* `adjustment=raw` is sent so Alpaca never pre-adjusts bars — raw data only.
* Historical bars use `/v2/stocks/{symbol}/bars` with `page_token` pagination.
* A token bucket (`TokenBucket`, 200/min default from `ALPACA_RATE_LIMIT_PER_MINUTE`)
  is acquired before every REST call, including each pagination page.
* Quotes come from `/v2/stocks/{symbol}/snapshot` and are flagged `is_delayed=True`.
* Missing `ALPACA_KEY_ID`/`ALPACA_SECRET` sets `enabled = False`; the registry skips
  the provider. Nothing crashes and no HTTP client is created.

**Not verified live:** every Alpaca code path. No API keys are available in this
environment, so Alpaca is covered only by mocked-HTTP unit tests. The endpoint
shapes used (`/v2/stocks/{symbol}/bars`, `/snapshot`, `/v1/corporate-actions`) come
from the docs above, not from a live response.

---

## 2. Assumptions

1. **`duckdb` is a declared dependency but unused in Phase 1.** It is in the
   allowed stack; no Phase 1 requirement needs an analytical engine, and
   introducing one would be an unrequested feature.
2. **A coverage ledger exists** (`data/candles/{symbol}/{tf}.coverage.json`).
   Without it, idempotency breaks whenever a provider legitimately returns fewer
   bars than requested (weekends, holidays, not-yet-listed symbols, the
   still-forming last bar). The ledger records ranges already requested upstream;
   gap computation subtracts them. It is derived state and safe to delete (deleting
   it only causes a re-fetch).
3. **Gap detection uses timestamp spacing, not a trading calendar.**
   * 1m: hole when consecutive cached bars are 2–20 minutes apart
   * 5m: 11–60 minutes
   * 15m: 31 minutes – 2 hours
   * 1h: 2–4 hours
   * 1d: hole when consecutive bars are more than 4 calendar days apart, so
     Friday→Monday and holiday bridges are not treated as missing data.
   Larger intraday gaps are assumed to be market closures, not holes. Consequence:
   a single missing daily bar is only noticed if it leaves a >4 day hole; whole
   market closures are never re-requested.
4. **Idempotency versus new bars.** A second call with the *same* `start`/`end`
   makes zero upstream calls. If `end` moves forward (the `/history` default is
   "now"), only the newly elapsed slice is fetched — that is new data, not a
   refetch. Extensions shorter than one bar (the still-forming bar) are skipped.
5. **`is_delayed`** is a provider-level flag: both free sources are delayed, so
   returned candles and quotes carry `is_delayed=True` (yfinance candles are marked
   `False` because a settled historical bar is not "delayed"). The flag is set by
   each provider; it is not inferred from timestamps.
6. **Daily bar timestamps** come from Yahoo as exchange-midnight (America/New_York)
   and are converted to UTC, so an AAPL daily bar can be `2026-11-20T05:00:00+00:00`
   in winter. All API timestamps are UTC ISO-8601.
7. **Naive datetimes in requests are assumed UTC** (never stored naive). Symbols are
   uppercased then validated against `^[A-Z.\-]{1,10}$`.
8. **Split adjustment**: `ratio` is "new shares per old share" (2.0 = 2-for-1).
   Bars strictly before the ex-date get `price / ratio` and `volume * ratio`.
   Reverse splits fall out naturally (ratio < 1).
9. **Dividend adjustment** is the standard approximation:
   `factor = (prev_adjusted_close - cash) / prev_adjusted_close`, applied to bars
   strictly before the ex-date. It is not a total-return series and does not model
   withholding tax or dividend reinvestment.
10. **Corporate actions are fetched lazily**, at most once per symbol per process
    per 24 hours, and stored in `data/corporate_actions.parquet`. `adjusted=false`
    requests never trigger an actions fetch. Actions are applied from the full
    stored history, so a very old requested range is still adjusted correctly.
11. **Chains are config-driven** per capability (`PROVIDER_CHAIN`, plus
    `PROVIDER_CHAIN_CANDLES/QUOTE/ACTIONS`). Default `yfinance,alpaca`: yfinance
    needs no keys, so a keyless install is immediately useful. Providers whose
    timeframe set does not cover the request are skipped, not counted as failures.
12. **Circuit breaker** is in-memory per process (3 consecutive failures → open,
    60 s cooldown → one half-open trial). Transitions are also written to
    `provider_health` in sqlite, but the sqlite rows are a log, not the source of
    truth for gating (a restart resets breakers).
13. **Stale serving**: if some gap fetches fail but cached data exists, the response
    is served from cache with `stale=true` (plus HTTP 200) rather than failing. Only
    a completely empty cache plus upstream failure produces HTTP 503.
14. **API `/history` returns the entire requested slice** (no pagination/limit);
    the response includes `count` so a client can decide. `start` defaults to
    `end - timeframe.default_span_days` (5/20/40/60/730 days for 1m/5m/15m/1h/1d).
15. **`end` is inclusive** for the returned slice. Providers' own end semantics
    differ slightly (yfinance treats `end` as exclusive); the local slice is what
    is guaranteed.
16. **Watchlists** are single-user (no auth). Duplicate names → 409, missing
    watchlist → 404, unknown item removal → 404. `DELETE /watchlists/{id}` and
    `PATCH /watchlists/{id}` were added for the Tradeview UI so lists can be
    renamed and removed.
17. **yfinance limits are documentation, not enforcement**: the provider advertises
    ~7 days for 1m and ~60 days for 5m/15m/1h, but does not reject larger requests —
    Yahoo truncates. Intraday backfill is therefore meant to run repeatedly.
18. **Concurrency**: parquet writes take a per-path `threading.Lock` and are atomic
    (`mkstemp` + `os.replace`), so concurrent requests cannot corrupt a file. Two
    *processes* writing the same symbol concurrently are not coordinated.
19. **Logging**: an `upstream fetch ...` INFO line is emitted for each gap actually
    fetched; cache hits log nothing. That is what the smoke test asserts on.

---

## 3. Known limitations

* yfinance is an unofficial scraper with no SLA; it will break, and the breaker will
  open (that is the designed behaviour, not a bug).
* Alpaca's IEX-only feed is a thin slice of volume: IEX daily bars differ from
  consolidated SIP bars. Do not mix providers within one symbol if you care about
  continuity; the `provider` column lets you audit which bar came from where.
* Corporate action data from yfinance can be incomplete for very old history.
* No trading calendar means a Monday holiday is invisible unless it creates a >4 day
  daily hole.
* The backend is read-through cached; there is no background refresh worker.

---

## 4. Tradeview frontend

The terminal is served by the same FastAPI app at `/`; no separate dev server or
build step is involved. The browser loads plain ES modules from `/static/js`.

**Chart engine.** `app/web/js/chart.js` renders to a single `<canvas>` with device
pixel ratio scaling. It owns layout (main pane, volume, RSI, MACD), zoom/pan/pinch,
crosshair + OHLC tooltip, drawings and PNG export. Indicators are computed once per
data change and cached (`indicatorCache`) so panning is cheap. No chart library,
CDN or local dependency is used. Weekly and monthly timeframes are built in
`indicators.js` (`aggregateCandles`) from daily history, so they need no extra
provider support; axis labels switch to year-qualified dates for those ranges.
Dates and tooltips are rendered in `America/New_York`, because daily bars are
stamped at ET midnight — formatting them in the browser's local zone would show
the previous day to users west of ET.

**State.** `app/web/js/store.js` is a tiny observable store persisted to
`localStorage` under `tradeview.*`. Chart preferences, drawings, alerts and a
watchlist cache survive reloads. Server watchlists remain the source of truth when
reachable; the local copy is the offline fallback.

**Free data only.** Every quote is flagged delayed. Sector/index heatmaps use real
tradable ETF proxies (`XLK`, `XLF`, `SPY`, `QQQ`, …) rather than invented indices,
so clicking a tile opens a real chart. The curated universe in
`app/data/universe.json` has 301 stocks and 113 ETFs and deliberately contains no
crypto, futures or options. Live search still accepts any valid US ticker.

**Responsive behaviour.** Four layouts are handled in CSS: widescreen (right panel
docked), laptop (narrower columns), tablet (right panel becomes an overlay drawer,
watchlist stays), and phone (single column, bottom nav, watchlist drawer, drawing
rail along the bottom). The chart toolbar wraps below 1024 px so no control is
clipped.

**Performance choices.** The batch quote endpoint is chunked at 100 symbols and
cached server-side for 10 s. Markets sectors/movers are prefetched once at boot and
cached client-side for 90 s, so the Markets page paints instantly while it refreshes
in the background. Chart requests are aborted when the symbol or timeframe changes.
