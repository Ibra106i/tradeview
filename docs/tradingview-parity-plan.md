# TradingView parity plan

Goal: close the remaining capability gap between this terminal and TradingView,
one phase at a time, in an order where each phase makes the next one cheaper.

Scope note: parity of *capability*, not of data. Feeds stay ours (yfinance,
delayed, local cache). We reproduce behaviour — inputs, defaults, interactions,
outputs — not their code or their licensed market data.

## The loop every phase uses

REA is the research instrument, not the builder. Each phase runs the same six
steps, so findings are reusable and nothing is guessed.

1. **Seed.** Pick one concrete interaction on tradingview.com ("open the
   indicator dialog and add Stochastic", "drag the replay cursor"). Not a
   feature area — an action.
2. **Capture.** Browse it in the capture harness and record the scenario.
3. **Trace.** Follow the action into the bundles, find the module that owns it,
   read its inputs/plots/state shape.
4. **Ledger.** Write what was observed, inferred and still unknown to
   `docs/evidence/tv-<feature>.json`. Evidence IDs go in the commit message.
5. **Build.** Implement against the observations in `app/web/js` or `crates/`.
6. **Verify.** Assert behaviour against the captured evidence, not against
   memory. Phase is done when the acceptance check passes.

Rules that keep this honest: summary-first reads, one changed input per retry,
no repeating an unchanged failing call, and every claim in the ledger tagged
`observed` / `derived` / `inferred`.

## Progress

| Phase | State | Evidence | Check |
|---|---|---|---|
| 0 Capture loop | done | `docs/evidence/smoke-harness/` | harness run, 1.8 s, exit 0 |
| 1 Study engine | done | `docs/evidence/study-engine/` | `node --test scripts/test-studies.mjs` |
| 2 Indicator wave 1 | done | `docs/evidence/indicator-wave-1/` | `node --test scripts/test-indicators.mjs` |
| 3 Chart types | done | `docs/evidence/chart-types/` | `node --test scripts/test-chart-types.mjs` |
| 4 Layouts | done | `docs/evidence/chart-layouts/` | `node --test scripts/test-panes.mjs` |
| 5 Bar replay | done | `docs/evidence/bar-replay/` | `node --test scripts/test-replay.mjs` + `pytest tests/test_paper.py` |
| 6 Alerts v2 | done | `docs/evidence/alerts-v2/` | `pytest tests/test_expr.py tests/test_alerts.py` + `node --test scripts/test-alert-expr.mjs` |
| 7 Strategy tester | done | `docs/evidence/strategy-tester/` | `pytest tests/test_backtest.py` + `node --test scripts/test-backtest.mjs` |
| 8 Script layer | done | `docs/evidence/script-layer/` | `pytest tests/test_screen.py` + `node --test scripts/test-expr-parity.mjs scripts/test-expr-wiring.mjs scripts/test-script-editor.mjs` |
| 9 Screener depth | done | `docs/evidence/screener-depth/` | `pytest tests/test_directory.py` + `node --test scripts/test-screener.mjs` |
| 10 Drawing depth | done | `docs/evidence/drawing-depth/` | `node --test scripts/test-drawings.mjs` + headless pointer probe |

Phase 4 keeps one engine with N instances: `chart` remains a pointer to the
active pane's Chart, so timeframe, chart type, indicators, log, compare,
snapshot and drawings all work without per-control changes. Panes are plain
records (`{symbol, tf, chartType}`) persisted as `layout`/`panes`/`activePane`;
a 4-chart grid with four symbols and four chart types was verified across a
real reload with defaults reset, and shrinking now keeps the focused pane.
Full split-ratio dragging and per-pane indicator state are recorded as
deviations in the phase note.

Phase 5 landed the replay clock, the chart cutoff and the transport UI (play,
step, seek by clicking a bar, 1×/2×/5×/10× speeds, exit). Replay slices the
source series at the cursor and rebuilds the bar space from it, so studies, the
price scale and drawings cannot see the future, and the zoom level is kept.
Orders placed during replay fill at the cursor bar's close: `replay_price`
travels from the ticket through `OrderIn` to `paper.py::submit`, bypasses the
live session gate and is stored as `quote_source='replay'`. Replay orders are
market-only and skip brackets, enforced server-side. REA was disconnected for
this phase, so its evidence is repo-local.

Phase 6 moved alerts from price-only to conditions. `app/services/expr.py` is a
small hand-written parser and vector evaluator for OHLCV expressions (RSI, SMA,
EMA, ATR, highest/lowest, cross_above/cross_below, and/or/not); the browser
stores and previews an expression but never judges it. `POST /alerts/preview`
answers against current history without saving, which is what the manager shows
while you type. Firing is the false→true edge of the last **closed** bar, with a
per-bar `last_bar_at` guard and an optional cooldown; the forming bar is dropped
so a delayed feed cannot fire mid-session. A drawn horizontal line's price label
now opens an "Alert at …" sheet and stores `kind='drawing'`, reusing the crossing
path. The old table is migrated in place. Later work added delivery channels: in-app
is always on, email uses server SMTP settings, and webhooks post JSON to a per-alert
URL. Every fire queues `alert_deliveries` rows with retries and a log, and the
expression language gained `wma`, `stdev`, `sum`, `change`, `roc`, `bb_upper` and
`bb_lower`. Deviations: indicator conditions read delayed cached history and can
fire one bar late, and only horizontal-line labels are alert sources.

Phase 7 builds the tester on the same candles and the same expression layer as
alerts. `run_backtest` turns the entry and exit rules into boolean series once,
reads each signal at the bar's close and fills it at the next bar's open, so the
result cannot look ahead. One long position at a time; fees and slippage are
charged on both sides and live inside each trade's P&L; an open position is closed
at the last close and labelled `end_of_data`. `POST /backtest` drops the forming
bar, validates both rules through `validate_expression`, and returns stats, a
downsampled equity curve and the closed-trade list without persisting anything.
The page offers six presets plus editable rules and shows the server's rejection
inline. Live over AAPL daily (501 completed bars): buy & hold +37.75%, SMA(50)
+11.67% (16 trades), RSI(14) +11.43% (3 trades), ATR breakout −0.82%; every run
passed cash-accounting, monotonic-equity and non-overlap checks. Two defects were
found only by driving the page: a native `step` mismatch that silently blocked
the form, and an aggregate preset that included the current bar. Deviations:
long-only with no shorts/pyramiding/brackets, 1m–1d timeframes, delayed cached
prices, close-based drawdown and per-bar Sharpe, and the engine lives in Python
next to the history service rather than in `crates/tv-core`.

Phase 8 makes the expression language a shared layer rather than an alert
feature. `app/services/expr.py` stays authoritative; `app/web/js/expr.js` is a
line-for-line port used only for instant feedback, and the browser never decides
what is valid. Three consumers now sit on it: alerts (as before), the strategy
tester's two rules, and a new bounded `POST /screen` that evaluates one rule
across at most 50 symbols (the UI sends 25) at concurrency 4, drops the forming
bar, keeps request order, and turns a provider failure into a per-row
`upstream_unavailable` instead of a 5xx. The screener's rule narrows whatever
the column filters left and reports `rule n/m` alongside the row count. Parity is
proven on values, not just booleans: 35 boolean rules must match bar for bar and
26 numeric expressions must match to 1e-9. That distinction is load-bearing — a
deliberate `rma` drift passed every boolean comparison and only the numeric layer
caught it. One UI lesson: the syntax sheet is 707 px of documentation and does
not fit a popover, so it opens as a scrollable modal (523/523 px at desktop,
stacked rows on a phone). Later work upgraded the language to multi-line
scripts: `name = expression` lines (newline or `;` separated, `//` and `#`
comments) followed by one final condition, bounded at 2000 characters, 24
statements, 16 variables and 24 nesting levels. Variables can hold numeric
series or boolean comparisons; names cannot match a series or a function. The
function set gained `if`, `nz`, `pow`, `sqrt`, `floor`, `ceil`, `round` and
`sign` (sqrt of a negative and fractional powers of a negative are unknown,
not errors), and parser errors now carry line and column. A shared script
editor opens from every rule field: a multi-line textarea with line numbers,
live validation and click-to-insert function and example snippets, while the
server still re-validates on save or run. The request limit was raised from 400
to 2000 characters across alerts, the screener and the backtester. Deviations:
the rule box screens daily completed bars
only and only the first 25 sorted rows, the JS evaluator is a parallel
implementation kept in sync by a test rather than one compiled engine, and saved
screens / filter DSL are left to Phase 9.

Phase 9 turns the screener into a real market browser. Six venue tabs now exist
(US, DE, L, HK, KA, TW); Yahoo's screener enumerates five of them, while Pakistan
has no Yahoo rows at all and is read from the PSX data portal's instrument
master through a rotating request key. Names that cannot be charted (debt,
rights, term-finance certificates) are dropped in the build. The page has three
layers that stay independent: dropdowns for type/sector/currency, a typed filter
DSL (`sector:Technology mktcap>100b`, quoted values, k/m/b/t and % suffixes),
and the Phase 8 server-side rule. Invalid filters are errors with zero rows, and
quote-dependent terms say they need a quote batch instead of silently emptying
the table. Saved screens and the column set are pure whitelisted records in
localStorage; the column list drives the header, every cell and the empty-state
colspan from one source. Two bugs were caught by looking rather than by
asserting: the curated universe's foreign watchlist rows were being merged into
the US directory (a PSX row appeared under United States; US went 7,507 → 7,498
once the merge was limited to US-listed rows), and a screen saved on TW applied
its filter to the US tab because `applyScreen` ignored the stored market, leaving
`pendingScreen` dead. Deviations: TW is capped at 10,000 of 14,986 rows, KA has
no market cap and some rows lack sectors, HK/TW carry no sector labels, the page
paints at most 400 rows and quotes at most 98 symbols per batch, and saved
screens are per-browser only.

Phase 10 turns drawings from canvas paint into a stored model. All eight tools
commit objects — horizontal line, trend, rectangle, Fibonacci retracement,
parallel channel, pitchfork, brush, text — and each object carries the timeframe
it was drawn on plus a scope of `tf` or `all`, so one drawing promoted to all
timeframes stays a single object instead of being copied per timeframe. Storage
moved from one bucket per (symbol, timeframe, adjustment) to one list per
(symbol, adjustment) under `drawings.v2`, with legacy keys migrated on first
read; a real reload carried three legacy objects into `AAPL|adj` and the 1d chart
showed only its own two. A view is filtered out of the list and folded back on
save (`mergeDrawingView`), so saving 1d cannot erase drawings made on 1h. Undo is
keyed to (pane, symbol, timeframe): a 1d snapshot applied to a 1h view would
read every 1h drawing as deleted, so a symbol or timeframe change starts a fresh
stack. The undo control follows that view as well, so a switch leaves it disabled
rather than offering a snapshot from another timeframe. Interaction depth matches the tools: magnet snaps a new anchor to the
hovered bar's OHLC, channel and pitchfork stage over three clicks (Escape cancels
staging before it leaves the tool), brush captures a freehand path, a rectangle's
fill is clickable, and all geometry is clipped to the plot. The rail splits into
two columns on desktop and becomes a wrapping bottom dock under 860 px, because
the old single-column rail floated over the middle of a phone-width chart. Two
failures came from probing rather than reading: magnet was dead because it read
`o/h/l/c` from candles that carry `open/high/low/close`, which threw on a
non-finite price. Deviations: a selected drawing shows anchors but cannot be
dragged or reshaped, brush strokes cap at 2,000 points, text is a single
160-character line, the object tree is a popover that lists only the active
timeframe's objects, undo is session-only and capped at 40 steps, and drawings
remain per-browser localStorage with no account sync.

