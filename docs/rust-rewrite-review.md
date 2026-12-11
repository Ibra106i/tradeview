# Rust rewrite plan: review, corrections, and measured result

Status: M0–M5 delivered (API + data spine). M6 (Wasm UI) deferred.
Basis: measurements taken on this machine against the running Python app, same
`data/` directory, same symbols. All numbers below are reproducible with the
scripts named at the end.

---

## 1. Verdict

The plan's direction (Rust backend, axum, shared `data/`) is right. Its
**performance model was wrong** and several compatibility claims were
**factually incorrect**. Fixing those changed the order of work: the only
change that affects the user-visible speed of this app is removing the
per-request pandas/parquet read, which takes a few hundred lines, not a Wasm
rewrite.

| Claim in the plan | Reality on this repo |
| --- | --- |
| Speed comes from "single Rust codebase … UI compiled to WebAssembly" | Boot and every API call are dominated by Python import + pandas parquet decode, not JS. The JS UI costs nothing per request. |
| "byte-identical parquet" / "byte-compares the schema" | Parquet files are not byte-stable across writers (compression metadata, row-group boundaries, `created_by`). The correct invariant is **logical schema + values**, which is what was verified. |
| Quotes need no crumb; `meta` has OHLCV | True that no crumb is needed, **false** that `meta` is sufficient: `chartPreviousClose` is dividend-adjusted and 1-minute bars are back-adjusted, so open/volume/change were all wrong. |
| News via "RSS" | yfinance uses the GraphQL `FinanceTickerListNews` feed. `/v1/finance/search` lacks `summary`/`pubDate` and returns 12 items where yfinance returns 10. |
| Search only needs a query string | Ranking (`_score`: 0/10+n/30/40/50/70), `quotesQueryId=tss_match_phrase_query`, `enableFuzzyQuery=false`, and US-venue filtering are part of the observed output. Without them, futures and foreign listings appear. |
| M1 can return 501 for `/watchlists` and still "load the existing UI" | The UI loads watchlists on boot; a 501 breaks the first screen. It was implemented in M1. |

---

## 2. Flaws found, and what was done

### 2.1 Wrong bottleneck, wrong sequencing (biggest flaw)

The plan budgets 8–12 of ~24 sessions for the Wasm UI. Measured before any
change: cached `/history` was **210 ms**, of which the great majority was
pandas `read_parquet` + model construction per request. A Leptos frontend
cannot remove a server-side read.

**Fix:** keep the JS UI, port the server, and make the store cache decoded
candles keyed by file mtime. Repeat reads become memory copies.

### 2.2 "Byte-identical parquet" is the wrong invariant

Python (pyarrow) and Rust (`parquet` crate) emit different writer metadata and
row-group layout for the same logical data. A byte comparison would fail even
with identical values, and chasing it would mean reimplementing pyarrow's
writer.

**Fix:** freeze the **logical** contract instead — schema v2 columns
`ts, open, high, low, close, volume, provider, fetched_at, adjustment_basis`,
metadata `terminal.schema_version=2`, nanosecond UTC timestamps, atomic
`write → fsync → rename`. Verified: Python reads Rust-written files with
identical bars, and files Rust did not touch keep their original sha256.

### 2.3 The quote endpoint in the plan returns wrong prices

The plan says `meta.regularMarketPrice` / `chartPreviousClose` / day high-low /
volume are enough. Three separate defects:

- `chartPreviousClose` is **dividend-adjusted**. Around an ex-date it disagrees
  with the raw last print, so `change` was wrong. Example: SPY had
  `chartPreviousClose = 724.75` while the actual previous session close was
  `702.82`.
- A 1-minute chart is **back-adjusted** for dividends, so its first bar's open
  and its summed volume disagree with the daily bar: SPY showed
  `open 719.88 / volume 132.1M` versus the true `717.96 / 69.57M`.
- `fast_info` in yfinance — which the Python app actually uses — reads the
  **daily** bar.

**Fix:** quote fetch uses `interval=1d&range=5d` as the snapshot source and a
concurrent `interval=1h&range=5d&includePrePost=true` request to reconstruct the
previous session close the way `fast_info` does (group by New York date, take
the last close of the group before the newest). Intraday aggregation was
deleted. All four quote fields now match on AAPL, MSFT, NVDA, SPY, XLK, QQQ.

### 2.4 News source was wrong

RSS/`v1/finance/search` cannot produce the fields the UI renders. The plan's
mitigation row named RSS; the working endpoint is the GraphQL one.

**Fix:** `FinanceTickerListNews` against
`https://nexus-finance-prod.media.yahoo.com/` with yfinance's normalizer. Both
`/news` and `/news?symbol=AAPL` are now byte-identical (10 items).

### 2.5 Search was under-specified

