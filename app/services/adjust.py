"""Read-time corporate action adjustment.

Raw candles are stored unadjusted and never modified. Adjustment is applied to a
*copy* of the requested slice.

The rule that matters: a provider's prices are either untouched by splits (RAW)
or already divided by every split that happened before the download
(SPLIT_ADJUSTED — Yahoo/yfinance). Applying a split to a SPLIT_ADJUSTED row that
was fetched *after* the split divides it a second time, which is how a 10x
discontinuity gets created. So for every split with ex-date ``d`` and every row:

    apply iff  row.ts < d  AND  (basis == RAW  OR  the row predates ``d``)

"the row predates d" means its persisted ``fetched_at`` date is before ``d``, or
the row has no ``fetched_at`` (unknown provenance is treated as older).

* Split ratio r (new shares per old share): prices / r, volume * r.
* Cash dividend d: bars strictly before the ex-date are scaled by
  ``(prev_close - d) / prev_close`` where ``prev_close`` is the last adjusted
  close before the ex-date. This is the usual back-adjustment approximation.
  The cash amount is expressed in the same units as the prices, so a RAW-basis
  dividend is first divided by any later split ratios.
"""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

from app.models import AdjustmentBasis

log = logging.getLogger(__name__)

PRICE_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close")


def apply_corporate_actions(
    frame: pd.DataFrame,
    actions: pd.DataFrame | None,
    *,
    applied: list[dict[str, Any]] | None = None,
) -> pd.DataFrame:
    """Return an adjusted copy of ``frame``.

    ``frame`` may carry per-row ``adjustment_basis`` and ``fetched_at`` columns
    (the normal case for stored candles). Without them every row is assumed to be
    RAW with unknown fetch time, which preserves the pre-v2 behaviour.

    ``applied``, when supplied, is appended with one dict per action that actually
    changed at least one row.
    """
    if frame is None:
        return pd.DataFrame()
    adjusted = frame.copy()
    if adjusted.empty or actions is None or actions.empty:
        return adjusted

    adjusted = adjusted.sort_values("ts").reset_index(drop=True)
    adjusted["ts"] = pd.to_datetime(adjusted["ts"], utc=True)

    if "fetched_at" in adjusted.columns:
        adjusted["fetched_at"] = pd.to_datetime(
            adjusted["fetched_at"], utc=True, errors="coerce"
        )
    else:
        adjusted["fetched_at"] = pd.NaT
    if "adjustment_basis" in adjusted.columns:
        bases = adjusted["adjustment_basis"].astype(str)
    else:
        bases = pd.Series([AdjustmentBasis.RAW.value] * len(adjusted))

    ordered = actions.copy()
    ordered["ts"] = pd.to_datetime(ordered["ts"], utc=True)
    ordered = ordered.sort_values("ts")

    raw_basis = bases == AdjustmentBasis.RAW.value
    fetched_at = adjusted["fetched_at"]
    fetched_date = fetched_at.dt.tz_localize(None).dt.normalize()

    split_ratios: list[tuple[pd.Timestamp, float]] = []
    for action in ordered.itertuples():
        if getattr(action, "action_type", None) != "split":
            continue
        ratio = _as_float(getattr(action, "ratio", None))
        if ratio is not None and ratio > 0 and ratio != 1:
            split_ratios.append((pd.Timestamp(action.ts), ratio))

    for action in ordered.itertuples():
        ex_ts = pd.Timestamp(action.ts)
        before = adjusted["ts"] < ex_ts
        if not before.any():
            continue
        action_type = getattr(action, "action_type", None)

        if action_type == "split":
            ratio = _as_float(getattr(action, "ratio", None))
            if ratio is None or ratio <= 0 or ratio == 1:
                continue
            ex_date = ex_ts.tz_localize(None).normalize()
            needs_split = raw_basis | fetched_at.isna() | (fetched_date < ex_date)
            mask = before & needs_split
            if not mask.any():
                log.debug("split %s on %s skipped: rows already split-adjusted", ratio, ex_ts)
                continue
            for column in PRICE_COLUMNS:
                adjusted.loc[mask, column] = adjusted.loc[mask, column] / ratio
            adjusted.loc[mask, "volume"] = adjusted.loc[mask, "volume"] * ratio
            _record(applied, "split", ex_ts, ratio=ratio, rows=int(mask.sum()))

        elif action_type == "dividend":
            amount = _as_float(getattr(action, "cash_amount", None))
            if amount is None or amount <= 0:
                continue
            amount_basis = str(
                getattr(action, "adjustment_basis", AdjustmentBasis.RAW.value)
            )
            if amount_basis != AdjustmentBasis.SPLIT_ADJUSTED.value:
                # The declared amount is in pre-split dollars; bring it into the
                # same units as the already-rescaled prices.
                later = 1.0
                for split_ts, split_ratio in split_ratios:
                    if split_ts > ex_ts:
                        later *= split_ratio
                amount = amount / later
            prev_close = _as_float(adjusted.loc[before, "close"].iloc[-1])
            if prev_close is None or prev_close <= 0:
                continue
            factor = (prev_close - amount) / prev_close
            if factor <= 0:
                log.debug("skipping dividend %s on %s: factor collapsed", amount, ex_ts)
                continue
            for column in PRICE_COLUMNS:
                adjusted.loc[before, column] = adjusted.loc[before, column] * factor
            adjusted.loc[before, "volume"] = adjusted.loc[before, "volume"] / factor
            _record(
                applied,
                "dividend",
                ex_ts,
                cash_amount=amount,
                rows=int(before.sum()),
            )

    return adjusted


def _record(
    applied: list[dict[str, Any]] | None,
    action_type: str,
    ex_ts: pd.Timestamp,
    **extra: Any,
) -> None:
    if applied is None:
        return
    applied.append(
        {
            "action_type": action_type,
            "ex_date": ex_ts.isoformat(),
            **extra,
        }
    )


def _as_float(value: object) -> float | None:
    try:
        if value is None or pd.isna(value):
            return None
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