Phase 3 keeps one coordinate system: Renko, Kagi, Line Break, P&F and Range bars
are built as synthetic bars in index space, each carrying a real source
timestamp, so panes, drawings, compare and export work unchanged. Sizing comes
from median ATR(14), and the default zoom is type-aware. Type switching was
verified live with a drawing and a compare series on the Renko bar space.

Phase 2 acceptance uses parity with an independent implementation of the
published formulas (`scripts/indicator_reference.py`), because the TradingView
chart page exceeds the capture provider's fixed 20 s deadline — see
`scripts/tv-capture/README.md`. Recorded in the phase note as a deviation.

## Phases

| # | Phase | What it adds | Where | Size | Done when |
|---|---|---|---|---|---|
| 0 | Capture loop | Reusable harness + evidence ledger + first chart capture | `scripts/tv-capture/`, `docs/evidence/` | S | One script produces bundle + network evidence for a page |
| 1 | Study engine | Declarative indicator descriptors replacing hard-wired panes | `app/web/js/studies/` | M | Existing 8 indicators render from registry; a new one is <50 lines |
| 2 | Indicator wave 1 | Stochastic, ADX/DMI, CCI, W%R, PSAR, Ichimoku, Supertrend, OBV, MFI, Keltner, Donchian, Pivots | `studies/defs/` | M | 12 studies, values within tolerance of reference |
| 3 | Chart types | Renko, Kagi, Line Break, Point & Figure, Range bars | `app/web/js/chart-types.js` | L | Type switch preserves drawings, export, compare |
| 4 | Layouts | 1/2/4 chart grid, independent symbols, draggable splits, saved layouts | `app.js`, `chart.js` | M | 4-chart layout survives reload |
| 5 | Bar replay | Cursor over history, play/step/speed, trade the replay | `app/web/js/replay.js` | L | Replay from 1m data, paper fill at replay price |
| 6 | Alerts v2 | Alerts from drawings and indicator conditions, manager UI | `routes_alerts.py`, `alerts.js` | M | Alert created from a drawn level fires and logs |
| 7 | Strategy tester | Rule builder, backtest run, equity curve, metrics, trade list | `app/services/backtest.py`, `crates/tv-core` | L | 3 strategies, metrics match hand calculation |
| 8 | Script layer | Own expression language shared by alerts, screener, backtest | `app/web/js/expr/`, Python evaluator | L | One expression drives all three consumers |
| 9 | Screener depth | All 6 markets, saved screens, column chooser, filter DSL | `pages.js`, `routes_market.py` | M | HK/KA/TW rows quote; saved screen round-trips |
| 10 | Drawing depth | Channels, pitchfork, brush, text, magnet, object tree, undo/redo | `chart.js` | M | 20 objects, undo/redo, per-timeframe visibility |

