use std::collections::{BTreeMap, HashMap};
use std::fs::{self, File};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::SystemTime;

use anyhow::{bail, Context, Result};
use arrow::array::{
    Array, ArrayRef, Float64Array, LargeStringArray, StringArray, TimestampMicrosecondArray,
    TimestampMillisecondArray, TimestampNanosecondArray,
};
use arrow::datatypes::{DataType, Field, Schema, TimeUnit};
use arrow::record_batch::RecordBatch;
use chrono::{DateTime, Utc};
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
use parquet::arrow::ArrowWriter;
use parquet::file::properties::WriterProperties;
use tv_core::{AdjustmentBasis, Candle, CorporateAction, Symbol, Timeframe};

const SCHEMA_VERSION: &str = "2";

type Stamp = (Option<SystemTime>, u64);

#[derive(Clone)]
struct CachedSeries {
    stamp: Stamp,
    candles: Arc<Vec<Candle>>,
}

/// Parquet-backed candle store with an mtime-keyed process cache.
///
/// The cache is what turns a 200 ms pandas read into a ~10 µs lookup. Writes are
/// serialized and atomic (temp file + rename) and preserve the logical v2 schema
/// so the Python app can still read files produced here.
pub struct CandleStore {
    root: PathBuf,
    cache: RwLock<HashMap<PathBuf, CachedSeries>>,
    actions_cache: RwLock<Option<(Stamp, Arc<Vec<CorporateAction>>)>>,
    write_lock: Mutex<()>,
    tmp_counter: AtomicU64,
}

impl CandleStore {
    pub fn new(data_dir: impl AsRef<Path>) -> Result<Self> {
        let root = data_dir.as_ref().join("candles");
        fs::create_dir_all(&root).context("create candles directory")?;
        Ok(Self {
            root,
            cache: RwLock::new(HashMap::new()),
            actions_cache: RwLock::new(None),
            write_lock: Mutex::new(()),
            tmp_counter: AtomicU64::new(0),
        })
    }

    pub fn path_for(&self, symbol: &Symbol, timeframe: Timeframe) -> PathBuf {
        self.root
            .join(symbol.as_str())
            .join(format!("{}.parquet", timeframe.as_str()))
    }

    pub fn read(&self, symbol: &Symbol, timeframe: Timeframe) -> Result<Arc<Vec<Candle>>> {
        let path = self.path_for(symbol, timeframe);
        if !path.exists() {
            return Ok(Arc::new(Vec::new()));
        }
        let stamp = file_stamp(&path)?;
        if let Some(hit) = self.cache_hit(&path, &stamp) {
            return Ok(hit);
        }
        let mut candles = read_candles(&path)?;
        for candle in &mut candles {
            candle.symbol = symbol.to_string();
        }
        let candles = Arc::new(candles);
        self.cache_write(&path, stamp, candles.clone());
        Ok(candles)
    }

    fn cache_hit(&self, path: &Path, stamp: &Stamp) -> Option<Arc<Vec<Candle>>> {
        let cache = self.cache.read().ok()?;
        let hit = cache.get(path)?;
        (hit.stamp == *stamp).then(|| hit.candles.clone())
    }

    fn cache_write(&self, path: &Path, stamp: Stamp, candles: Arc<Vec<Candle>>) {
        if let Ok(mut cache) = self.cache.write() {
            cache.insert(path.to_path_buf(), CachedSeries { stamp, candles });
        }
    }

    /// Merge incoming bars into the parquet file. Newest row wins on `ts`.
    pub fn upsert(
        &self,
        symbol: &Symbol,
        timeframe: Timeframe,
        incoming: &[Candle],
    ) -> Result<usize> {
        if incoming.is_empty() {
            return Ok(self.read(symbol, timeframe)?.len());
        }
        let _guard = self.write_lock.lock().unwrap_or_else(|e| e.into_inner());
        let path = self.path_for(symbol, timeframe);
        let existing = if path.exists() {
            read_candles(&path)?
        } else {
            Vec::new()
        };

        // Daily bars are keyed by the venue day, so a legacy session-open stamp
        // and a local-midnight stamp for the same session collapse instead of
        // both surviving.
        let market = symbol.market();
        let mut merged: BTreeMap<i64, Candle> = BTreeMap::new();
        for mut candle in existing.into_iter().chain(incoming.iter().cloned()) {
            if timeframe == Timeframe::D1 {
                candle.ts = crate::market::local_midnight(market, candle.ts);
            }
            let key = candle.ts.timestamp_nanos_opt().unwrap_or_default();
            merged.insert(key, candle);
        }
        let candles: Vec<Candle> = merged.into_values().collect();
        let mut candles = candles;
        for candle in &mut candles {
            candle.symbol = symbol.to_string();
        }
        write_candles(&path, &candles, &self.tmp_counter)?;

        if let Ok(stamp) = file_stamp(&path) {
            self.cache_write(&path, stamp, Arc::new(candles.clone()));
        }
        Ok(candles.len())
    }

