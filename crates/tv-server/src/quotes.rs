use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use chrono::{DateTime, Utc};
use futures::stream::{self, StreamExt};
use tv_core::{Quote, Symbol};

use crate::store::CandleStore;
use crate::yahoo::YahooClient;

struct CachedQuote {
    at: Instant,
    quote: Quote,
}

pub struct BatchQuotes {
    pub quotes: BTreeMap<String, Quote>,
    pub errors: HashMap<String, String>,
    pub as_of: DateTime<Utc>,
}

/// TTL quote cache with stale-serve and last-candle fallback, the same product
/// semantics as the Python service. Upstream fan-out is capped so a 100-symbol
/// watchlist cannot fire 100 concurrent requests.
pub struct QuoteService {
    yahoo: Arc<YahooClient>,
    store: Arc<CandleStore>,
    cache: Mutex<HashMap<String, CachedQuote>>,
    ttl: Duration,
    stale: Duration,
    concurrency: usize,
}

impl QuoteService {
    pub fn new(
        yahoo: Arc<YahooClient>,
        store: Arc<CandleStore>,
        ttl: Duration,
        stale: Duration,
        concurrency: usize,
    ) -> Self {
        Self {
            yahoo,
            store,
            cache: Mutex::new(HashMap::new()),
            ttl,
            stale: stale.max(ttl),
            concurrency: concurrency.max(1),
        }
    }

    pub async fn get_quotes(&self, symbols: &[Symbol]) -> BatchQuotes {
        let mut seen = HashSet::new();
        let ordered: Vec<Symbol> = symbols
            .iter()
            .filter(|symbol| seen.insert(symbol.as_str().to_string()))
            .cloned()
            .collect();

        let now = Instant::now();
        let mut result: BTreeMap<String, Quote> = BTreeMap::new();
        let mut missing: Vec<Symbol> = Vec::new();

        {
            let cache = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            for symbol in &ordered {
                match cache.get(symbol.as_str()) {
                    Some(hit) if now.duration_since(hit.at) <= self.ttl => {
                        result.insert(symbol.to_string(), hit.quote.clone());
                    }
                    _ => missing.push(symbol.clone()),
                }
            }
        }

        let mut errors: HashMap<String, String> = HashMap::new();
        if !missing.is_empty() {
            let fetched: Vec<(String, Result<Quote, String>)> =
                stream::iter(missing.iter().cloned())
                    .map(|symbol| {
                        let yahoo = self.yahoo.clone();
                        async move {
                            let key = symbol.to_string();
                            match yahoo.quote(&symbol).await {
                                Ok(quote) => (key, Ok(quote)),
                                Err(error) => (key, Err(error.to_string())),
                            }
                        }
                    })
                    .buffer_unordered(self.concurrency)
                    .collect()
                    .await;

            let stamp = Instant::now();
            let mut cache = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            for (symbol, outcome) in fetched {
                match outcome {
                    Ok(quote) => {
                        cache.insert(
                            symbol.clone(),
                            CachedQuote {
                                at: stamp,
                                quote: quote.clone(),
                            },
                        );
                        result.insert(symbol, quote);
                    }
                    Err(error) => {
                        errors.insert(symbol, error);
                    }
                }
            }
        }

        // Stale cache, then the newest cached candle: never fail a batch that has
        // any usable local answer.
        let stamp = Instant::now();
        {
            let cache = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            for symbol in &ordered {
                if result.contains_key(symbol.as_str()) {
                    continue;
                }
                if let Some(hit) = cache.get(symbol.as_str()) {
                    if stamp.duration_since(hit.at) <= self.stale {
                        let mut quote = hit.quote.clone();
                        quote.stale = true;
                        result.insert(symbol.to_string(), quote);
                        continue;
                    }
                }
                if let Some(candle) = self.store.last_candle(symbol) {
                    let quote = Quote::build(
                        symbol.to_string(),
                        candle.close,
                        candle.ts,
                        candle.provider,
                        candle.fetched_at,
                        candle.adjustment_basis,
                        true,
                        Some(candle.open),
                        Some(candle.high),
                        Some(candle.low),
                        None,
                        Some(candle.volume),
                    );
                    result.insert(symbol.to_string(), quote);
                    errors
                        .entry(symbol.to_string())
                        .or_insert_with(|| "served from candle cache".to_string());
                } else {
                    errors
                        .entry(symbol.to_string())
                        .or_insert_with(|| "no quote available".to_string());
                }
            }
        }

        BatchQuotes {
            quotes: result,
            errors,
            as_of: Utc::now(),
        }
    }

    pub async fn get_quote(&self, symbol: Symbol) -> Option<Quote> {
        self.get_quotes(&[symbol]).await.quotes.into_values().next()
    }
}

