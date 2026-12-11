# Tradeview → Rust: full rewrite plan

Status: revised 2026-12-11 · Baseline: Python backend 5,015 lines, web frontend
6,024 lines, 19 HTTP routes, 78 passing tests, 414-symbol universe.

> The claims below were reviewed against the running app; several were wrong.
> Read [`docs/rust-rewrite-review.md`](rust-rewrite-review.md) first. M0–M5 are
> implemented; M6 (Wasm UI) is deferred and the JS UI ships unchanged.

The goal is a single Rust codebase that serves the API, the terminal UI and the
chart engine, with no Python and no JavaScript application code left behind.

---

## 1. What "done" means

- `cargo run --release` serves the complete terminal at `http://127.0.0.1:8000/`.
- The existing `data/` directory (parquet v2 + `state.db`) is read and written
  without migration and without corruption.
- Every response the UI depends on is shape-compatible with today's API: same
  field names, types and nullability. Timestamps keep pydantic's `Z` form on
  model fields and `+00:00` on hand-built strings (see review §2.6).
- The UI is compiled to WebAssembly; the only shipped assets are `.wasm`, `.js`
  glue, the CSS file and static images.
- `cargo fmt --check`, `cargo clippy -D warnings`, `cargo test`, and the browser
  end-to-end suite are green.
- The Python tree is deleted in the final commit.

Non-goals for the port: new product features, redesign, paid data, auth,
multi-user, crypto/futures. Those come after parity.

---

## 2. Inventory being ported

| Area | Today | Size | Rust target |
| --- | --- | --- | --- |
| HTTP API | FastAPI, 19 routes | 400 lines | `axum` + `utoipa` |
| Domain models | pydantic v2 | 271 | `serde` structs + newtypes |
| History service | cache, gap fill, coverage ledger | 494 | `services::history` |
| Candle store | pandas + pyarrow parquet | 504 | `arrow` + `parquet`, explicit schema |
| Provider registry | fallback chain + circuit breaker | 369 | `providers::registry` |
| Yahoo provider | `yfinance` wrapper | 360 | `reqwest` → Yahoo REST directly |
| Alpaca provider | httpx REST | 329 | `reqwest` + token bucket |
| Adjustment | split/dividend math | 171 | `services::adjust` |
| Market meta | search, profile, news, movers | 407 | `services::market_meta` |
| Quotes | TTL cache, stale-serve | 179 | `moka` + batch fan-out |
| NYSE calendar | `exchange_calendars` | 118 | own module + override table |
| SQLite state | stdlib `sqlite3` | 197 | `rusqlite` |
| Config | pydantic-settings | 92 | `serde` + `figment` |
| CLI | argparse (backfill, repair) | ~200 | `clap` subcommands |
| UI shell | vanilla ES modules | 3,400 | `leptos` (CSR) + `web-sys` |
| Chart engine | canvas 2D | 1,188 | `web-sys` Canvas2D |
| CSS | hand-written | 1,657 | reused verbatim as an asset |

The two client-side timeframes (`1w`, `1M`) are aggregation logic in
`indicators.js`; they move into shared Rust code so both the chart and tests use
the same implementation.

---

## 3. Workspace layout

```
tradeview/
  Cargo.toml                  # workspace
  crates/
    tv-core/                  # DTOs, domain types, timeframes, symbol newtype
      src/lib.rs, model.rs, time.rs, symbol.rs
    tv-server/                # everything that runs natively
      src/main.rs             # binary
      src/config.rs
      src/providers/{mod,yahoo,alpaca,registry}.rs
      src/store/{candles,actions,coverage,state}.rs
      src/services/{history,adjust,quotes,market_meta,universe,status}.rs
      src/market/{calendar,sessions}.rs
      src/api/{mod,routes_*,dto,error,openapi}.rs
      src/cli.rs              # backfill / repair-coverage subcommands
    tv-web/                   # wasm32-unknown-unknown
      src/{main,app,state,api,chart,pages,ui}.rs
      index.html, Trunk.toml
  xtask/                      # golden-fixture generation, parity runner, e2e
  contract/                   # frozen OpenAPI + recorded responses
  tests/golden/               # calendar sessions, adjusted series, indicators
  app/web/css/app.css         # kept as-is
  data/                       # untouched, shared by both implementations
```