    pub fn read_actions(&self) -> Result<Arc<Vec<CorporateAction>>> {
        let path = self.actions_path();
        if !path.exists() {
            return Ok(Arc::new(Vec::new()));
        }
        let stamp = file_stamp(&path)?;
        if let Ok(cache) = self.actions_cache.read() {
            if let Some((cached_stamp, actions)) = cache.as_ref() {
                if *cached_stamp == stamp {
                    return Ok(actions.clone());
                }
            }
        }
        let actions = Arc::new(read_actions(&path)?);
        if let Ok(mut cache) = self.actions_cache.write() {
            *cache = Some((stamp, actions.clone()));
        }
        Ok(actions)
    }

    pub fn actions_for(&self, symbol: &Symbol) -> Result<Arc<Vec<CorporateAction>>> {
        let all = self.read_actions()?;
        let filtered: Vec<CorporateAction> = all
            .iter()
            .filter(|action| action.symbol == symbol.as_str())
            .cloned()
            .collect();
        Ok(Arc::new(filtered))
    }

    /// Best cached bar, used as the last-resort quote when upstream is down.
    pub fn last_candle(&self, symbol: &Symbol) -> Option<Candle> {
        for timeframe in [
            Timeframe::M1,
            Timeframe::M5,
            Timeframe::M15,
            Timeframe::M30,
            Timeframe::H1,
            Timeframe::D1,
        ] {
            if let Ok(candles) = self.read(symbol, timeframe) {
                if let Some(last) = candles.last() {
                    return Some(last.clone());
                }
            }
        }
        None
    }

    fn actions_path(&self) -> PathBuf {
        self.root
            .parent()
            .map(|parent| parent.join("corporate_actions.parquet"))
            .unwrap_or_else(|| self.root.join("corporate_actions.parquet"))
    }
}

fn file_stamp(path: &Path) -> Result<Stamp> {
    let meta = fs::metadata(path)?;
    Ok((meta.modified().ok(), meta.len()))
}

fn read_candles(path: &Path) -> Result<Vec<Candle>> {
    let file = File::open(path).with_context(|| format!("open {}", path.display()))?;
    let builder = ParquetRecordBatchReaderBuilder::try_new(file)?;
    let schema = builder.schema().clone();
    let version = schema.metadata().get("terminal.schema_version");
    let names: Vec<&str> = schema.fields().iter().map(|f| f.name().as_str()).collect();
    let needed = [
        "ts",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "provider",
        "fetched_at",
        "adjustment_basis",
    ];
    let missing: Vec<&str> = needed
        .iter()
        .copied()
        .filter(|name| !names.contains(name))
        .collect();
    if !missing.is_empty() || version.map(String::as_str) != Some(SCHEMA_VERSION) {
        bail!(
            "{} uses an obsolete candle schema (version={:?}, missing={:?}); expected v{}",
            path.display(),
            version,
            missing,
            SCHEMA_VERSION
        );
    }

    let reader = builder.with_batch_size(8192).build()?;
    let mut out = Vec::new();
    for batch in reader {
        let batch = batch?;
        append_candles(&batch, &mut out);
    }
    out.sort_by_key(|candle| candle.ts);
    Ok(out)
}

