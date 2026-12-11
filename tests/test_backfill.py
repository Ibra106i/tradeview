"""scripts.backfill exit-code contract (D1(h))."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.models import Timeframe
from app.providers.base import AllProvidersFailed, ProviderError
from app.services.history import HistoryResult
from scripts import backfill as backfill_module

GAP = (
    datetime(2026, 4, 1, 13, 30, tzinfo=timezone.utc),
    datetime(2026, 4, 30, 20, 0, tzinfo=timezone.utc),
)


class FakeHistory:
    def __init__(self, *, added: int, missing: list, fail: bool = False):
        self.added = added
        self.missing = missing
        self.fail = fail
        self.rows = 0

    def rows_cached(self, symbol, timeframe):
        return self.rows

    async def get_history(self, **kwargs):
        if self.fail:
            raise AllProvidersFailed("candles", [ProviderError("fake", "down")])
        self.rows += self.added
        return HistoryResult(
            symbol=kwargs["symbol"],
            timeframe=kwargs["timeframe"],
            start=kwargs["start"],
            end=kwargs["end"],
            adjusted=False,
            candles=[],
            missing_ranges=list(self.missing),
        )


class FakeRuntime:
    def __init__(self, history):
        self.history = history
        self.settings = SimpleNamespace(data_dir="/tmp/backfill-test")

    async def aclose(self):
        return None


def _run(monkeypatch, history) -> int:
    runtime = FakeRuntime(history)
    monkeypatch.setattr(backfill_module, "build_runtime", lambda settings: runtime)
    monkeypatch.setattr(
        backfill_module, "get_settings", lambda: SimpleNamespace(data_dir="/tmp/backfill-test")
    )
    import asyncio

    return asyncio.run(backfill_module.backfill(["AAPL"], Timeframe.D1, 1.0))


def test_rows_added_is_success(monkeypatch, capsys):
    code = _run(monkeypatch, FakeHistory(added=5, missing=[]))
    assert code == 0
    assert "AAPL: OK +5 rows" in capsys.readouterr().out


def test_zero_rows_with_expected_sessions_exits_two(monkeypatch, capsys):
    code = _run(monkeypatch, FakeHistory(added=0, missing=[GAP]))
    assert code == 2
    output = capsys.readouterr().out
    assert "AAPL: FAILED +0 rows" in output
    assert "missing_sessions=1" in output


def test_genuinely_up_to_date_is_zero_and_labelled(monkeypatch, capsys):
    code = _run(monkeypatch, FakeHistory(added=0, missing=[]))
    assert code == 0
    assert "AAPL: UP-TO-DATE +0 rows" in capsys.readouterr().out


def test_provider_error_exits_one(monkeypatch, capsys):
    code = _run(monkeypatch, FakeHistory(added=0, missing=[], fail=True))
    assert code == 1
    assert "FAILED (provider error)" in capsys.readouterr().out


def test_partial_fetch_is_reported_but_not_a_failure(monkeypatch, capsys):
    code = _run(monkeypatch, FakeHistory(added=3, missing=[GAP]))
    assert code == 0
    assert "AAPL: PARTIAL +3 rows" in capsys.readouterr().out