Ordering rationale: Phase 1 before Phase 2 because the engine turns each later
indicator from an afternoon into minutes. Phase 3 before 4 because non-time
x-axes are the hard part and layouts multiply whatever base exists. Phase 5
before 6 because replay gives alerts and paper a controlled clock to test on.
Phase 7 before 8 because a rule builder proves the evaluator shape before it
gets a syntax.

## Milestones

- **M1 usable** (0-2): indicator breadth. The terminal stops feeling thin.
- **M2 chartable** (3-5): chart types, layouts, replay. Screenshots look right.
- **M3 tradeable** (6-7): alerts and backtests on your own history.
- **M4 programmable** (8-10): script layer, screener depth, drawing depth.

## Phase 0 detail (landed)

Deliverables:
- `scripts/tv-capture/run.mjs` — launches Chrome via Playwright, opens a URL,
  runs declared actions, writes `bundles.json` + `network.har` + `console.log`
  into `docs/evidence/<slug>/`.
- `scripts/tv-capture/README.md` — how to declare a scenario and read results.
- `docs/evidence/_template.json` — observed / derived / inferred / unknown.
- First capture: chart page for one symbol, default timeframe.

Prerequisite check passed: `/usr/bin/google-chrome` and Playwright Chromium are
installed, so browser capture is available without extra setup.