fn append_candles(batch: &RecordBatch, out: &mut Vec<Candle>) {
    let Some(ts_col) = batch.column_by_name("ts") else {
        return;
    };
    let Some(open_col) = batch.column_by_name("open") else {
        return;
    };
    let (Some(high_col), Some(low_col), Some(close_col)) = (
        batch.column_by_name("high"),
        batch.column_by_name("low"),
        batch.column_by_name("close"),
    ) else {
        return;
    };
    let Some(volume_col) = batch.column_by_name("volume") else {
        return;
    };
    let Some(provider_col) = batch.column_by_name("provider") else {
        return;
    };
    let Some(fetched_col) = batch.column_by_name("fetched_at") else {
        return;
    };
    let Some(basis_col) = batch.column_by_name("adjustment_basis") else {
        return;
    };

    for row in 0..batch.num_rows() {
        let Some(ts) = timestamp_at(ts_col, row) else {
            continue;
        };
        let fetched_at = timestamp_at(fetched_col, row).unwrap_or(ts);
        let basis = string_at(basis_col, row)
            .and_then(|value| value.parse().ok())
            .unwrap_or(AdjustmentBasis::Raw);
        out.push(Candle {
            provider: string_at(provider_col, row).unwrap_or_else(|| "unknown".to_string()),
            fetched_at,
            is_delayed: true,
            adjustment_basis: basis,
            symbol: String::new(),
            ts,
            open: float_at(open_col, row).unwrap_or(0.0),
            high: float_at(high_col, row).unwrap_or(0.0),
            low: float_at(low_col, row).unwrap_or(0.0),
            close: float_at(close_col, row).unwrap_or(0.0),
            volume: float_at(volume_col, row).unwrap_or(0.0),
        });
    }
}

fn read_actions(path: &Path) -> Result<Vec<CorporateAction>> {
    let file = File::open(path).with_context(|| format!("open {}", path.display()))?;
    let builder = ParquetRecordBatchReaderBuilder::try_new(file)?;
    let reader = builder.with_batch_size(4096).build()?;
    let mut out = Vec::new();
    for batch in reader {
        let batch = batch?;
        let Some(symbol_col) = batch.column_by_name("symbol") else {
            continue;
        };
        let Some(ts_col) = batch.column_by_name("ts") else {
            continue;
        };
        let Some(kind_col) = batch.column_by_name("action_type") else {
            continue;
        };
        let Some(ratio_col) = batch.column_by_name("ratio") else {
            continue;
        };
        let Some(cash_col) = batch.column_by_name("cash_amount") else {
            continue;
        };
        let Some(provider_col) = batch.column_by_name("provider") else {
            continue;
        };
        let basis_col = batch.column_by_name("adjustment_basis");
        for row in 0..batch.num_rows() {
            let Some(symbol) = string_at(symbol_col, row) else {
                continue;
            };
            let Some(ts) = timestamp_at(ts_col, row) else {
                continue;
            };
            let Some(action_type) = string_at(kind_col, row) else {
                continue;
            };
            let adjustment_basis = basis_col
                .and_then(|col| string_at(col, row))
                .and_then(|value| value.parse().ok())
                // Pre-v2 actions came from yfinance, which reports split-adjusted amounts.
                .unwrap_or(AdjustmentBasis::SplitAdjusted);
            out.push(CorporateAction {
                symbol,
                ts,
                action_type,
                ratio: float_at(ratio_col, row),
                cash_amount: float_at(cash_col, row),
                provider: string_at(provider_col, row).unwrap_or_else(|| "yfinance".to_string()),
                adjustment_basis,
            });
        }
    }
    out.sort_by(|a, b| (a.symbol.as_str(), a.ts).cmp(&(b.symbol.as_str(), b.ts)));
    Ok(out)
}

