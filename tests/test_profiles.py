"""Per-profile isolation: one database each, $100k seeded paper, legacy migration."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.profiles import STARTING_CASH, build_profiles, for_request, resolve
from app.storage.paper import PaperStore
from app.storage.state_db import StateDB


@pytest.fixture()
def profiles(tmp_path):
    # The services only hold the quote service; no network is touched here.
    return build_profiles(tmp_path, quotes=object())


def test_starting_cash_is_one_hundred_thousand():
    assert STARTING_CASH == 100_000.0


def test_each_profile_gets_its_own_database(tmp_path, profiles):
    ibrahim = tmp_path / "profiles" / "ibrahim.db"
    johnny = tmp_path / "profiles" / "johnny.db"
    assert ibrahim.is_file() and johnny.is_file()
    assert set(profiles) == {"ibrahim", "johnny"}


def test_claiming_seeds_the_paper_account_with_100k(profiles):
    account = profiles["johnny"].ensure_account()
    assert account is not None
    assert account["starting_cash"] == 100_000.0
    assert profiles["johnny"].paper_store.get_account()["base_currency"] == "USD"
    # Seeding twice is a no-op, not a conflict.
    assert profiles["johnny"].ensure_account() is None
    assert profiles["ibrahim"].paper_store.get_account() is None


def test_paper_ledgers_are_isolated(profiles):
    profiles["ibrahim"].ensure_account()
    profiles["johnny"].ensure_account()
    ibrahim_order = profiles["ibrahim"].paper_store.insert_order(
        {"symbol": "AAPL", "side": "buy", "order_type": "market", "qty": 1}
    )
    assert ibrahim_order["symbol"] == "AAPL"
    assert [o["symbol"] for o in profiles["ibrahim"].paper_store.list_orders()] == ["AAPL"]
    assert profiles["johnny"].paper_store.list_orders() == []


def test_watchlists_are_isolated(profiles):
    created = profiles["ibrahim"].db.create_watchlist("Owner list")
    profiles["ibrahim"].db.add_item(created["id"], "AAPL")
    assert [w["name"] for w in profiles["ibrahim"].db.list_watchlists()] == ["Owner list"]
    assert profiles["johnny"].db.list_watchlists() == []


def test_a_legacy_state_db_is_copied_into_the_owner_profile(tmp_path):
    legacy = tmp_path / "state.db"
    db = StateDB(legacy)
    created = db.create_watchlist("Before profiles")
    db.add_item(created["id"], "MSFT")
    PaperStore(legacy).create_account(25_000.0)

    profiles = build_profiles(tmp_path, quotes=object())

    inherited = profiles["ibrahim"].db.list_watchlists()
    assert [w["name"] for w in inherited] == ["Before profiles"]
    assert profiles["ibrahim"].paper_store.get_account()["starting_cash"] == 25_000.0
    # Copy, not move: the original file is left as a fallback.
    assert legacy.is_file()
    assert profiles["johnny"].db.list_watchlists() == []


def test_a_legacy_copy_never_overwrites_an_existing_profile(tmp_path):
    profiles = build_profiles(tmp_path, quotes=object())
    created = profiles["ibrahim"].db.create_watchlist("Current")
    # A stale state.db appears after the profile already exists.
    StateDB(tmp_path / "state.db").create_watchlist("Legacy")

    rebuilt = build_profiles(tmp_path, quotes=object())
    names = [w["name"] for w in rebuilt["ibrahim"].db.list_watchlists()]
    assert names == ["Current"]
    assert created["name"] == "Current"


def test_for_request_uses_the_signed_profile(profiles):
    request = SimpleNamespace(
        state=SimpleNamespace(profile="johnny"),
        app=SimpleNamespace(state=SimpleNamespace(profiles=profiles)),
    )
    assert for_request(request) is profiles["johnny"]

    anonymous = SimpleNamespace(
        state=SimpleNamespace(),
        app=SimpleNamespace(state=SimpleNamespace(profiles=profiles)),
    )
    assert for_request(anonymous) is profiles["ibrahim"]

    unknown = SimpleNamespace(
        state=SimpleNamespace(profile="intruder"),
        app=SimpleNamespace(state=SimpleNamespace(profiles=profiles)),
    )
    assert for_request(unknown) is profiles["ibrahim"]


def test_resolve_falls_back_to_the_owner():
    assert resolve("johnny") == "johnny"
    assert resolve("nope") == "ibrahim"
    assert resolve(None) == "ibrahim"
