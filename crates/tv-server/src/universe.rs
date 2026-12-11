use std::sync::Arc;

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SymbolInfo {
    pub symbol: String,
    pub name: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub exchange: String,
    pub sector: Option<String>,
    pub industry: Option<String>,
    pub category: Option<String>,
    pub market_cap: Option<i64>,
    pub currency: String,
    /// Filled from the ticker suffix when the file predates the field.
    #[serde(default)]
    pub market: String,
}

#[derive(Debug, Deserialize)]
struct UniverseFile {
    #[serde(default)]
    symbols: Vec<SymbolInfo>,
}

#[derive(Debug, Clone)]
pub struct Universe {
    rows: Arc<Vec<SymbolInfo>>,
}

impl Universe {
    pub fn load(path: impl AsRef<std::path::Path>) -> anyhow::Result<Self> {
        let raw = std::fs::read_to_string(path.as_ref())?;
        let mut file: UniverseFile = serde_json::from_str(&raw)?;
        for row in &mut file.symbols {
            if row.market.is_empty() {
                row.market = tv_core::market_of(&row.symbol).code().to_string();
            }
        }
        Ok(Self {
            rows: Arc::new(file.symbols),
        })
    }

    pub fn empty() -> Self {
        Self {
            rows: Arc::new(Vec::new()),
        }
    }

    pub fn len(&self) -> usize {
        self.rows.len()
    }

    pub fn get(&self, symbol: &str) -> Option<&SymbolInfo> {
        self.rows.iter().find(|row| row.symbol == symbol)
    }

    pub fn all(&self) -> Vec<&SymbolInfo> {
        self.rows.iter().collect()
    }

    pub fn by_kind(&self, kind: Option<&str>) -> Vec<&SymbolInfo> {        match kind {
            Some(kind) => self
                .rows
                .iter()
                .filter(|row| row.kind.eq_ignore_ascii_case(kind))
                .collect(),
            None => self.rows.iter().collect(),
        }
    }

    pub fn search(&self, needle: &str, limit: usize) -> Vec<&SymbolInfo> {
        let needle = needle.trim().to_uppercase();
        if needle.is_empty() {
            return Vec::new();
        }
        // Stable sort on the Python scorer: lower score is better, ties keep the
        // universe file order (exactly what `Universe._ordered` produced).
        let mut matches: Vec<(&SymbolInfo, i64)> = self
            .rows
            .iter()
            .filter_map(|row| score(row, &needle).map(|score| (row, score)))
            .collect();
        matches.sort_by_key(|(_, score)| *score);
        let mut pool: Vec<&SymbolInfo> = matches.into_iter().map(|(row, _)| row).collect();

        // Exact symbol first, even when the caller did not type it in full.
        if let Some(exact) = self.rows.iter().find(|row| row.symbol == needle) {
            if let Some(index) = pool.iter().position(|row| row.symbol == exact.symbol) {
                if index >= limit {
                    pool.remove(index);
                    pool.insert(0, exact);
                }
            }
        }
        pool.truncate(limit.max(1));
        pool
    }
}

/// Lower is better; `None` means no match. Mirrors `app/services/universe.py`.
pub(crate) fn score(info: &SymbolInfo, needle: &str) -> Option<i64> {
    let symbol = info.symbol.to_uppercase();
    let name = info.name.to_uppercase();
    let symbol_gap = symbol.chars().count() as i64 - needle.chars().count() as i64;
    if symbol == needle {
        return Some(0);
    }
    if symbol.starts_with(needle) {
        return Some(10 + symbol_gap);
    }
    if symbol.contains(needle) {
        return Some(30);
    }
    let normalised = name.replace(['.', ','], " ");
    let words: Vec<&str> = normalised.split_whitespace().collect();
    if name.starts_with(needle) {
        return Some(40);
    }
    if words.iter().any(|word| word.starts_with(needle)) {
        return Some(50);
    }
    if name.contains(needle) {
        return Some(70);
    }
    None
}

pub fn placeholder(symbol: &str) -> SymbolInfo {
    SymbolInfo {
        symbol: symbol.to_string(),
        name: symbol.to_string(),
        kind: "stock".to_string(),
        exchange: "US".to_string(),
        sector: None,
        industry: None,
        category: None,
        market_cap: None,
        currency: "USD".to_string(),
        market: tv_core::market_of(symbol).code().to_string(),
    }
}
