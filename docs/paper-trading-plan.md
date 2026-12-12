# Paper trading + personal dashboard

Status: **phases 1–3 shipped in the Python server; the Rust port is phase 4.**
An account you own inside Tradeview, with a dashboard that answers "how am I
actually doing?" without a broker, a paid API, or a third-party UI.

## 1. Decisions

| Question | Decision | Why |
| --- | --- | --- |
| Where does the account live? | Local SQLite in `data/state.db`, next to watchlists | Same pattern as watchlists, survives either server, no keys |
| Who fills the orders? | Tradeview's own simulator | Works offline, deterministic, testable, no brokerage account |
| Alpaca paper? | Optional second backend behind the same interface, later | Keep the door open without making keys mandatory |
| Currency | Phase 1: USD only. Phase 2: native currency + stored FX rate | FX math is the single biggest source of wrong P&L |
| Shorting | Phase 2 | Needs borrow model and is not needed for the first honest dashboard |
| Real orders | **Never** | This stays a simulator. No broker credentials are ever used |

The existing app has no order path at all, so this is additive: no current
behaviour changes and `/quote` stays the only price input.

## 2. Data model

Append-only ledger; positions and P&L are **derived**, never stored as truth.
That removes the classic "position says 10 shares, ledger says 8" drift.

```sql
CREATE TABLE paper_accounts (
    id            INTEGER PRIMARY KEY CHECK (id = 1),  -- single personal account
    base_currency TEXT NOT NULL DEFAULT 'USD',
    starting_cash REAL NOT NULL,
    created_at    TEXT NOT NULL,
    -- cash is never stored: it is replayed from paper_fills on every read
    reset_at      TEXT
);

CREATE TABLE paper_orders (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    client_order_id  TEXT NOT NULL UNIQUE,      -- idempotency
    symbol           TEXT NOT NULL,
    side             TEXT NOT NULL,             -- buy | sell
    order_type       TEXT NOT NULL,             -- market | limit | stop | stop_limit
    qty              REAL,                      -- exactly one of qty / notional
    notional         REAL,
    limit_price      REAL,
    stop_price       REAL,
    tif              TEXT NOT NULL DEFAULT 'day',   -- day | gtc
    status           TEXT NOT NULL,             -- new | accepted | partially_filled | filled | canceled | rejected | expired
    reject_reason    TEXT,
    filled_qty       REAL NOT NULL DEFAULT 0,
    avg_fill_price   REAL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    submitted_session TEXT,                     -- pre | open | post | closed at submit
    expires_at       TEXT
);

CREATE TABLE paper_fills (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER NOT NULL REFERENCES paper_orders(id) ON DELETE CASCADE,
    symbol       TEXT NOT NULL,
    side         TEXT NOT NULL,
    qty          REAL NOT NULL,
    price        REAL NOT NULL,
    fees         REAL NOT NULL DEFAULT 0,
    filled_at    TEXT NOT NULL,
    quote_source TEXT,                          -- yfinance | alpaca | cache
    slippage_bps REAL
);

CREATE TABLE paper_snapshots (
    taken_on      TEXT PRIMARY KEY,             -- YYYY-MM-DD, one mark per day
    cash          REAL NOT NULL,
    positions_value REAL NOT NULL,
    equity        REAL NOT NULL,
    realized_pnl  REAL NOT NULL,
    unrealized_pnl REAL NOT NULL,
    updated_at    TEXT NOT NULL               -- throttles rewrites of today's row
);

CREATE TABLE paper_events (                     -- audit trail, useful for debugging fills
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    kind       TEXT NOT NULL,                   -- submit | fill | cancel | reject | reset | dividend
    order_id   INTEGER,
    detail     TEXT
);
```

Indexes: `paper_orders(status)`, `paper_fills(symbol, filled_at)`,
`paper_orders(symbol, created_at)`.

## 3. Fill model (the part that must be honest)

