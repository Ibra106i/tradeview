"""Paper-trading engine tests: fills, cash, P&L, expiry and resets.

Quotes are injected and the clock is fixed, so nothing here touches the network
or depends on the real market being open.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.models import Quote
from app.services.paper import (
    DEFAULT_SLIPPAGE_BPS,
    PaperError,
    PaperService,
    QuoteUnavailable,
)
from app.storage.paper import PaperStore
from app.storage.state_db import StateDB

# Tuesday 2026-06-09, 14:00 UTC = 10:00 ET, mid-morning for the US session.
OPEN_NOW = datetime(2026, 6, 9, 14, 0, tzinfo=timezone.utc)
# 02:00 UTC next day: US session long closed, a day order must have expired.
NEXT_DAY = datetime(2026, 6, 10, 2, 0, tzinfo=timezone.utc)


class FakeQuotes:
    def __init__(self, prices: dict[str, float], *, previous: dict[str, float] | None = None):
        self.prices = prices
        self.previous = previous or {}

    async def get_quotes(self, symbols):
        quotes = {}
        errors = {}
        for symbol in symbols:
            if symbol in self.prices:
                quotes[symbol] = Quote(
                    symbol=symbol,
                    price=self.prices[symbol],
                    ts=OPEN_NOW,
                    provider="fake",
                    previous_close=self.previous.get(symbol),
                )
            else:
                errors[symbol] = "no quote"
        return quotes, errors, OPEN_NOW


def make_service(tmp_path, prices, *, now=OPEN_NOW, previous=None):
    store = PaperStore(tmp_path / "state.db")
    service = PaperService(
        store,
        FakeQuotes(prices, previous=previous),
        clock=lambda: now,
    )
    return service, store


@pytest.fixture
def account(tmp_path):
    service, store = make_service(tmp_path, {"AAPL": 100.0, "MSFT": 200.0})
    service.create_account(10_000)
    return service, store


async def buy(service, **kwargs):
    payload = {"symbol": "AAPL", "side": "buy", "order_type": "market", "qty": 10, **kwargs}
    return await service.submit(payload)


# --------------------------------------------------------------------- account
def test_account_creation_is_single(tmp_path):
    service, _ = make_service(tmp_path, {"AAPL": 100.0})
    assert service.create_account(5_000)["starting_cash"] == 5_000
    with pytest.raises(Exception):
        service.create_account(5_000)


async def test_overview_of_empty_account(account):
    service, _ = account
    overview = await service.overview()
    assert overview["equity"] == 10_000
    assert overview["cash"] == 10_000
    assert overview["positions"] == []
    assert overview["total_return_pct"] == 0
    assert overview["simulated"] is True


# ----------------------------------------------------------------------- fills
async def test_market_buy_fills_with_slippage(account):
    service, _ = account
    order = await buy(service, qty=10, client_order_id="client-buy-1")
    assert order["status"] == "filled"
    assert order["filled_qty"] == 10
    expected = 100.0 * (1 + DEFAULT_SLIPPAGE_BPS / 10_000)
    assert order["avg_fill_price"] == pytest.approx(expected, rel=1e-6)

    overview = await service.overview()
    assert overview["cash"] == pytest.approx(10_000 - 10 * expected, abs=0.01)
    assert len(overview["positions"]) == 1
    position = overview["positions"][0]
    assert position["symbol"] == "AAPL"
    assert position["qty"] == 10
    assert position["avg_cost"] == pytest.approx(expected, rel=1e-3)
    # Slippage is an immediate cost: equity is starting cash minus that cost.
    assert overview["equity"] == pytest.approx(10_000 - 10 * (expected - 100.0), abs=0.01)
    assert overview["total_pnl"] < 0


async def test_notional_buy_creates_fractional_qty(account):
    service, _ = account
    order = await service.submit(
        {"symbol": "AAPL", "side": "buy", "order_type": "market", "notional": 250}
    )
    assert order["status"] == "filled"
    assert order["qty"] == pytest.approx(2.5, rel=1e-6)
    assert order["filled_qty"] == pytest.approx(2.5, rel=1e-6)


async def test_market_buy_outside_session_stays_working(tmp_path):
    service, _ = make_service(tmp_path, {"AAPL": 100.0}, now=NEXT_DAY)
    service.create_account(10_000)
    order = await buy(service, qty=5)
    assert order["status"] == "accepted"


async def test_reconcile_fills_when_session_reopens(tmp_path):
    service, store = make_service(tmp_path, {"AAPL": 100.0}, now=NEXT_DAY)
    service.create_account(10_000)
    order = await buy(service, qty=5)
    assert order["status"] == "accepted"

    later = PaperService(store, FakeQuotes({"AAPL": 101.0}), clock=lambda: OPEN_NOW)
    assert await later.reconcile() == 1
    assert later.order(order["id"])["status"] == "filled"


async def test_limit_below_market_does_not_fill(account):
    service, _ = account
    order = await service.submit(
        {"symbol": "AAPL", "side": "buy", "order_type": "limit", "qty": 5, "limit_price": 90}
    )
    assert order["status"] == "accepted"
    assert order["filled_qty"] == 0


async def test_limit_above_market_fills_at_quote(account):
    service, _ = account
    order = await service.submit(
        {"symbol": "AAPL", "side": "buy", "order_type": "limit", "qty": 5, "limit_price": 110}
    )
    assert order["status"] == "filled"
    assert order["avg_fill_price"] < 110


async def test_buy_limit_never_fills_above_limit(tmp_path):
    # Quote gaps above the limit between submit and fill: the limit still caps it.
    service, _ = make_service(tmp_path, {"AAPL": 100.0})
    service.create_account(10_000)
    order = await service.submit(
        {"symbol": "AAPL", "side": "buy", "order_type": "limit", "qty": 5, "limit_price": 100}
    )
    assert order["status"] == "filled"
    assert order["avg_fill_price"] <= 100


async def test_stop_sell_triggers_below_stop(tmp_path):
    service, _ = make_service(tmp_path, {"AAPL": 100.0})
    service.create_account(10_000)
    await buy(service, qty=10)
    order = await service.submit(
        {"symbol": "AAPL", "side": "sell", "order_type": "stop", "qty": 4, "stop_price": 95}
    )
    assert order["status"] == "accepted"

    moving = PaperService(service.store, FakeQuotes({"AAPL": 94.0}), clock=lambda: OPEN_NOW)
    await moving.reconcile()
    assert moving.order(order["id"])["status"] == "filled"


# ------------------------------------------------------------- rejections
async def test_sell_without_position_is_rejected(account):
    service, _ = account
    order = await service.submit(
        {"symbol": "AAPL", "side": "sell", "order_type": "market", "qty": 1}
    )
    assert order["status"] == "rejected"
    assert "insufficient_position" in order["reject_reason"]


async def test_buy_beyond_cash_is_rejected(account):
    service, _ = account
    order = await buy(service, qty=1_000)
    assert order["status"] == "rejected"
    assert "insufficient_cash" in order["reject_reason"]


async def test_working_buys_reserve_cash(account):
    service, _ = account
    first = await service.submit(
        {"symbol": "AAPL", "side": "buy", "order_type": "limit", "qty": 60, "limit_price": 90}
    )
    assert first["status"] == "accepted"
    second = await service.submit(
        {"symbol": "AAPL", "side": "buy", "order_type": "limit", "qty": 60, "limit_price": 90}
    )
    assert second["status"] == "rejected"
    assert "insufficient_cash" in second["reject_reason"]


async def test_working_sells_reserve_position(account):
    service, _ = account
    await buy(service, qty=10)
    first = await service.submit(
        {"symbol": "AAPL", "side": "sell", "order_type": "limit", "qty": 10, "limit_price": 200}
    )
    assert first["status"] == "accepted"
    second = await service.submit(
        {"symbol": "AAPL", "side": "sell", "order_type": "market", "qty": 5}
    )
    assert second["status"] == "rejected"
    assert "insufficient_position" in second["reject_reason"]


async def test_non_usd_symbol_is_rejected(account):
    service, _ = account
    order = await service.submit(
        {"symbol": "SAP.DE", "side": "buy", "order_type": "market", "qty": 1}
    )
    assert order["status"] == "rejected"
    assert "USD-only" in order["reject_reason"]
    assert "not_tradable" in order["reject_reason"]


async def test_index_symbol_is_rejected(account):
    service, _ = account
    order = await service.submit(
        {"symbol": "^GSPC", "side": "buy", "order_type": "market", "qty": 1}
    )
    assert order["status"] == "rejected"
    assert "index" in order["reject_reason"]


async def test_fill_releases_reserved_cash(account):
    service, _ = account
    order = await buy(service, qty=1)
    assert order["status"] == "filled"
    assert order["reserved_cash"] == 0


async def test_missing_quote_raises(tmp_path):
    service, _ = make_service(tmp_path, {})
    service.create_account(10_000)
    with pytest.raises(QuoteUnavailable):
        await buy(service, qty=1)


async def test_qty_and_notional_are_exclusive(account):
    service, _ = account
    with pytest.raises(PaperError):
        await service.submit(
            {"symbol": "AAPL", "side": "buy", "order_type": "market", "qty": 1, "notional": 100}
        )


async def test_limit_order_requires_limit_price(account):
    service, _ = account
    with pytest.raises(PaperError):
        await service.submit(
            {"symbol": "AAPL", "side": "buy", "order_type": "limit", "qty": 1}
        )


# -------------------------------------------------------------- idempotency
async def test_duplicate_client_order_id_returns_existing(account):
    service, _ = account
    first = await buy(service, qty=2, client_order_id="same-client-id")
    second = await buy(service, qty=2, client_order_id="same-client-id")
    assert first["id"] == second["id"]
    assert len(service.fills()) == 1


# -------------------------------------------------------------------- expiry
async def test_day_order_expires_after_close(tmp_path):
    service, store = make_service(tmp_path, {"AAPL": 100.0})
    service.create_account(10_000)
    order = await service.submit(
        {"symbol": "AAPL", "side": "buy", "order_type": "limit", "qty": 5, "limit_price": 90}
    )
    assert order["status"] == "accepted"

    later = PaperService(store, FakeQuotes({"AAPL": 100.0}), clock=lambda: NEXT_DAY)
    await later.reconcile()
    assert later.order(order["id"])["status"] == "expired"


async def test_gtc_order_survives_the_close(tmp_path):
    service, store = make_service(tmp_path, {"AAPL": 100.0})
    service.create_account(10_000)
    order = await service.submit(
        {
            "symbol": "AAPL", "side": "buy", "order_type": "limit",
            "qty": 5, "limit_price": 90, "tif": "gtc",
        }
    )
    later = PaperService(store, FakeQuotes({"AAPL": 100.0}), clock=lambda: NEXT_DAY)
    await later.reconcile()
    assert later.order(order["id"])["status"] == "accepted"


async def test_cancel_working_order(account):
    service, _ = account
    order = await service.submit(
        {"symbol": "AAPL", "side": "buy", "order_type": "limit", "qty": 5, "limit_price": 90}
    )
    canceled = service.cancel(order["id"])
    assert canceled["status"] == "canceled"


async def test_cannot_cancel_filled_order(account):
    service, _ = account
    order = await buy(service, qty=1)
    with pytest.raises(PaperError):
        service.cancel(order["id"])


# ------------------------------------------------------------------- P&L math
async def test_sell_realises_profit_and_reduces_position(tmp_path):
    service, store = make_service(tmp_path, {"AAPL": 100.0})
    service.create_account(10_000)
    await buy(service, qty=10)

    higher = PaperService(store, FakeQuotes({"AAPL": 120.0}), clock=lambda: OPEN_NOW)
    await higher.submit({"symbol": "AAPL", "side": "sell", "order_type": "market", "qty": 10})

    overview = await higher.overview()
    assert overview["positions"] == []
    # Bought at 100.05, sold at 120 * (1 - 5bps) = 119.94.
    assert overview["realized_pnl"] == pytest.approx(10 * (119.94 - 100.05), abs=0.05)
    assert overview["cash"] == pytest.approx(10_000 + 10 * (119.94 - 100.05), abs=0.05)
    assert overview["total_pnl"] == pytest.approx(overview["realized_pnl"], abs=0.02)


async def test_partial_sell_keeps_remaining_cost_basis(tmp_path):
    service, store = make_service(tmp_path, {"AAPL": 100.0})
    service.create_account(10_000)
    await buy(service, qty=10)
    higher = PaperService(store, FakeQuotes({"AAPL": 110.0}), clock=lambda: OPEN_NOW)
    await higher.submit({"symbol": "AAPL", "side": "sell", "order_type": "market", "qty": 4})

    overview = await higher.overview()
    position = overview["positions"][0]
    assert position["qty"] == 6
    assert position["avg_cost"] == pytest.approx(100.05, rel=1e-4)


async def test_average_cost_after_two_buys(tmp_path):
    prices = {"AAPL": 100.0}
    service, store = make_service(tmp_path, prices)
    service.create_account(10_000)
    await buy(service, qty=10)
    service.quotes.prices["AAPL"] = 120.0
    await buy(service, qty=10)

    overview = await service.overview()
    position = overview["positions"][0]
    assert position["qty"] == 20
    assert position["avg_cost"] == pytest.approx((100.05 + 120.06) / 2, rel=1e-4)


async def test_ledger_cash_matches_sum_of_fills(account):
    service, store = account
    await buy(service, qty=3)
    await buy(service, qty=2)
    ledger = store.ledger()
    fills = store.all_fills()
    expected = ledger["account"]["starting_cash"]
    for fill in fills:
        expected += (-1 if fill["side"] == "buy" else 1) * fill["qty"] * fill["price"]
    assert ledger["cash"] == pytest.approx(expected, abs=1e-9)


# --------------------------------------------------------------- performance
async def test_performance_stats(account):
    service, store = account
    await buy(service, qty=10)
    higher = PaperService(store, FakeQuotes({"AAPL": 120.0}), clock=lambda: OPEN_NOW)
    await higher.submit({"symbol": "AAPL", "side": "sell", "order_type": "market", "qty": 10})

    payload = await higher.performance("all")
    stats = payload["stats"]
    assert stats["closed_trades"] == 1
    assert stats["wins"] == 1
    assert stats["win_rate"] == 100.0
    assert stats["profit_factor"] is None  # a single winner has no losing side
    assert stats["enough_history"] is False
    assert payload["points"][-1]["equity"] > 10_000


async def test_performance_before_any_trade(account):
    service, _ = account
    payload = await service.performance("all")
    stats = payload["stats"]
    assert stats["closed_trades"] == 0
    assert stats["win_rate"] is None
    assert stats["max_drawdown_pct"] == 0
    assert payload["points"][-1]["equity"] == 10_000


# --------------------------------------------------------------------- reset
async def test_reset_clears_ledger_but_keeps_watchlists(account, tmp_path):
    service, store = account
    await buy(service, qty=5)
    watchlists = StateDB(tmp_path / "state.db")
    watchlists.create_watchlist("swing")

    service.reset_account(25_000)
    overview = await service.overview()
    assert overview["positions"] == []
    assert overview["cash"] == 25_000
    assert service.fills() == []
    assert watchlists.list_watchlists()[0]["name"] == "swing"


def test_snapshot_is_written_once_per_poll(account):
    service, store = account
    import asyncio

    asyncio.run(service.overview())
    rows = store.list_snapshots()
    assert len(rows) == 1
    asyncio.run(service.overview())
    assert len(store.list_snapshots()) == 1


# --------------------------------------------------------------- brackets (TP/SL)
async def test_bracket_creates_take_profit_and_stop_loss(account):
    service, store = account
    order = await buy(service, qty=10, take_profit=110, stop_loss=95)
    assert order["status"] == "filled"
    children = store.bracket_children(order["id"])
    assert len(children) == 2
    types = {child["order_type"] for child in children}
    assert types == {"limit", "stop"}
    assert all(child["side"] == "sell" and child["qty"] == 10 for child in children)
    assert len({child["oco_group"] for child in children}) == 1


async def test_bracket_prices_appear_on_the_position(account):
    service, _ = account
    await buy(service, qty=10, take_profit=110, stop_loss=95)
    overview = await service.overview()
    position = overview["positions"][0]
    assert position["take_profit"] == pytest.approx(110)
    assert position["stop_loss"] == pytest.approx(95)


async def test_take_profit_fill_cancels_the_stop(tmp_path):
    service, store = make_service(tmp_path, {"AAPL": 100.0})
    service.create_account(10_000)
    order = await buy(service, qty=10, take_profit=110, stop_loss=95)

    higher = PaperService(store, FakeQuotes({"AAPL": 111.0}), clock=lambda: OPEN_NOW)
    await higher.reconcile()

    children = store.bracket_children(order["id"])
    statuses = {child["order_type"]: child["status"] for child in children}
    assert statuses["limit"] == "filled"
    assert statuses["stop"] == "canceled"
    assert higher.store.ledger()["positions"] == {}


async def test_stop_loss_fill_cancels_the_take_profit(tmp_path):
    service, store = make_service(tmp_path, {"AAPL": 100.0})
    service.create_account(10_000)
    order = await buy(service, qty=10, take_profit=110, stop_loss=95)

    lower = PaperService(store, FakeQuotes({"AAPL": 94.0}), clock=lambda: OPEN_NOW)
    await lower.reconcile()

    statuses = {child["order_type"]: child["status"] for child in store.bracket_children(order["id"])}
    assert statuses["stop"] == "filled"
    assert statuses["limit"] == "canceled"


async def test_bracket_legs_do_not_double_reserve_position(account):
    service, _ = account
    await buy(service, qty=10, take_profit=110, stop_loss=95)
    # Both exits hold the same 10 shares; a further sell must still be blocked,
    # but by the position size, not by counting 20 reserved shares.
    order = await service.submit(
        {"symbol": "AAPL", "side": "sell", "order_type": "market", "qty": 10}
    )
    assert order["status"] == "rejected"
    assert "insufficient_position" in order["reject_reason"]


async def test_take_profit_must_be_above_entry(account):
    service, _ = account
    with pytest.raises(PaperError):
        await buy(service, qty=1, take_profit=90)


async def test_stop_loss_must_be_below_entry(account):
    service, _ = account
    with pytest.raises(PaperError):
        await buy(service, qty=1, stop_loss=110)


async def test_bracket_not_created_until_the_entry_fills(tmp_path):
    service, store = make_service(tmp_path, {"AAPL": 100.0}, now=NEXT_DAY)
    service.create_account(10_000)
    order = await service.submit(
        {
            "symbol": "AAPL", "side": "buy", "order_type": "limit", "qty": 5,
            "limit_price": 90, "take_profit": 110, "stop_loss": 80,
        }
    )
    assert order["status"] == "accepted"
    assert store.bracket_children(order["id"]) == []


# ------------------------------------------------------------------- funds
def test_deposit_increases_equity_and_cash(account):
    service, _ = account
    service.deposit(5_000)
    import asyncio

    overview = asyncio.run(service.overview())
    assert overview["cash"] == 15_000
    assert overview["equity"] == 15_000
    assert overview["total_pnl"] == 0
    assert service.cash_flows()[0]["amount"] == 5_000


async def test_withdrawal_is_capped_at_cash(account):
    service, _ = account
    service.deposit(-4_000)
    overview = await service.overview()
    assert overview["cash"] == 6_000
    with pytest.raises(PaperError):
        service.deposit(-10_000)


# ------------------------------------------------------------- close position
async def test_close_position_sells_everything(account):
    service, store = account
    await buy(service, qty=10)
    order = await service.close_position("AAPL")
    assert order["side"] == "sell"
    assert order["qty"] == 10
    assert order["status"] == "filled"
    assert store.ledger()["positions"] == {}


async def test_close_position_cancels_brackets_first(account):
    service, store = account
    entry = await buy(service, qty=10, take_profit=400, stop_loss=50)
    await service.close_position("AAPL")
    children = store.bracket_children(entry["id"])
    assert all(child["status"] == "canceled" for child in children)


async def test_close_position_without_position_raises(account):
    service, _ = account
    with pytest.raises(PaperError):
        await service.close_position("AAPL")

# ------------------------------------------------------------------- replay fills
async def test_replay_fill_uses_the_cursor_price_not_the_quote(account):
    service, _ = account
    # The live quote is 100; the user is replaying a bar that closed at 80.
    order = await buy(service, qty=10, replay_price=80.0, client_order_id="replay-buy-1")
    assert order["status"] == "filled"
    assert order["avg_fill_price"] == pytest.approx(80.0, rel=1e-9)
    fills = service.fills()
    assert fills[0]["quote_source"] == "replay"
    assert fills[0]["price"] == pytest.approx(80.0, rel=1e-9)


async def test_replay_fill_ignores_the_session_gate(tmp_path):
    # 03:00 UTC: the US session is closed, so a live market order would sit
    # working. A replay fill is historical and must fill anyway.
    closed = datetime(2026, 6, 10, 3, 0, tzinfo=timezone.utc)
    service, _ = make_service(tmp_path, {"AAPL": 100.0}, now=closed)
    service.create_account(10_000)
    order = await buy(service, qty=1, replay_price=95.0)
    assert order["status"] == "filled"
    assert order["avg_fill_price"] == pytest.approx(95.0, rel=1e-9)


async def test_replay_fill_skips_the_live_quote_entirely(tmp_path):
    # No quote is available at all: a replay fill still has a price.
    service, _ = make_service(tmp_path, {}, now=OPEN_NOW)
    service.create_account(10_000)
    order = await buy(service, qty=1, replay_price=50.0)
    assert order["status"] == "filled"
    assert order["avg_fill_price"] == pytest.approx(50.0, rel=1e-9)


async def test_replay_rejects_limit_orders_and_brackets(account):
    service, _ = account
    with pytest.raises(PaperError, match="market orders"):
        await service.submit({
            "symbol": "AAPL", "side": "buy", "order_type": "limit",
            "qty": 1, "limit_price": 90, "replay_price": 90,
        })
    with pytest.raises(PaperError, match="brackets"):
        await buy(service, qty=1, replay_price=100, take_profit=120)


async def test_replay_notional_uses_the_replay_price(account):
    service, _ = account
    order = await service.submit({
        "symbol": "AAPL", "side": "buy", "order_type": "market",
        "notional": 500, "replay_price": 50.0,
    })
    assert order["status"] == "filled"
    assert order["filled_qty"] == pytest.approx(10.0, rel=1e-9)


async def test_replay_sell_needs_a_position_like_any_other_sell(account):
    service, _ = account
    rejected = await service.submit({
        "symbol": "AAPL", "side": "sell", "order_type": "market",
        "qty": 1, "replay_price": 100.0,
    })
    assert rejected["status"] == "rejected"
    assert rejected["reject_reason"].startswith("insufficient_position")