Three crates, not ten: `tv-core` is shared by the wasm build, `tv-server` is
everything native, `tv-web` is the browser bundle. More crates would only slow
incremental builds at this size.

---

## 4. Crate choices and why

| Need | Crate | Rationale |
| --- | --- | --- |
| HTTP server | `axum` + `tokio` | tower middleware, typed extractors, websocket-ready |
| Static + compression | `tower-http` | `ServeDir`, ETag, `no-cache` parity |
| JSON | `serde`, `serde_json` | exact field control for contract parity |
| Time zones | `chrono`, `chrono-tz` | ET market clock, DST-correct |
| Upstream HTTP | `reqwest` (rustls, cookie_store) | Yahoo cookie/crumb flow |
| Parquet | `arrow` + `parquet` | explicit schema control, no pandas semantics |
| Column math | plain `Vec`/`BTreeMap` | data is small; avoids a 4-minute polars build |
| SQLite | `rusqlite` + `deadpool-sqlite` | same file, blocking pool, no async plumbing |
| TTL caches | `moka` | per-key TTL + single-flight (`try_get_with`) |
| Rate limit | `governor` | Alpaca 200 req/min token bucket |
| Config | `figment` + `dotenvy` | same env names as `.env.example` |
| Errors | `thiserror` | `ApiError` → exact JSON envelopes |
| Tracing | `tracing`, `tracing-subscriber` | request ids, provider timing |
| OpenAPI | `utoipa`, `utoipa-swagger-ui` | replaces FastAPI `/docs` |
| CLI | `clap` | `backfill`, `repair-coverage` subcommands |
| Tests | `rstest`, `insta`, `wiremock`, `proptest` | fixtures, snapshots, HTTP mocks |
| UI | `leptos`, `leptos_router` | signals fit polling + chart state |
| Wasm glue | `wasm-bindgen`, `web-sys`, `js-sys` | Canvas2D, pointer/keyboard events |
| Fetch/storage/time | `gloo-net`, `gloo-storage`, `gloo-timers` | abortable requests, same localStorage keys |
| Wasm build | `trunk` | standard Leptos CSR pipeline |
| E2E driver | `chromiumoxide` | keeps the test toolchain in Rust |

`parquet` on `arrow` is the one place I would not use `polars`: every operation
here is sort/dedupe/slice/join-on-timestamp, and explicit Arrow columns keep the
on-disk **logical** schema identical to what Python wrote. Writer metadata and
row-group layout will differ and must not be compared. Revisit polars only if
adjustment math grows into real dataframe work.

---

## 5. Compatibility contract (do this first)

Cutover is only safe if parity is measurable. Four artifacts freeze the behaviour
before any Rust is written:

1. **`contract/openapi.python.json`** — copy of the live `/openapi.json`.
   Rust DTOs are asserted against it in CI (field names, required/optional,
   enum values). Schema prose may differ; field sets may not.
2. **`tests/golden/http/*.json`** — ~40 recorded responses covering the happy
   path plus edge cases: invalid symbol (422), unknown watchlist (404), duplicate
   name (409), provider failure (503), empty history, stale quote, partial
   coverage.
3. **`tests/golden/calendar.json`** — NYSE sessions and open/close instants for
   2015–2030, generated from the current Python calendar. This is the oracle for
   the hand-written calendar.
4. **`tests/golden/indicators.json`** — SMA/EMA/BB/VWAP/RSI/MACD/ATR outputs and
   weekly/monthly aggregation for three symbols, generated from the current JS.
   The Rust chart must match to 1e-9.

Plus one runtime tool: `cargo xtask parity` runs both servers, replays a request
list against each, normalises timestamps and ordering, and diffs. It exits
non-zero on any structural difference.

Unchanged by design: `data/candles/{SYMBOL}/{tf}.parquet` schema v2, the
`.coverage.json` ledger format, `state.db` tables, and localStorage keys
(`tradeview.state`, `tradeview.drawings`, `tradeview.alerts`).

---

## 6. The hard parts