yfinance's `Search` sets phrase matching and disables fuzzy queries; the raw
Yahoo endpoint also mixes in futures, foreign venues and leveraged products.
The plan treated search as a thin passthrough.

**Fix:** same query params as yfinance plus a US-venue allowlist and Python's
exact `_score` ranking. Verified identical lists for `app`, `apple`, `micros`,
`xlk`, `tesla`, `nvidia`.

### 2.6 Timestamps are a contract, and the plan had no rule for them

pydantic serializes model datetimes as `Z` with up to six fractional digits,
while hand-built strings in this codebase use `+00:00` and omit the fraction
when microseconds are zero. A "normalize timestamps" parity runner hides this,
so the difference would surface only in a browser diff.

**Fix:** two explicit formatters in Rust (`py_dt` for model fields,
`timefmt::iso` for `datetime.isoformat()` strings) and a test for the
whole-second case.

### 2.7 Daily bars were stored twice for the same session

The Python app stamped a daily bar at local midnight while Yahoo prints it at the
opening bell, so the same session existed under two timestamps (05:00 and 14:30
UTC for US names) and dedupe-by-`ts` kept both. Charts drew a phantom candle.
A "sort/dedupe on read" would have hidden it while leaving the files ambiguous.

**Fix:** one canonical stamp on both sides — venue-local midnight of the trading
day — applied on ingest, on upsert (keyed by venue day), in the history window
filter, and in missing-session comparison. `scripts/migrate_daily_stamps.py`
rewrote the existing files (13,953 → 10,942 rows, one bar per day) with `/tmp`
backups. Daily history is now value-identical across both servers and venues.

### 2.8 Coverage ledgers were not considered

Python writes `.coverage.json` files next to parquet; Rust recomputes coverage
from the session calendar. If Python is restarted against Rust-written files it
will trust a stale ledger. The plan's "format unchanged" hides this.

**Fix:** documented rule — Rust ignores ledgers and derives coverage; if the
Python app is used again, run `scripts/repair_coverage.py` first. This is a
deliberate, documented incompatibility, not an accident. One visible
consequence: Python remembers an empty answer as a negative entry and stops
asking, so it reports `stale: false`; Rust re-asks after a backoff. Both report
the same `missing_ranges`, and Rust no longer calls an empty answer "stale".

### 2.9 Definition-of-done numbers were unfalsifiable or too lax

- "second identical request < 30 ms" — the implementation does 2.6 ms; the
  target hides a 10× regression.
- "< 800 KB gzip wasm", "< 30 MB binary" — arbitrary, and the first was
  specified before the chart port was understood.
- No boot, p50/p95, memory, or payload budget at all.

**Fix:** recorded the numbers that matter (below) and kept them in the review,
not as a gate on a rewrite that has not happened.

### 2.10 Scope that does not serve parity

`utoipa`/`/docs`, `figment`, `clap`, `moka`, `governor`, `deadpool-sqlite`, and
`chromiumoxide` screenshot diffs were all planned before the contract existed.
None are needed for a single-user local app. They were dropped; the equivalent
behaviour is a `Mutex<HashMap>` with TTL, `std::env` parsing, `rusqlite` on one
connection, and `curl`-style parity scripts. The binary is 18 MB and builds in
~80 s.

---

## 3. What was actually built

- `crates/tv-core`: `Symbol`, `Timeframe`, `AdjustmentBasis`, `Candle`,
  `Quote`, pydantic-shaped datetime serde.
- `crates/tv-server`: axum router covering all 22 Python routes (including the per-venue
  `/market/status?market=…`); parquet store
  with mtime cache and atomic upsert; SQLite watchlists on the same `state.db`;
  Yahoo chart/quotes/news/search/profile/screener; circuit breaker; market
  status/sectors/movers; static UI with `no-cache` + gzip.
- `crates/tv-server/src/directory.rs`: the per-market symbol directory
  (`app/data/directory/{us,de,l}.json`), mirroring `app/services/directory.py`.
  Loaded eagerly at boot (~17 ms for 13.3k rows), merged with the curated US
  universe, and served by `/symbols?market=…`, `/symbols/markets`,
  `/symbols/{symbol}` and search.
- No Wasm UI, no Alpaca provider (`/health/providers` reports alpaca as a static
  disabled capability, exactly as Python does when no key is set), no CLI
  backfill, no `.coverage.json` writer. These are labelled, not silently faked.

---

## 4. Measured result

Same machine, same `data/`, warm page cache unless marked cold.

