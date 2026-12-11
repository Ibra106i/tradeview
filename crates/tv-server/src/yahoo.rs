use std::sync::Mutex;
use std::time::{Duration, Instant};

use std::collections::BTreeMap;

use chrono::{DateTime, NaiveDate, TimeZone, Utc};
use serde_json::{json, Value};
use tv_core::{AdjustmentBasis, Candle, Market, Quote, Symbol, Timeframe};

const USER_AGENT: &str =
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Tradeview/0.3";

const NEWS_GRAPHQL_URL: &str = "https://nexus-finance-prod.media.yahoo.com/";

const NEWS_QUERY: &str = r#"
query FinanceTickerListNews($listInput: LightyearListInput!, $clientContext: ClientContext!, $mlRecsInput: MLRecsInput!, $gqlContext: [GqlContext] = [], $imageResize: [ImageResizeInput!]! = [], $mlRecsFirst: Int, $after: String) {
  lightyearList: financeTickerList(list_input: $listInput, cc: $clientContext) {
    main: mlRecsStream(mlRecsInput: $mlRecsInput, first: $mlRecsFirst, after: $after) {
      edges { node { asset(gqlContext: $gqlContext) {
        __typename
        ... on Story { id: uuid title previewUrl(cc: $clientContext) isPremiumNews contentAttributes { ...Attrs } finance { ...Tickers } }
        ... on Video { id: uuid title previewUrl(cc: $clientContext) contentAttributes { ...Attrs } finance { ...Tickers } }
        ... on Outlink { id: uuid title: headline description displayTime url provider { displayName url } contentAttributes { thumbnail { ...Image } } }
      } } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
fragment Image on Image { url height width resized(resizeInput: $imageResize) { url height width transformLabel } }
fragment Attrs on ContentAttributes {
  description summary publishTime displayTime isHosted canonicalUrl clickthroughUrl(cc: $clientContext)
  provider { displayName url } thumbnail { ...Image }
}
fragment Tickers on Finance { stockTickers { symbol } }
"#;

#[derive(Debug, thiserror::Error)]
pub enum YahooError {
    #[error("provider circuit is open for {0}s")]
    CircuitOpen(u64),
    #[error("transport: {0}")]
    Transport(#[from] reqwest::Error),
    #[error("Yahoo API error: {0}")]
    Api(String),
    #[error("unexpected Yahoo payload: {0}")]
    Payload(String),
}

#[derive(Debug, Clone)]
pub struct BreakerSnapshot {
    pub state: &'static str,
    pub consecutive_failures: u32,
    pub last_error: Option<String>,
    pub opened_at: Option<DateTime<Utc>>,
}

struct BreakerState {
    failures: u32,
    open_until: Option<Instant>,
    opened_at: Option<DateTime<Utc>>,
    last_error: Option<String>,
}

pub struct Breaker {
    threshold: u32,
    cooldown: Duration,
    state: Mutex<BreakerState>,
}

impl Breaker {
    pub fn new(threshold: u32, cooldown: Duration) -> Self {
        Self {
            threshold: threshold.max(1),
            cooldown,
            state: Mutex::new(BreakerState {
                failures: 0,
                open_until: None,
                opened_at: None,
                last_error: None,
            }),
        }
    }

    fn allow(&self) -> Result<(), YahooError> {
        let state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(until) = state.open_until {
            let now = Instant::now();
            if now < until {
                return Err(YahooError::CircuitOpen((until - now).as_secs().max(1)));
            }
        }
        Ok(())
    }

    fn success(&self) {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        state.failures = 0;
        state.open_until = None;
        state.opened_at = None;
        state.last_error = None;
    }

    fn failure(&self, error: &str) {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        state.failures += 1;
        state.last_error = Some(error.to_string());
        if state.failures >= self.threshold {
            state.open_until = Some(Instant::now() + self.cooldown);
            state.opened_at = Some(Utc::now());
        }
    }

    pub fn snapshot(&self) -> BreakerSnapshot {
        let state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let now = Instant::now();
        let current = match state.open_until {
            None => "closed",
            Some(until) if now < until => "open",
            Some(_) => "half_open",
        };
        BreakerSnapshot {
            state: current,
            consecutive_failures: state.failures,
            last_error: state.last_error.clone(),
            opened_at: state.opened_at,
        }
    }
}

pub struct YahooClient {
    client: reqwest::Client,
    breaker: Breaker,
    crumb: tokio::sync::Mutex<Option<String>>,
}

impl YahooClient {
    pub fn new(timeout: Duration) -> anyhow::Result<Self> {
        let client = reqwest::Client::builder()
            .user_agent(USER_AGENT)
            .timeout(timeout)
            .gzip(true)
            .cookie_store(true)
            .build()?;
        Ok(Self {
            client,
            breaker: Breaker::new(3, Duration::from_secs(60)),
            crumb: tokio::sync::Mutex::new(None),
        })
    }

    pub fn breaker(&self) -> BreakerSnapshot {
        self.breaker.snapshot()
    }

    pub async fn candles(
        &self,
        symbol: &Symbol,
        timeframe: Timeframe,
        start: DateTime<Utc>,
        end: DateTime<Utc>,
    ) -> Result<Vec<Candle>, YahooError> {
        self.breaker.allow()?;
        let url = format!(
            "https://query1.finance.yahoo.com/v8/finance/chart/{}?interval={}&period1={}&period2={}&includePrePost=false&events=div%2Csplit",
            urlencoding::encode(&symbol.yahoo()),
            timeframe.yahoo_interval(),
            start.timestamp(),
            end.timestamp()
        );
        let result = self.get_chart(&url).await;
        match result {
            Ok(value) => {
                // Yahoo silently substitutes `1d` bars when a venue has no
                // intraday series (every `.KA` ticker). Storing those as 1m/1h
                // would put daily prices in an intraday file, so refuse them.
                if let Err(error) = check_granularity(&value, timeframe) {
                    self.breaker.failure(&error.to_string());
                    return Err(error);
                }
                self.breaker.success();
                parse_candles(&value, symbol, timeframe, start, end)
            }
            Err(error) => {
                self.breaker.failure(&error.to_string());
                Err(error)
            }
        }
    }

    pub async fn quote(&self, symbol: &Symbol) -> Result<Quote, YahooError> {
        self.breaker.allow()?;
        let yahoo = symbol.yahoo();
        let ticker = urlencoding::encode(&yahoo);
        // The daily bar is the snapshot yfinance's `fast_info` reports, and it
        // is the one the chart shows. Intraday (1m) bars are back-adjusted
        // around ex-dates, so their open/volume disagree with the daily bar.
        let url = format!(
            "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=5d&includePrePost=false&events=div%2Csplit"
        );
        // `chartPreviousClose` is dividend-adjusted too, so `change` came out
        // wrong around ex-dates. A cheap 5-day hourly request with pre/post
        // bars reproduces the previous session's last print. Both run
        // concurrently so latency is unchanged.
        let prior_url = format!(
            "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1h&range=5d&includePrePost=true"
        );
        let (chart, prior) = tokio::join!(self.get_chart(&url), self.get_chart(&prior_url));
        match chart {
            Ok(value) => {
                self.breaker.success();
                parse_quote(&value, prior.ok().as_ref(), symbol)
            }
            Err(error) => {
                self.breaker.failure(&error.to_string());
                Err(error)
            }
        }
    }

    /// Live symbol search. Returns Yahoo's raw payload; the market-meta layer
    /// normalizes and merges it with the static universe.
    ///
    /// The extra params mirror yfinance's `Search` defaults. `quotesQueryId` in
    /// particular switches Yahoo to phrase matching, which drops the loose
    /// single-stock futures and leveraged look-alikes the UI never showed.
    pub async fn search(&self, query: &str, limit: usize) -> Result<Value, YahooError> {
        let url = format!(
            "https://query1.finance.yahoo.com/v1/finance/search?q={}&quotesCount={}\
             &enableFuzzyQuery=false&newsCount=0&quotesQueryId=tss_match_phrase_query\
             &listsCount=8&enableCb=true&enableNavLinks=false&enableResearchReports=false\
             &enableCulturalAssets=false&recommendedCount=8",
            urlencoding::encode(query),
            (limit * 2).max(8)
        );
        self.get_json(&url).await
    }

    /// Headlines for a symbol, or market news when no symbol is given.
    ///
    /// Uses the same GraphQL list the Yahoo Finance news page consumes (via
    /// yfinance). The older `/v1/finance/search` feed lacks `summary` and
    /// `pubDate`, which the UI renders.
    pub async fn news(&self, ticker: &str, count: usize) -> Result<Value, YahooError> {
        let slug = "list=finance-US-en-US-ticker-news";
        let body = json!({
            "operationName": "FinanceTickerListNews",
            "query": NEWS_QUERY,
            "variables": {
                "clientContext": {"device": "desktop", "lang": "en-US", "region": "US", "site": "finance"},
                "gqlContext": [{"listAlias": slug}],
                "imageResize": [{"operations": ["resizefill_w170_h128"], "transformLabel": "170x128"}],
                "listInput": {
                    "disableDedupe": false,
                    "enableBlockedContent": false,
                    "enableQueryTimeLicenseCheck": true,
                    "filterClientContext": false,
                    "getFullList": true,
                    "queryVariables": {"tickerSymbol": [ticker]},
                    "slug": slug
                },
                "mlRecsInput": {
                    "count": 200,
                    "instance": "FINANCE",
                    "rankInput": {"financeQuoteNewsV2": {
                        "aboutnessWeight": 0,
                        "boostDurationHours": 16,
                        "halfLifeHours": 24,
                        "recencyWeight": 1,
                        "tickerSymbol": [ticker]
                    }}
                },
                "mlRecsFirst": count.clamp(1, 20),
                "after": null
            }
        });
        self.post_json(NEWS_GRAPHQL_URL, &body).await
    }

    /// Yahoo predefined screener, e.g. `day_gainers`, `day_losers`, `most_actives`.
    pub async fn screen(&self, screener: &str, count: usize) -> Result<Value, YahooError> {
        let url = format!(
            "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds={}&count={}",
            urlencoding::encode(screener),
            count.clamp(1, 50)
        );
        self.get_json(&url).await
    }

    /// Company profile via quoteSummary. Needs a cookie + crumb, fetched lazily
    /// and cached for the process lifetime.
    pub async fn profile(&self, symbol: &Symbol) -> Result<Value, YahooError> {
        let mut attempt = 0;
        loop {
            let crumb = self.crumb().await?;
            let url = format!(
                "https://query2.finance.yahoo.com/v10/finance/quoteSummary/{}?modules=assetProfile%2CsummaryDetail%2CdefaultKeyStatistics%2CfinancialData%2Cprice&crumb={}",
                urlencoding::encode(&symbol.yahoo()),
                urlencoding::encode(&crumb)
            );
            let response = self.client.get(&url).send().await?;
            if response.status() == reqwest::StatusCode::UNAUTHORIZED && attempt == 0 {
                *self.crumb.lock().await = None;
                attempt += 1;
                continue;
            }
            let status = response.status();
            if !status.is_success() {
                return Err(YahooError::Api(format!("HTTP {status}")));
            }
            let body: Value = response.json().await?;
            if let Some(error) = body.pointer("/quoteSummary/error") {
                if !error.is_null() {
                    let message = error
                        .get("description")
                        .and_then(Value::as_str)
                        .unwrap_or("unknown quoteSummary error");
                    return Err(YahooError::Api(message.to_string()));
                }
            }
            return Ok(body);
        }
    }

    async fn crumb(&self) -> Result<String, YahooError> {
        let mut guard = self.crumb.lock().await;
        if let Some(crumb) = guard.as_ref() {
            return Ok(crumb.clone());
        }
        // fc.yahoo.com hands out the consent/cookie pair; its 404 is expected.
        let _ = self.client.get("https://fc.yahoo.com").send().await;
        let response = self
            .client
            .get("https://query1.finance.yahoo.com/v1/test/getcrumb")
            .send()
            .await?;
        let crumb = response.text().await?.trim().to_string();
        if crumb.is_empty() || crumb.contains('<') {
            return Err(YahooError::Api("could not obtain a Yahoo crumb".into()));
        }
        *guard = Some(crumb.clone());
        Ok(crumb)
    }

    async fn get_json(&self, url: &str) -> Result<Value, YahooError> {
        let response = self.client.get(url).send().await?;
        let status = response.status();
        if status == reqwest::StatusCode::TOO_MANY_REQUESTS {
            return Err(YahooError::Api("rate limited by Yahoo (HTTP 429)".into()));
        }
        if !status.is_success() {
            return Err(YahooError::Api(format!("HTTP {status}")));
        }
        let body: Value = response.json().await?;
        if let Some(error) = body.pointer("/finance/error") {
            if !error.is_null() {
                let message = error
                    .get("description")
                    .and_then(Value::as_str)
                    .unwrap_or("unknown Yahoo error");
                return Err(YahooError::Api(message.to_string()));
            }
        }
        Ok(body)
    }

    async fn post_json(&self, url: &str, body: &Value) -> Result<Value, YahooError> {
        let response = self
            .client
            .post(url)
            .header("x-yahoo-cg-client-name", "finance")
            .json(body)
            .send()
            .await?;
        let status = response.status();
        if status == reqwest::StatusCode::TOO_MANY_REQUESTS {
            return Err(YahooError::Api("rate limited by Yahoo (HTTP 429)".into()));
        }
        if !status.is_success() {
            return Err(YahooError::Api(format!("HTTP {status}")));
        }
        let body: Value = response.json().await?;
        if let Some(errors) = body.get("errors").and_then(Value::as_array) {
            if let Some(first) = errors.first() {
                let message = first
                    .get("message")
                    .and_then(Value::as_str)
                    .unwrap_or("unknown Yahoo GraphQL error");
                return Err(YahooError::Api(message.to_string()));
            }
        }
        Ok(body)
    }

    async fn get_chart(&self, url: &str) -> Result<Value, YahooError> {
        let response = self.client.get(url).send().await?;
        let status = response.status();
        if status == reqwest::StatusCode::TOO_MANY_REQUESTS {
            return Err(YahooError::Api("rate limited by Yahoo (HTTP 429)".into()));
        }
        if !status.is_success() {
            return Err(YahooError::Api(format!("HTTP {status}")));
        }
        let body: Value = response.json().await?;
        if let Some(error) = body.pointer("/chart/error") {
            if !error.is_null() {
                let message = error
                    .get("description")
                    .and_then(Value::as_str)
                    .unwrap_or("unknown chart error");
                return Err(YahooError::Api(message.to_string()));
            }
        }
        if body.pointer("/chart/result/0").is_none() {
            return Err(YahooError::Payload("chart.result is missing".into()));
        }
        Ok(body)
    }
}

/// Reject a chart whose bar size is not the one that was requested.
fn check_granularity(body: &Value, timeframe: Timeframe) -> Result<(), YahooError> {
    let Some(granularity) = body
        .pointer("/chart/result/0/meta/dataGranularity")
        .and_then(Value::as_str)
    else {
        return Ok(());
    };
    if granularity == timeframe.yahoo_interval() {
        return Ok(());
    }
    Err(YahooError::Payload(format!(
        "Yahoo returned {granularity} bars for a {} request",
        timeframe.yahoo_interval()
    )))
}

fn parse_candles(
    body: &Value,
    symbol: &Symbol,
    timeframe: Timeframe,
    start: DateTime<Utc>,
    end: DateTime<Utc>,
) -> Result<Vec<Candle>, YahooError> {
    let result = body
        .pointer("/chart/result/0")
        .ok_or_else(|| YahooError::Payload("chart.result is missing".into()))?;
    let timestamps = result
        .get("timestamp")
        .and_then(Value::as_array)
        .ok_or_else(|| YahooError::Payload("timestamp array is missing".into()))?;
    let quote = result
        .pointer("/indicators/quote/0")
        .ok_or_else(|| YahooError::Payload("indicators.quote[0] is missing".into()))?;
    let opens = quote.get("open").and_then(Value::as_array);
    let highs = quote.get("high").and_then(Value::as_array);
    let lows = quote.get("low").and_then(Value::as_array);
    let closes = quote.get("close").and_then(Value::as_array);
    let volumes = quote.get("volume").and_then(Value::as_array);
    let Some(closes) = closes else {
        return Err(YahooError::Payload("close array is missing".into()));
    };

    let fetched_at = Utc::now();
    let mut out = Vec::with_capacity(timestamps.len());
    for (index, stamp) in timestamps.iter().enumerate() {
        let Some(seconds) = stamp.as_i64() else {
            continue;
        };
        let Some(ts) = Utc.timestamp_opt(seconds, 0).single() else {
            continue;
        };
        // Range-check against the upstream stamp: Yahoo prints a daily bar at
        // the opening bell, which can sit before `start` even though the
        // session belongs to the window.
        if !crate::market::bar_in_window(symbol.market(), timeframe, ts, start, end) {
            continue;
        }
        // Yahoo stamps a daily bar at the opening bell. Store it at local
        // midnight instead so the timestamp names the trading day and matches
        // what yfinance writes in the Python app.
        let ts = if timeframe == Timeframe::D1 {
            crate::market::local_midnight(symbol.market(), ts)
        } else {
            ts
        };
        let close = closes.get(index).and_then(Value::as_f64);
        let Some(close) = close else {
            continue;
        };
        let open = opens
            .and_then(|values| values.get(index))
            .and_then(Value::as_f64)
            .unwrap_or(close);
        let high = highs
            .and_then(|values| values.get(index))
            .and_then(Value::as_f64)
            .unwrap_or(close);
        let low = lows
            .and_then(|values| values.get(index))
            .and_then(Value::as_f64)
            .unwrap_or(close);
        let volume = volumes
            .and_then(|values| values.get(index))
            .and_then(Value::as_f64)
            .unwrap_or(0.0);
        out.push(Candle {
            provider: "yfinance".to_string(),
            fetched_at,
            is_delayed: true,
            adjustment_basis: AdjustmentBasis::SplitAdjusted,
            symbol: symbol.to_string(),
            ts,
            open,
            high,
            low,
            close,
            volume,
        });
    }
    out.sort_by_key(|candle| candle.ts);
    Ok(out)
}

/// The previous session's last print, in the same raw units as the 1m bars.
///
/// Yahoo's `chartPreviousClose` is dividend-adjusted, which makes `change`
/// disagree with the chart around ex-dates. yfinance's `fast_info` instead
/// groups pre/post bars by New York date and takes the second-to-last group,
/// so this reconstructs exactly that: anchor on the newest of (today, last bar)
/// and take the last close strictly before it.
/// Last print of the previous session, grouped by the *venue's* local day.
///
/// Grouping by New York would be wrong for Asia: a Hong Kong 09:30-16:00 session
/// runs 20:30-03:00 the previous day in New York, so its bars collapse onto the
/// wrong date and the "previous close" becomes that session's own last price.
fn previous_session_close(
    body: &Value,
    quote_ts: DateTime<Utc>,
    market: Market,
) -> Option<f64> {
    let result = body.pointer("/chart/result/0")?;
    let stamps = result.get("timestamp")?.as_array()?;
    let closes = result.pointer("/indicators/quote/0/close")?.as_array()?;
    let tz: chrono_tz::Tz = market.timezone().parse().ok()?;

    let mut by_day: BTreeMap<NaiveDate, f64> = BTreeMap::new();
    for (stamp, close) in stamps.iter().zip(closes) {
        let (Some(seconds), Some(close)) = (stamp.as_i64(), close.as_f64()) else {
            continue;
        };
        let Some(at) = Utc.timestamp_opt(seconds, 0).single() else {
            continue;
        };
        by_day.insert(at.with_timezone(&tz).date_naive(), close);
    }
    let quote_day = quote_ts.with_timezone(&tz).date_naive();
    let anchor = by_day
        .keys()
        .next_back()
        .copied()
        .unwrap_or(quote_day)
        .max(quote_day);
    by_day
        .range(..anchor)
        .next_back()
        .map(|(_, close)| *close)
}

fn parse_quote(body: &Value, prior: Option<&Value>, symbol: &Symbol) -> Result<Quote, YahooError> {
    let result = body
        .pointer("/chart/result/0")
        .ok_or_else(|| YahooError::Payload("chart.result is missing".into()))?;
    let meta = result
        .get("meta")
        .ok_or_else(|| YahooError::Payload("meta is missing".into()))?;
    let bar = last_bar(result);

    let price = bar
        .as_ref()
        .and_then(|bar| bar.close)
        .or_else(|| meta.get("regularMarketPrice").and_then(Value::as_f64))
        .ok_or_else(|| YahooError::Payload("regularMarketPrice is missing".into()))?;

    let ts = bar
        .as_ref()
        .map(|bar| bar.ts)
        .or_else(|| {
            meta.get("regularMarketTime")
                .and_then(Value::as_i64)
                .and_then(|seconds| Utc.timestamp_opt(seconds, 0).single())
        })
        .unwrap_or_else(Utc::now);

    let previous_close = prior
        .and_then(|value| previous_session_close(value, ts, symbol.market()))
        .or_else(|| {
            meta.get("chartPreviousClose")
                .and_then(Value::as_f64)
                .or_else(|| meta.get("previousClose").and_then(Value::as_f64))
        });

    let open = bar
        .as_ref()
        .and_then(|bar| bar.open)
        .or_else(|| meta.get("regularMarketOpen").and_then(Value::as_f64));
    let high = bar
        .as_ref()
        .and_then(|bar| bar.high)
        .or_else(|| meta.get("regularMarketDayHigh").and_then(Value::as_f64));
    let low = bar
        .as_ref()
        .and_then(|bar| bar.low)
        .or_else(|| meta.get("regularMarketDayLow").and_then(Value::as_f64));
    let volume = bar
        .as_ref()
        .and_then(|bar| bar.volume)
        .or_else(|| meta.get("regularMarketVolume").and_then(Value::as_f64));
    // Yahoo reports the venue's quote currency, which is `GBp` on the LSE and
    // `EUR` on Xetra. Prefer it over the suffix guess.
    let currency = meta.get("currency").and_then(Value::as_str);

    Ok(Quote::build(
        symbol.to_string(),
        price,
        ts,
        "yfinance".to_string(),
        Utc::now(),
        AdjustmentBasis::Raw,
        false,
        open,
        high,
        low,
        previous_close,
        volume,
    )
    .with_currency(currency))
}

struct DailyBar {
    open: Option<f64>,
    high: Option<f64>,
    low: Option<f64>,
    close: Option<f64>,
    volume: Option<f64>,
    ts: DateTime<Utc>,
}

/// The newest bar in a chart response that carries any data.
///
/// The current session's daily bar can have OHLCV but no close for a while
/// after the bell (Yahoo finalizes it later), and picking the newest *filled*
/// close instead shows the previous session's price for the rest of the day.
/// Keep the newest row and let `parse_quote` fall back to
/// `regularMarketPrice` for the missing close.
fn last_bar(result: &Value) -> Option<DailyBar> {
    let quote = result.pointer("/indicators/quote/0")?;
    let stamps = result.get("timestamp")?.as_array()?;
    let field_at = |name: &str, index: usize| {
        quote
            .get(name)
            .and_then(Value::as_array)
            .and_then(|values| values.get(index))
            .and_then(Value::as_f64)
    };
    let newest = stamps
        .iter()
        .enumerate()
        .rev()
        .find(|(index, _)| {
            ["open", "high", "low", "close", "volume"]
                .iter()
                .any(|name| field_at(name, *index).is_some())
        })
        .map(|(index, _)| index)?;
    let seconds = stamps.get(newest)?.as_i64()?;
    let ts = Utc.timestamp_opt(seconds, 0).single()?;
    Some(DailyBar {
        open: field_at("open", newest),
        high: field_at("high", newest),
        low: field_at("low", newest),
        close: field_at("close", newest),
        volume: field_at("volume", newest),
        ts,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn chart(stamps: &[i64], rows: &[(f64, f64, f64, f64, f64)]) -> Value {
        let mut open = Vec::new();
        let mut high = Vec::new();
        let mut low = Vec::new();
        let mut close = Vec::new();
        let mut volume = Vec::new();
        for (o, h, l, c, v) in rows {
            open.push(json!(o));
            high.push(json!(h));
            low.push(json!(l));
            close.push(json!(c));
            volume.push(json!(v));
        }
        json!({
            "chart": { "result": [ {
                "meta": { "regularMarketPrice": 703.5 },
                "timestamp": stamps,
                "indicators": { "quote": [ {
                    "open": open, "high": high, "low": low, "close": close, "volume": volume
                } ] }
            } ] }
        })
    }

    #[test]
    fn daily_fallback_for_an_intraday_request_is_rejected() {
        // `.KA` venues have no intraday series; Yahoo answers `interval=1h`
        // with daily bars instead of an error.
        let mut body = chart(
            &[1_796_913_000],
            &[(717.96, 725.58, 702.75, 703.5, 69_569_000.0)],
        );
        body.pointer_mut("/chart/result/0/meta")
            .unwrap()["dataGranularity"] = json!("1d");
        assert!(check_granularity(&body, Timeframe::H1).is_err());
        assert!(check_granularity(&body, Timeframe::D1).is_ok());
    }

    #[test]
    fn unfinished_daily_bar_uses_its_own_ohlc_and_the_meta_price() {
        // A closed Asian session whose daily bar still has no close: Yahoo has
        // finalized neither the close nor the intraday series, but the bar and
        // `regularMarketPrice` are the latest session. Picking the newest
        // *filled* close instead would report yesterday's bar all day.
        let mut body = chart(
            &[1_796_913_000, 1_796_999_999],
            &[(730.0, 735.0, 726.0, 732.0, 40_000_000.0),
              (717.96, 725.58, 702.75, 703.5, 69_569_000.0)],
        );
        body.pointer_mut("/chart/result/0/indicators/quote/0/close")
            .and_then(Value::as_array_mut)
            .unwrap()[1] = Value::Null;
        let quote = parse_quote(&body, None, &Symbol::parse("SPY").unwrap()).unwrap();
        assert_eq!(quote.price, 703.5);
        assert_eq!(quote.open, Some(717.96));
        assert_eq!(quote.high, Some(725.58));
        assert_eq!(quote.volume, Some(69_569_000.0));
        assert_eq!(quote.ts.timestamp(), 1_796_999_999);
    }

    #[test]
    fn quote_uses_the_newest_daily_bar_not_the_meta_snapshot() {
        let body = chart(
            &[1_796_913_000, 1_796_999_999],
            &[(730.0, 735.0, 726.0, 732.0, 40_000_000.0),
              (717.96, 725.58, 702.75, 703.5, 69_569_000.0)],
        );
        let quote = parse_quote(&body, None, &Symbol::parse("SPY").unwrap()).unwrap();
        assert_eq!(quote.price, 703.5);
        assert_eq!(quote.open, Some(717.96));
        assert_eq!(quote.high, Some(725.58));
        assert_eq!(quote.low, Some(702.75));
        assert_eq!(quote.volume, Some(69_569_000.0));
        assert_eq!(quote.ts.timestamp(), 1_796_999_999);
        // No prior body: falls back to the meta fields, which are absent here.
        assert_eq!(quote.previous_close, None);
    }

    #[test]
    fn previous_close_is_the_last_print_of_the_prior_new_york_day() {
        // Two sessions of hourly pre/post bars: the anchor day is the newer one,
        // so the previous close is the last close of the older group.
        let body = chart(
            &[1_796_913_000],
            &[(717.96, 725.58, 702.75, 703.5, 69_569_000.0)],
        );
        let prior = chart(
            &[1_796_811_600, 1_796_869_200, 1_796_905_800],
            &[(724.4, 725.0, 724.0, 724.4, 1.0),
              (724.4, 726.0, 724.0, 724.75, 1.0),
              (725.5, 726.0, 724.5, 725.5, 1.0)],
        );
        let quote = parse_quote(&body, Some(&prior), &Symbol::parse("SPY").unwrap()).unwrap();
        assert_eq!(quote.previous_close, Some(724.75));
    }

    #[test]
    fn previous_close_for_asia_groups_by_the_venue_day() {
        // Real 3774.HK hourly bars. A Hong Kong session runs 20:30-03:00 the
        // previous day in New York, so ET grouping would fold 2026-12-11 HKT
        // into 2026-12-10 ET and report 51.40 (that session's own print).
        // Grouped by HKT the previous close is the 2026-12-10 close, 49.96.
        let body = chart(
            &[1_796_974_200],
            &[(49.88, 50.2, 49.8, 50.0, 1_000_000.0)],
        );
        let prior = chart(
            &[
                1_796_887_800, // 2026-12-10 15:30 HKT = 2026-12-10 02:30 ET
                1_796_963_400, // 2026-12-11 12:30 HKT = 2026-12-10 23:30 ET
                1_796_974_200, // 2026-12-11 15:30 HKT = 2026-12-11 02:30 ET
            ],
            &[(49.7, 50.1, 49.5, 49.96, 1.0),
              (51.0, 51.5, 50.9, 51.4, 1.0),
              (49.9, 50.1, 49.8, 50.0, 1.0)],
        );
        let quote =
            parse_quote(&body, Some(&prior), &Symbol::parse("3774.HK").unwrap()).unwrap();
        assert_eq!(quote.previous_close, Some(49.96));
        assert_eq!(quote.currency.as_deref(), Some("HKD"));
        assert_eq!(quote.market.as_deref(), Some("HK"));
    }
}