| Risk | Severity | Why it is hard | Mitigation |
| --- | --- | --- | --- |
| Yahoo without `yfinance` | High | The Python library hides cookie + crumb handling and endpoint churn | Implement the flow directly: chart `v8/finance/chart` for candles, **daily** bars for the quote snapshot, 5-day hourly pre/post bars for the previous close, the GraphQL `FinanceTickerListNews` feed for news (not RSS), `quoteSummary` for profile. Cookie jar + crumb only for search/profile |
| Corporate-action math | High | Silent 2× split errors ruin every chart | Port `apply_corporate_actions` line by line against golden adjusted series; property test that adjustment is idempotent per basis |
| NYSE calendar | Medium | No maintained Rust equivalent of `exchange_calendars` | Rules + holiday table (Good Friday computus, observed-date logic, early closes) validated against 15 years of golden sessions; static override list for ad-hoc closures |
| Parquet interop | Medium | Python wrote nanosecond UTC timestamps under schema v2 | Round-trip test reads a Python-written file, appends one row, and asserts the **logical** schema and values; writer metadata is expected to differ |
| Contract drift | Medium | The JS UI silently breaks on a renamed field | OpenAPI assertion + golden responses + parity runner in CI |
| Cache/breaker semantics | Medium | Stale-serve and half-open behaviour are product features | Port with the same numeric defaults; tests for open → fallback → half-open → recovery |
| Wasm chart parity | Medium | 1,188 lines of canvas code, pixel-level behaviour | Port in layers, screenshot-diff against the JS build at three viewports |
| Wasm bundle size | Low | Leptos + router + chart | Target < 800 KB gzip; `wasm-opt -Oz`, measure in CI |

Two notes on the Yahoo port, because they decide the design:

- **Quotes need the daily bar, not the 1m chart and not `meta` alone.**
  `chartPreviousClose` is dividend-adjusted and 1-minute bars are
  back-adjusted, so `change`, `open` and `volume` come out wrong. Fetch
  `interval=1d&range=5d` for the snapshot and a concurrent
  `interval=1h&range=5d&includePrePost=true` for the previous session close.
  No crumb is required for either.
- **Search and profile do.** A single `yahoo::session` module owns the cookie jar
  and crumb, refreshed lazily, so no other module knows about it. Search must
  also copy yfinance's phrase-query params and filter to US venues, or futures
  and foreign listings leak into results.

---

## 7. Milestones

Effort is in focused sessions (~3 h each), assuming one developer.

| # | Outcome | Acceptance | Effort |
| --- | --- | --- | --- |
| **M0** | Skeleton runs | `cargo run` serves `/health` and the existing UI from `app/web`; config, tracing, error envelope, CI in place | 1 |
| **M1** | **First usable product** | Existing Tradeview UI loads with live AAPL candles, quote and watchlist quotes from the Rust server | 3 |
| **M2** | Faithful data spine | Gap fill, coverage ledger, split/dividend adjustment, provider fallback and breaker all match golden data | 3 |
| **M3** | State + symbols | Watchlist CRUD on `state.db`, universe, search, profile | 2 |
| **M4** | Market surfaces | Calendar, market status, movers, sector/index heatmap, news | 3 |
| **M5** | Parity + cutover | Parity runner green on the full route list; Rust on :8000; Python still installed for rollback | 2 |
| **M6** | UI in Rust | Leptos shell, all six views, chart engine, palette, alerts, mobile layout reach parity at `/next` | 8–12 |
| **M7** | Cleanup | Python deleted, JS deleted, docs/tests rewritten, single release build | 1 |

Backend parity lands at **M5 (~14 sessions)**; full Rust including the UI at
**M7 (~24 sessions)**.

---

## 8. First usable milestone (M1), precisely

Ship this before anything else so there is something real to look at.

**Scope**

- `tv-core`: `Symbol`, `Timeframe`, `Candle`, `Quote`, `AdjustmentBasis`.
- `providers::yahoo`: chart fetch, response → `Vec<Candle>` + `Quote`.
- `store::candles`: read existing parquet, append with atomic rename.
- `services::quotes`: 10 s TTL, 900 s stale window, batch fan-out.
- Routes: `GET /history`, `GET /quote`, `GET /quotes`, `GET /health`.
- `tower-http::ServeDir` with `no-cache` + ETag for `/` and `/static`.

**Demo**

```
cargo run --release
# open http://127.0.0.1:8000/  → AAPL chart, live price, watchlist quotes
```

The watchlist rows come straight from `state.db` — the UI fetches `/watchlists`
on boot, so a 501 there breaks the first screen. Treat it as M1 scope, not M3.
`/health/providers` is also polled by the settings panel.

