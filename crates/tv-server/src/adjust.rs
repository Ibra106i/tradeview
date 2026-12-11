use chrono::DateTime;
use serde_json::{json, Value};
use tv_core::{AdjustmentBasis, Candle, CorporateAction};

use crate::timefmt::iso;

/// Read-time split/dividend adjustment, ported from the Python implementation.
///
/// The important rule: a `SPLIT_ADJUSTED` row that was fetched after a split's
/// ex-date must not be divided again. Dividends are the usual back-adjustment
/// approximation applied to bars strictly before the ex-date.
pub fn apply_corporate_actions(
    candles: &mut [Candle],
    actions: &[CorporateAction],
) -> (Vec<Value>, &'static str) {
    let mut applied = Vec::new();
    if candles.is_empty() || actions.is_empty() {
        return (applied, "ok");
    }
    candles.sort_by_key(|candle| candle.ts);

    let mut ordered: Vec<&CorporateAction> = actions.iter().collect();
    ordered.sort_by_key(|action| action.ts);

    let split_ratios: Vec<(DateTime<chrono::Utc>, f64)> = ordered
        .iter()
        .filter(|action| action.action_type == "split")
        .filter_map(|action| {
            action
                .ratio
                .filter(|ratio| *ratio > 0.0 && *ratio != 1.0)
                .map(|ratio| (action.ts, ratio))
        })
        .collect();

    for action in ordered {
        let before_end = candles.partition_point(|candle| candle.ts < action.ts);
        if before_end == 0 {
            continue;
        }
        match action.action_type.as_str() {
            "split" => {
                let Some(ratio) = action.ratio.filter(|ratio| *ratio > 0.0 && *ratio != 1.0) else {
                    continue;
                };
                let ex_date = action.ts.date_naive();
                let mut rows = 0usize;
                for candle in candles[..before_end].iter_mut() {
                    let applies = candle.adjustment_basis == AdjustmentBasis::Raw
                        || candle.fetched_at.date_naive() < ex_date;
                    if !applies {
                        continue;
                    }
                    candle.open /= ratio;
                    candle.high /= ratio;
                    candle.low /= ratio;
                    candle.close /= ratio;
                    candle.volume *= ratio;
                    rows += 1;
                }
                if rows > 0 {
                    applied.push(json!({
                        "action_type": "split",
                        "ex_date": iso(action.ts.fixed_offset()),
                        "ratio": ratio,
                        "rows": rows,
                    }));
                }
            }
            "dividend" => {
                let Some(mut amount) = action.cash_amount.filter(|amount| *amount > 0.0) else {
                    continue;
                };
                if action.adjustment_basis != AdjustmentBasis::SplitAdjusted {
                    let mut later = 1.0;
                    for (split_ts, split_ratio) in &split_ratios {
                        if *split_ts > action.ts {
                            later *= split_ratio;
                        }
                    }
                    if later != 0.0 {
                        amount /= later;
                    }
                }
                let prev_close = candles[before_end - 1].close;
                if prev_close <= 0.0 {
                    continue;
                }
                let factor = (prev_close - amount) / prev_close;
                if factor <= 0.0 {
                    continue;
                }
                for candle in candles[..before_end].iter_mut() {
                    candle.open *= factor;
                    candle.high *= factor;
                    candle.low *= factor;
                    candle.close *= factor;
                    candle.volume /= factor;
                }
                applied.push(json!({
                    "action_type": "dividend",
                    "ex_date": iso(action.ts.fixed_offset()),
                    "cash_amount": amount,
                    "rows": before_end,
                }));
            }
            _ => {}
        }
    }

    (applied, "ok")
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{TimeZone, Utc};

    fn candle(day: u32, close: f64) -> Candle {
        Candle {
            provider: "yfinance".into(),
            fetched_at: Utc.with_ymd_and_hms(2026, 1, 1, 0, 0, 0).unwrap(),
            is_delayed: true,
            adjustment_basis: AdjustmentBasis::SplitAdjusted,
            symbol: "TEST".into(),
            ts: Utc.with_ymd_and_hms(2026, 1, day, 5, 0, 0).unwrap(),
            open: close,
            high: close,
            low: close,
            close,
            volume: 100.0,
        }
    }

    #[test]
    fn split_is_skipped_when_rows_are_already_split_adjusted() {
        let mut candles = vec![candle(2, 200.0), candle(4, 100.0)];
        // Fetched after the ex-date, so the provider's history is already split-adjusted.
        candles[0].fetched_at = Utc.with_ymd_and_hms(2026, 1, 4, 0, 0, 0).unwrap();
        candles[1].fetched_at = Utc.with_ymd_and_hms(2026, 1, 4, 0, 0, 0).unwrap();
        let actions = vec![CorporateAction {
            symbol: "TEST".into(),
            ts: Utc.with_ymd_and_hms(2026, 1, 3, 5, 0, 0).unwrap(),
            action_type: "split".into(),
            ratio: Some(2.0),
            cash_amount: None,
            provider: "yfinance".into(),
            adjustment_basis: AdjustmentBasis::SplitAdjusted,
        }];
        apply_corporate_actions(&mut candles, &actions);
        assert_eq!(candles[0].close, 200.0);
    }

    #[test]
    fn raw_split_divides_prices_and_multiplies_volume() {
        let mut candles = vec![candle(2, 200.0), candle(4, 100.0)];
        let actions = vec![CorporateAction {
            symbol: "TEST".into(),
            ts: Utc.with_ymd_and_hms(2026, 1, 3, 5, 0, 0).unwrap(),
            action_type: "split".into(),
            ratio: Some(2.0),
            cash_amount: None,
            provider: "alpaca".into(),
            adjustment_basis: AdjustmentBasis::Raw,
        }];
        candles[0].adjustment_basis = AdjustmentBasis::Raw;
        apply_corporate_actions(&mut candles, &actions);
        assert!((candles[0].close - 100.0).abs() < 1e-9);
        assert!((candles[0].volume - 200.0).abs() < 1e-9);
    }
}