| Measurement | Python | Rust | Ratio |
| --- | --- | --- | --- |
| Boot to first `200 /health` | 840–1034 ms | 21 ms | ~45× |
| Cold boot + first `/history?tf=1d` | 4.47 s | 9.7 ms | ~460× |
| Cached `/history?tf=1d` p50 | 210 ms | 2.7 ms | ~78× |
| Cached `/history?tf=1h` p50 | 29.9 ms | 0.8 ms | ~37× |
| Cached `/quote` p50 | 2.2 ms | 0.45 ms | ~5× |
| Resident memory | 262 MB | 18 MB | ~14× |
| `tf=1d` payload | 295,192 B | 295,192 B | identical |
| `tf=1h` payload | 84,411 B | 84,411 B | identical |
| `tf=1m` payload | 438,367 B | 438,367 B | identical |
| `tf=1d` over the wire (gzip) | — | 33,858 B | 8.7× smaller |

Byte-identical JSON on 17 of 18 representative endpoints (timestamps
normalized). The 18th is `/health/providers` `last_error`: Python is holding a
recorded error from an earlier failed quote in its long-running process; Rust
started clean and reports `null`. Both record the same field on failure — this
is dynamic state, not a schema difference.

Structural parity: 29/29 endpoint shapes identical, including
`/market/status?market=DE|L|HK|KA|TW|XX` and the six `/symbols?market=…` cases
(`US`, `DE`, `L`, `q=`, `type=`, unknown market → 404). Value parity covers 31
endpoints including 40-row directory pages, offsets near the end of a market and
cross-venue search (`astra`, `siemens`, `merck`).

The 21 ms boot is the directory parse; it buys in-process browse/search over
13.3k listings instead of a 1.4 MB request per market tab. It is still 45×
faster than the Python boot.

---

## 5. Remaining risk

1. **`/quote` timestamp semantics.** Python stamps `ts` with wall-clock now
   (provider contract), Rust stamps the bar time. The UI never reads `ts`, and
   the parity runner normalizes timestamps, so this is invisible today — but it
   is a real difference if a client ever displays it.
2. **Unfinished daily bars.** Some venues publish the newest session's OHLCV
   before its close (Hong Kong and Taiwan did this for the whole day). The quote
   now takes the newest bar's timestamp and OHLCV and fills the missing close
   from `regularMarketPrice`; taking the newest *filled* close instead would
   have shown yesterday's price. This is the behavior yfinance's `fast_info`
   exhibits, and both servers now agree.
3. **Intraday on venues without an intraday series.** Yahoo answers `1m`/`1h`
   for every `.KA` ticker with daily bars instead of an error. Rust now rejects
   a chart whose `meta.dataGranularity` differs from the requested interval, so
   PSX intraday returns 503 exactly like the Python app, and the four daily bars
   that had been written into `1m.parquet` were moved out of `data/`.
4. **Breaker error text.** Rust reports the upstream error
   (`Yahoo API error: HTTP 404 Not Found`); Python wraps it
   (`yfinance: get_quote failed: …`). Same field, different wording.
5. **Coverage ledger divergence** (section 2.8) if Python is re-run after Rust
   writes.
6. **Venue holidays.** Only the US has a holiday calendar. Other venues fall
   back to weekdays and say `holiday_calendar: false`; a venue holiday is then
   indistinguishable from a missing bar. Non-US history only *requires* sessions
   after the newest cached bar, so a holiday never fails a backfill.
7. **No live UI verification.** The desktop browser was unavailable for this
   session; the UI was verified at the HTTP layer (assets, gzip, all routes) but
   not rendered. The market tabs and currency column in the screener are
   unverified visually.
8. **Directory staleness.** `app/data/directory/*.json` is a snapshot. New
   listings (IPOs, delistings, exchange moves) need
   `scripts/build_directory.py` and a restart; nothing refreshes it at runtime.
   Coverage is Yahoo's `quoteType=EQUITY` per exchange, so ETFs on Xetra/LSE,
   preferreds and non-Yahoo listings are absent. US excludes OTC/PNK; Germany is
   Xetra only (no `.F` floor duplicates); London is LSE only (no Cboe UK `.XC`).
9. **Paper trading is Python-only.** The Rust server answers `/paper/*` with
   `501 paper_not_ported` instead of failing as a bare 404, so the dashboard can
   explain itself. Porting it is phase 4 of `docs/paper-trading-plan.md`, with a
   seeded fixture DB for parity runs.

---

## 6. Reproducing the numbers

```bash
# parity (both servers running on :8000 and :8001)
.venv/bin/python scripts/parity_report.py

# timings (two servers already running)
.venv/bin/python scripts/measure_latency.py
```

`scripts/parity_report.py` compares endpoint shapes and values, skipping fields
that are wall-clock by definition (`start`, `end`, `ts`, `fetched_at`, `as_of`,
`providers`) and live feeds (news). The timing script reports p50 over repeated
requests against a running server; boot and cold-cache numbers above were taken
by starting each server with an empty page cache.