fn write_candles(path: &Path, candles: &[Candle], counter: &AtomicU64) -> Result<()> {
    let parent = path.parent().context("parquet path has no parent")?;
    fs::create_dir_all(parent)?;

    let fields = vec![
        Field::new(
            "ts",
            DataType::Timestamp(TimeUnit::Nanosecond, Some("UTC".into())),
            false,
        ),
        Field::new("open", DataType::Float64, false),
        Field::new("high", DataType::Float64, false),
        Field::new("low", DataType::Float64, false),
        Field::new("close", DataType::Float64, false),
        Field::new("volume", DataType::Float64, false),
        Field::new("provider", DataType::LargeUtf8, false),
        Field::new(
            "fetched_at",
            DataType::Timestamp(TimeUnit::Nanosecond, Some("UTC".into())),
            false,
        ),
        Field::new("adjustment_basis", DataType::LargeUtf8, false),
    ];
    let mut metadata = HashMap::new();
    metadata.insert(
        "terminal.schema_version".to_string(),
        SCHEMA_VERSION.to_string(),
    );
    let schema = Arc::new(Schema::new_with_metadata(fields, metadata));

    let ts: TimestampNanosecondArray =
        TimestampNanosecondArray::from_iter_values(candles.iter().map(|candle| nanos(&candle.ts)))
            .with_timezone("UTC");
    let fetched: TimestampNanosecondArray = TimestampNanosecondArray::from_iter_values(
        candles.iter().map(|candle| nanos(&candle.fetched_at)),
    )
    .with_timezone("UTC");
    let providers: LargeStringArray = candles
        .iter()
        .map(|candle| Some(candle.provider.as_str()))
        .collect();
    let bases: LargeStringArray = candles
        .iter()
        .map(|candle| Some(candle.adjustment_basis.as_str()))
        .collect();

    let batch = RecordBatch::try_new(
        schema.clone(),
        vec![
            Arc::new(ts) as ArrayRef,
            Arc::new(Float64Array::from_iter_values(
                candles.iter().map(|c| c.open),
            )) as ArrayRef,
            Arc::new(Float64Array::from_iter_values(
                candles.iter().map(|c| c.high),
            )) as ArrayRef,
            Arc::new(Float64Array::from_iter_values(
                candles.iter().map(|c| c.low),
            )) as ArrayRef,
            Arc::new(Float64Array::from_iter_values(
                candles.iter().map(|c| c.close),
            )) as ArrayRef,
            Arc::new(Float64Array::from_iter_values(
                candles.iter().map(|c| c.volume),
            )) as ArrayRef,
            Arc::new(providers) as ArrayRef,
            Arc::new(fetched) as ArrayRef,
            Arc::new(bases) as ArrayRef,
        ],
    )?;

    let suffix = counter.fetch_add(1, Ordering::Relaxed);
    let tmp = parent.join(format!(
        ".{}.{}.{}.tmp",
        path.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("candles.parquet"),
        std::process::id(),
        suffix
    ));
    let result = (|| -> Result<()> {
        let file = File::create(&tmp)?;
        let props = WriterProperties::builder().build();
        let mut writer = ArrowWriter::try_new(file, schema, Some(props))?;
        writer.write(&batch)?;
        writer.close()?;
        Ok(())
    })();
    if let Err(error) = result {
        let _ = fs::remove_file(&tmp);
        return Err(error);
    }
    fs::rename(&tmp, path).with_context(|| format!("replace {}", path.display()))?;
    Ok(())
}

fn nanos(value: &DateTime<Utc>) -> i64 {
    value.timestamp_nanos_opt().unwrap_or_default()
}

fn timestamp_at(column: &ArrayRef, row: usize) -> Option<DateTime<Utc>> {
    match column.data_type() {
        DataType::Timestamp(TimeUnit::Nanosecond, _) => {
            let array = column.as_any().downcast_ref::<TimestampNanosecondArray>()?;
            from_nanos(array.value(row))
        }
        DataType::Timestamp(TimeUnit::Microsecond, _) => {
            let array = column
                .as_any()
                .downcast_ref::<TimestampMicrosecondArray>()?;
            from_nanos(array.value(row).saturating_mul(1_000))
        }
        DataType::Timestamp(TimeUnit::Millisecond, _) => {
            let array = column
                .as_any()
                .downcast_ref::<TimestampMillisecondArray>()?;
            from_nanos(array.value(row).saturating_mul(1_000_000))
        }
        _ => None,
    }
}

fn from_nanos(value: i64) -> Option<DateTime<Utc>> {
    DateTime::from_timestamp(
        value.div_euclid(1_000_000_000),
        value.rem_euclid(1_000_000_000) as u32,
    )
}

fn string_at(column: &ArrayRef, row: usize) -> Option<String> {
    if let Some(array) = column.as_any().downcast_ref::<LargeStringArray>() {
        return Some(array.value(row).to_string());
    }
    if let Some(array) = column.as_any().downcast_ref::<StringArray>() {
        return Some(array.value(row).to_string());
    }
    None
}

fn float_at(column: &ArrayRef, row: usize) -> Option<f64> {
    let array = column.as_any().downcast_ref::<Float64Array>()?;
    (!array.is_null(row)).then(|| array.value(row))
}