Free data is delayed, so a fill cannot be "the price right now". The simulator
must state its assumptions and the UI must repeat them.

- **Trigger** — reconciliation runs on any `/paper/*` request (no background
  thread, matching how the rest of the app works), plus the dashboard's 5 s poll.
- **Market order** — fills at the newest quote mid ± `slippage_bps` (default 5),
  but only while the venue session is `open` or `post`. Outside the session it
  stays `accepted` and fills on the next open. `tif=day` expires at the venue close.
- **Limit** — fills when the quote trades at or through the limit; buy fills at
  `min(limit, ask)`, sell at `max(limit, bid)`. No fill = stays working.
- **Stop** — becomes a market order when the quote crosses the stop.
- **Partial fills** — not modelled in phase 1 (all or nothing). Documented in the
  UI as `simulated fill`.
- **Fees** — zero commission by default; `slippage_bps` is the modelled cost and
  is shown on every fill.
- **Cash** — buys require `cash >= qty * price * (1 + safety_bps)`; otherwise
  `rejected` with `insufficient_cash`. No margin, ever.
- **Idempotency** — `client_order_id` unique; a retried submit returns the
  existing order instead of trading twice.
- **Concurrency** — a fill transition is a single `UPDATE ... WHERE status IN
  ('accepted','new')`; if it returns 0 rows another request already filled it.
  This keeps the Python and Rust servers safe against the shared `state.db`.

Reconciliation pseudocode:

```python
for order in working_orders():
    quote = await quotes.get(order.symbol)
    if not session_open(order.symbol, quote.ts):
        continue
    if triggered(order, quote):
        px = fill_price(order, quote, slippage_bps)
        with db.transaction():
            if db.cas_order(order.id, ("new", "accepted"), "filled"):
                db.insert_fill(...); db.apply_cash(...); db.log_event(...)
```

## 4. API

All under `/paper`, same JSON error envelope as the rest of the app.
Implemented in `app/api/routes_paper.py`, `app/services/paper.py` and
`app/storage/paper.py`; the dashboard is `app/web/js/paper.js` and the chart
dock is `app/web/js/trade-panel.js`.

Funds are **contributed capital**: `starting_cash` grows with each deposit and
shrinks with each withdrawal, so `total_pnl = equity − contributed` keeps
measuring trading profit instead of the account's size. Withdrawals are capped
at settled cash.