## Phase 1 detail (landed)

Today `indicators.js` is math only and `chart.js` hard-codes each pane's scale,
axis and draw loop. Phase 1 introduces a descriptor:

```js
{
  id: 'stoch', title: 'Stochastic', pane: 'separate',
  inputs: [{ key: 'k', type: 'int', default: 14 }, ...],
  plots: [{ key: 'k', color: '#3b82f6' }, { key: 'd', color: '#f59e0b' }],
  levels: [20, 80],
  compute: (candles, inputs) => ({ k: [...], d: [...] }),
}
```

`studies/registry.js` holds the list, `studies/render.js` owns the pane loop,
and `chart.js` becomes a consumer. Migration order: RSI, MACD, volume, then the
overlays. No visual change is the acceptance bar — pixel comparison of the
existing chart before and after.

## Evidence conventions

- One file per traced feature: `docs/evidence/<feature>/notes.json`.
- Each finding: `{ claim, type, evidence_id, confidence, unknown_next }`.
- Bundle hashes recorded, never raw bundles committed (size, and they are
  someone else's shipped code).
- A phase's PR links its evidence directory.

## Not in scope

Community/social feed, broker integrations beyond paper, paid data entitlements.
Script layer reproduces the *idea* of a user strategy language with our own
syntax; it is not a Pine Script implementation.