**Definition of done**

- `/history?symbol=AAPL&tf=1d` returns ≥ 500 bars with the same field names.
- A second identical request is served from cache in < 10 ms (measured: 2.7 ms
  for 730 daily bars; a 30 ms target would hide a 10× regression).
- `cargo xtask parity --only history,quote,quotes` passes on 5 symbols.
- No write outside `data/`; existing parquet files unchanged (`sha256sum` check).

---

## 9. Test strategy

| Layer | Tool | What it proves |
| --- | --- | --- |
| Unit | `#[test]` | timeframe maps, symbol validation, gap ranges |
| Golden | `insta` | adjusted series, calendar sessions, indicator math |
| HTTP | `wiremock` | Yahoo/Alpaca parsing, 429/500 paths, breaker transitions |
| Contract | `xtask` + openapi diff | no field renaming, envelope parity |
| Property | `proptest` | adjust idempotence, coverage merge invariants |
| E2E | `chromiumoxide` | real browser: palette, timeframes, drawings, alerts, mobile |
| Visual | screenshot diff | chart rendering vs the JS baseline at 1600/900/390 px |
| Perf | `criterion` + a load script | cached history p95, batch quotes, binary size |

CI matrix: Linux + macOS native, wasm32 build, `cargo deny` for licences and
advisories. Windows compiles but is not a release gate in the first pass.

---

## 10. Cutover and rollback

1. During M1–M5, Rust runs on `:8001` and Python stays on `:8000`. Both share
   `data/`; only Python writes until M2 is signed off, then only Rust writes.
2. `cargo xtask parity` must be green for two consecutive days of normal use,
   including one market-open session.
3. Cutover is a port swap, not a migration: stop Python, start Rust on `:8000`.
   `data/` and `.env` are unchanged.
4. Rollback is the reverse swap; keep the last Python tag (`v0.2.0`) for 30 days.
5. Backfill cron moves from `python -m scripts.backfill` to
   `tradeview backfill AAPL --tf 5m --years 1` with identical arguments.

---

## 11. UI decision

The backend port is unambiguous. The UI has a fork, and it is most of the work:

| Option | What ships | Cost | Risk |
| --- | --- | --- | --- |
| **A. Keep the JS UI** | Rust API + the current SPA | Lowest | Not "entirely Rust"; two languages forever |
| **B. Leptos CSR (recommended)** | Wasm SPA, same CSS | 8–12 sessions | Wasm chart parity, bundle size |
| **C. Dioxus / Yew** | Wasm SPA | Similar | Smaller ecosystem for canvas-heavy work |

Recommendation: **B, on top of A as a temporary bridge.** Keep the JS UI serving
`/` until the Wasm build reaches parity at `/next`, then delete the JS. This is
also why the API contract is frozen first: the Wasm client can be built and
compared against the JS client request by request.

The chart port order, because it is the largest single piece: layout and axes →
candles/volume → indicators → crosshair and tooltip → zoom/pan → drawings →
compare → PNG export. CSS is reused untouched; "entirely Rust" applies to
application code, not stylesheets.

---

## 12. Definition of done

- [ ] All 19 routes implemented, contract-tested, and documented at `/docs`.
- [ ] `data/` from the Python era reads and writes correctly; rollback tested.
- [ ] Weekly/monthly aggregation exists once, in `tv-core`, used by chart + tests.
- [ ] Chart feature parity: 6 chart types, 7 indicators, drawings, compare, export.
- [ ] All six views, command palette, right panel, mobile nav and drawers.
- [ ] Alerts and drawings survive a reload under the same localStorage keys.
- [ ] Zero JavaScript application code; zero Python in the repo.
- [ ] `cargo build --release` < 30 MB binary; wasm < 800 KB gzip.
- [ ] One-command start, one-command test, one-command release.

---

## 13. First five commits

1. `chore: cargo workspace, CI, rust-toolchain`
2. `feat(core): Symbol, Timeframe, Candle, Quote + serde parity tests`
3. `feat(contract): freeze openapi, golden responses, calendar and indicator fixtures`
4. `feat(server): axum skeleton, config, tracing, error envelope, static UI`
5. `feat(yahoo): chart client, parquet read, /history /quote /quotes` → **M1 demo**
