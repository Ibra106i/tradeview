"""Read-time corporate action adjustment.

Raw candles are stored unadjusted and never modified. Adjustment is applied to a
* copy * of the requested slice:

* Split ratio r (new shares per old share): bars strictly before the ex-date get
  prices / r and volume * r.
* Cash dividend d: bars strictly before the ex-date are scaled by
  ``(prev_close - d) / prev_close`` where ``prev_close`` is the last adjusted
  close before the ex-date. This is the usual back-adjustment approximation.
"""

from __future__ import annotations

import logging

import pandas as pd

log = logging.getLogger(__name__)

PRICE_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close")


def apply_corporate_actions(
    frame: pd.DataFrame, actions: pd.DataFrame | None
) -> pd.DataFrame:
    """Return an adjusted copy of ``frame`` (columns unmodified)."""
    if frame is None:
        return pd.DataFrame()
    adjusted = frame.copy()
    if adjusted.empty or actions is None or actions.empty:
        return adjusted

    adjusted = adjusted.sort_values("ts").reset_index(drop=True)
    adjusted["ts"] = pd.to_datetime(adjusted["ts"], utc=True)

    ordered = actions.copy()
    ordered["ts"] = pd.to_datetime(ordered["ts"], utc=True)
    ordered = ordered.sort_values("ts")

    for action in ordered.itertuples():
        ex_ts = action.ts
        mask = adjusted["ts"] < ex_ts
        if not mask.any():
            continue

        action_type = getattr(action, "action_type", None)
        if action_type == "split":
            ratio = _as_float(getattr(action, "ratio", None))
            if ratio is None or ratio <= 0 or ratio == 1:
                continue
            for column in PRICE_COLUMNS:
                adjusted.loc[mask, column] = adjusted.loc[mask, column] / ratio
            adjusted.loc[mask, "volume"] = adjusted.loc[mask, "volume"] * ratio
        elif action_type == "dividend":
            amount = _as_float(getattr(action, "cash_amount", None))
            if amount is None or amount <= 0:
                continue
            prev_close = _as_float(adjusted.loc[mask, "close"].iloc[-1])
            if prev_close is None or prev_close <= 0:
                continue
            factor = (prev_close - amount) / prev_close
            if factor <= 0:
                log.debug("skipping dividend %s on %s: factor collapsed", amount, action.ts)
                continue
            for column in PRICE_COLUMNS:
                adjusted.loc[mask, column] = adjusted.loc[mask, column] * factor
            adjusted.loc[mask, "volume"] = adjusted.loc[mask, "volume"] / factor

    return adjusted


def _as_float(value: object) -> float | None:
    try:
        if value is None or pd.isna(value):
            return None
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