Bracket exits are created only after the entry fills. The take-profit limit and
the stop-loss stop are both GTC sells of the filled quantity in one `oco_group`;
filling one cancels the other in the same transaction, and the pair reserves the
position once (at the larger leg) rather than twice.

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/paper/account` | cash, equity, buying power, day P&L, base currency |
| POST | `/paper/account` | create / configure starting cash (409 if exists) |
| POST | `/paper/account/reset` | wipe ledger, keep watchlists; requires `{"confirm": true}` |
| POST | `/paper/orders` | submit; returns the order with `status` |
| GET | `/paper/orders?status=working` | `working` = new/accepted/partially_filled |
| GET | `/paper/orders/{id}` | single order with fills |
| DELETE | `/paper/orders/{id}` | cancel if still working |
| GET | `/paper/positions` | symbol, qty, avg cost, market value, unrealized, weight |
| GET | `/paper/fills` | ledger, newest first, `?symbol=` |
| GET | `/paper/performance?range=1m\|3m\|1y\|all` | return, win rate, profit factor, max drawdown, exposure, daily curve |
| POST | `/paper/mark` | force revaluation + snapshot (dev/tests; UI calls it on load) |

Performance is computed from `paper_snapshots` plus the current mark, so the
equity curve exists from day one and does not need a cron job.

## 5. Dashboard (own page, not a third-party UI)

New `paper` page in the rail and mobile nav: **Paper**.

1. **Account header** — equity, cash, buying power, day P&L, total return, and a
   persistent `SIMULATED · DELAYED DATA` badge.
2. **Equity curve** — daily snapshots, drawdown shading, range switch. Reuse the
   canvas primitives in `app/web/js/chart.js`; a small dedicated line renderer is
   enough and avoids coupling the trading chart to portfolio data.
3. **Order ticket** — side, market/limit/stop, qty or notional, symbol from the
   existing command palette. Shows estimated cost, modelled slippage and the cash
   it will leave before submit.
4. **Positions** — sortable, with weight, unrealised P&L, day change, and a
   "trade" button that pre-fills the ticket. Clicking a row opens the chart.
5. **Orders / fills** — working and historical, with reject reasons spelled out
   in plain language.
6. **Stats** — win rate, avg win vs avg loss, profit factor, max drawdown,
   turnover, best/worst trade. Only shown once there are ≥ 10 closed trades,
   otherwise "not enough history yet" instead of a misleading 100% win rate.

Empty state matters: a fresh account points at the screener and says the first
trade needs a symbol.

## 6. Rust parity

`crates/tv-server` already uses SQLite for watchlists, so the engine ports
directly. Rules:

- Port the schema and the fill transition verbatim (`UPDATE ... WHERE status IN (...)`).
- Keep the same JSON field names and the same `slippage_bps` default.
- Add `/paper/*` to `scripts/parity_report.py` using a **seeded fixture DB**
  (fixed account, fixed orders, mocked quotes) so runs are deterministic.
- Because both servers share `data/state.db`, the parity fixture should copy the
  DB to a temp path per run and the two servers must not reconcile the same
  account simultaneously. Document "run one paper server at a time".

Ship Python first, then port — the same order the rest of the project used, so
the Python implementation stays the reference the Rust code is checked against.

## 7. Phases

| Phase | Scope | Deliverable |
| --- | --- | --- |
| 1 ✅ | Schema, ledger, market/limit/stop fills, cash checks, `/paper/account`, `/paper/orders`, `/paper/positions` | `curl` a buy, see the position |
| 2 ✅ | Dashboard page: header, ticket, positions, orders, equity curve | usable personal dashboard |
| 3 ✅ | Performance stats, snapshots, reset, plain-language reject reasons, bracket TP/SL (OCO), deposits/withdrawals, one-click close, TradingView-style chart dock and header Buy/Sell | "how am I doing?" answer, with funds and exits managed from the chart |
| 4 | Rust port + parity fixtures (Rust answers `/paper/*` with 501 until then) | both servers agree |
| 5 | Multi-currency (native + FX at fill), dividends credited from `corporate_actions.parquet` | non-US venues tradable |
| 6 | Shorting, partial fills, optional Alpaca paper backend | completeness, only if wanted |

Phase 1–2 is the first usable milestone: an account you can trade by hand and
look at. Everything after that is refinement.

## 8. Tests

- Fill math: market buy/sell, slippage direction, limit not crossed, stop
  triggered, stop-limit gap.
- Session gating: order submitted at 03:00 ET stays working; `tif=day` expires.
- Cash: buy beyond cash rejected, sell without position rejected, exact-cash buy.
- Idempotency: same `client_order_id` twice → one order, one fill.
- Ledger: positions and cash rebuilt from fills equal the denormalised values.
- P&L: avg cost after two buys, realised P&L after a partial sell, equity =
  cash + market value.
- Reset: ledger cleared, watchlists untouched, snapshots cleared.
- Parity: same fixture through both servers → identical JSON.

All with an injected clock and mocked quotes; no live network, matching the
existing suite.

## 9. Explicit non-goals

- No real brokerage orders, no API keys required, no margin, no borrow, no
  options or futures, no tax lots (FIFO average only in phase 1).
- No claim that simulated fills match a real venue. The UI says `simulated`
  everywhere, and the fill price is the delayed quote plus modelled slippage.
- Not investment advice.
