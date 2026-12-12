use std::collections::HashMap;
use std::sync::Arc;

use axum::extract::rejection::JsonRejection;
use axum::extract::{Path, Query, State};
use axum::http::{header, HeaderValue, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, patch, post};
use axum::{Json, Router};
use chrono::{DateTime, NaiveDate, NaiveDateTime, TimeZone, Utc};
use serde_json::{json, Value};
use tower_http::compression::CompressionLayer;
use tower_http::services::ServeDir;
use tower_http::trace::TraceLayer;
use tv_core::{Market, Quote, Symbol, Timeframe};

use crate::config::Config;
use crate::db::{DbError, StateDb, Watchlist};
use crate::directory::Directory;
use crate::error::{ApiError, Envelope};
use crate::history::HistoryService;
use crate::market;
use crate::market_meta::MarketMeta;
use crate::quotes::QuoteService;
use crate::timefmt::iso;
use crate::universe::{placeholder, SymbolInfo, Universe};
use crate::yahoo::YahooClient;

#[derive(Clone)]
pub struct AppState {
    pub config: Arc<Config>,
    pub db: Arc<StateDb>,
    pub universe: Arc<Universe>,
    pub directory: Arc<Directory>,
    pub yahoo: Arc<YahooClient>,
    pub history: Arc<HistoryService>,
    pub quotes: Arc<QuoteService>,
    pub meta: Arc<MarketMeta>,
}

pub fn router(state: AppState) -> Router {
    let web_dir = state.config.web_dir.clone();
    Router::new()
        .route("/health", get(health))
        .route("/health/providers", get(providers_health))
        .route("/history", get(history))
        .route("/quote", get(quote))
        .route("/quotes", get(quotes))
        .route("/market/status", get(status))
        .route("/market/sectors", get(sectors))
        .route("/market/movers", get(movers))
        .route("/news", get(news))
        .route("/symbols", get(list_symbols))
        .route("/symbols/markets", get(list_markets))
        .route("/symbols/search", get(search_symbols))
        .route("/symbols/{symbol}", get(symbol_info))
        .route("/profile/{symbol}", get(profile))
        .route("/watchlists", get(list_watchlists).post(create_watchlist))
        .route(
            "/watchlists/{id}",
            patch(rename_watchlist).delete(delete_watchlist),
        )
        .route("/watchlists/{id}/items", post(add_item))
        .route("/watchlists/{id}/items/{symbol}", delete(remove_item))
        .route("/paper/account", get(paper_not_ported))
        .route("/paper/account/reset", post(paper_not_ported))
        .route("/paper/orders", get(paper_not_ported).post(paper_not_ported))
        .route(
            "/paper/orders/{id}",
            get(paper_not_ported).delete(paper_not_ported),
        )
        .route("/paper/positions", get(paper_not_ported))
        .route("/paper/fills", get(paper_not_ported))
        .route("/paper/performance", get(paper_not_ported))
        .route("/paper/mark", post(paper_not_ported))
        .route(
            "/alerts",
            get(alerts_not_ported)
                .post(alerts_not_ported)
                .delete(alerts_not_ported),
        )
        .route("/alerts/{id}", patch(alerts_not_ported))
        .route("/alerts/stop", post(alerts_not_ported))
        .route("/alerts/restart", post(alerts_not_ported))
        .route("/alerts/log", get(alerts_not_ported))
        .route("/", get(index))
        .route("/favicon.svg", get(favicon))
        .nest_service("/static", ServeDir::new(web_dir))
        .fallback(not_found)
        .with_state(state)
        .layer(middleware::from_fn(cache_headers))
        .layer(TraceLayer::new_for_http())
        .layer(CompressionLayer::new())
}

async fn cache_headers(request: axum::extract::Request, next: Next) -> Response {
    let path = request.uri().path().to_string();
    let mut response = next.run(request).await;
    if path == "/" || path == "/favicon.svg" || path.starts_with("/static/") {
        response
            .headers_mut()
            .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    }
    response
}

async fn health() -> Json<Value> {
    Json(json!({ "status": "ok" }))
}

async fn providers_health(State(state): State<AppState>) -> Json<Value> {
    let breaker = state.yahoo.breaker();
    let supported: Vec<&str> = Timeframe::ALL.iter().map(|tf| tf.as_str()).collect();
    Json(json!({ "providers": [
        {
            "provider": "yfinance",
            "state": breaker.state,
            "consecutive_failures": breaker.consecutive_failures,
            "last_error": breaker.last_error,
            "opened_at": breaker.opened_at.map(|at| iso(at.fixed_offset())),
            "enabled": true,
            "is_delayed": true,
            "adjustment_basis": "SPLIT_ADJUSTED",
            "supported_timeframes": supported,
            "capabilities": {
                "name": "yfinance",
                "supported_timeframes": supported,
                "max_lookback_days": {
                    "1m": 7, "5m": 60, "15m": 60, "1h": 60, "1d": 7300
                },
                "history_start": null,
                "adjustment_basis": "SPLIT_ADJUSTED",
                "is_delayed": true,
                "supports_quotes": true,
                "supports_corporate_actions": true,
                "notes": "Unofficial Yahoo Finance wrapper; no SLA and it breaks. Prices and dividend amounts are SPLIT_ADJUSTED (never apply splits twice). Intraday history is shallow (~7 days for 1m, ~60 days for 5m/15m/1h), so intraday data must accumulate locally over time. Quotes are delayed/indicative and may be missing outside market hours."
            }
        },
        {
            "provider": "alpaca",
            "state": "closed",
            "consecutive_failures": 0,
            "last_error": null,
            "opened_at": null,
            "enabled": false,
            "is_delayed": true,
            "adjustment_basis": "RAW",
            "supported_timeframes": supported,
            "capabilities": {
                "name": "alpaca",
                "supported_timeframes": supported,
                "max_lookback_days": {},
                "history_start": "2016-01-01T00:00:00Z",
                "adjustment_basis": "RAW",
                "is_delayed": true,
                "supports_quotes": true,
                "supports_corporate_actions": true,
                "notes": "Free Basic plan: IEX feed only (a single venue, not consolidated), history from 2016-01-01, most recent 15 minutes unavailable, 200 REST calls/minute with a small burst window."
            }
        }
    ] }))
}

async fn history(
    State(state): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Result<Json<crate::history::HistoryResponse>, ApiError> {
    let symbol = parse_symbol(&params)?;
    let timeframe = parse_timeframe(&params)?;
    let end = match params.get("end") {
        Some(raw) if !raw.is_empty() => {
            parse_datetime(raw).ok_or_else(|| ApiError::validation("end: invalid datetime"))?
        }
        _ => Utc::now(),
    };
    let start = match params.get("start") {
        Some(raw) if !raw.is_empty() => {
            parse_datetime(raw).ok_or_else(|| ApiError::validation("start: invalid datetime"))?
        }
        _ => end - chrono::Duration::days(timeframe.default_span_days()),
    };
    let adjusted = parse_bool(params.get("adjusted"), true)?;

    let result = state
        .history
        .get_history(symbol, timeframe, start, end, adjusted)
        .await?;
    Ok(Json(result))
}

async fn quote(
    State(state): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Result<Json<Quote>, ApiError> {
    let symbol = parse_symbol(&params)?;
    match state.quotes.get_quote(symbol.clone()).await {
        Some(quote) => Ok(Json(quote)),
        None => Err(ApiError::new(
            StatusCode::SERVICE_UNAVAILABLE,
            Envelope::Detail,
            "quote_unavailable",
            format!("no provider or cache could serve a quote for {symbol}"),
        )),
    }
}

async fn quotes(
    State(state): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Result<Json<Value>, ApiError> {
    let raw = params
        .get("symbols")
        .map(String::as_str)
        .unwrap_or_default();
    let parts: Vec<&str> = raw
        .split(',')
        .map(str::trim)
        .filter(|part| !part.is_empty())
        .collect();
    if parts.is_empty() {
        return Err(ApiError::bad_request("no_symbols", "symbols is empty"));
    }
    if parts.len() > 100 {
        return Err(ApiError::bad_request(
            "too_many_symbols",
            "at most 100 symbols",
        ));
    }
    let mut symbols = Vec::with_capacity(parts.len());
    for part in parts {
        symbols.push(
            Symbol::parse(part)
                .map_err(|error| ApiError::bad_request("invalid_symbol", error.to_string()))?,
        );
    }
    let batch = state.quotes.get_quotes(&symbols).await;
    Ok(Json(json!({
        "as_of": iso(batch.as_of.fixed_offset()),
        "quotes": batch.quotes,
        "errors": batch.errors,
    })))
}

async fn status(Query(params): Query<HashMap<String, String>>) -> Result<Json<Value>, ApiError> {
    let market = match params.get("market") {
        Some(code) => Market::from_code(code).ok_or_else(|| {
            ApiError::bad_request("unknown_market", format!("unknown market '{code}'"))
        })?,
        None => Market::Us,
    };
    Ok(Json(market::market_status_for(market, Utc::now())))
}

const SECTOR_PROXIES: &[(&str, &str)] = &[
    ("XLK", "Technology"),
    ("XLF", "Financials"),
    ("XLE", "Energy"),
    ("XLV", "Health Care"),
    ("XLI", "Industrials"),
    ("XLY", "Consumer Disc."),
    ("XLP", "Consumer Staples"),
    ("XLU", "Utilities"),
    ("XLB", "Materials"),
    ("XLRE", "Real Estate"),
    ("XLC", "Communication"),
    ("SMH", "Semiconductors"),
];

const INDEX_PROXIES: &[(&str, &str)] = &[
    ("SPY", "S&P 500"),
    ("QQQ", "Nasdaq 100"),
    ("DIA", "Dow 30"),
    ("IWM", "Russell 2000"),
    ("GLD", "Gold"),
    ("TLT", "20Y Treasury"),
];

async fn sectors(State(state): State<AppState>) -> Result<Json<Value>, ApiError> {
    let symbols: Vec<Symbol> = SECTOR_PROXIES
        .iter()
        .chain(INDEX_PROXIES.iter())
        .filter_map(|(symbol, _)| Symbol::parse(symbol).ok())
        .collect();
    let batch = state.quotes.get_quotes(&symbols).await;
    let rows: Vec<Value> = SECTOR_PROXIES
        .iter()
        .map(|(symbol, name)| {
            let quote = batch.quotes.get(*symbol);
            json!({
                "symbol": symbol,
                "name": name,
                "price": quote.map(|q| q.price),
                "change_percent": quote.and_then(|q| q.change_percent),
                "stale": quote.map(|q| q.stale).unwrap_or(true),
            })
        })
        .collect();
    let indexes: Vec<Value> = INDEX_PROXIES
        .iter()
        .map(|(symbol, name)| {
            let quote = batch.quotes.get(*symbol);
            json!({
                "symbol": symbol,
                "name": name,
                "price": quote.map(|q| q.price),
                "change_percent": quote.and_then(|q| q.change_percent),
                "stale": quote.map(|q| q.stale).unwrap_or(true),
            })
        })
        .collect();
    Ok(Json(json!({
        "as_of": iso(batch.as_of.fixed_offset()),
        "sectors": rows,
        "indexes": indexes,
    })))
}

async fn movers(State(state): State<AppState>) -> Json<Value> {
    Json(state.meta.movers().await)
}

async fn news(
    State(state): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Result<Json<Value>, ApiError> {
    let symbol = match params.get("symbol") {
        Some(raw) if !raw.trim().is_empty() => Some(parse_symbol(&params)?),
        _ => None,
    };
    let label = symbol
        .as_ref()
        .map(|s| s.to_string())
        .unwrap_or_else(|| "MARKET".to_string());
    let items = state.meta.news(symbol.as_ref()).await;
    Ok(Json(json!({ "symbol": label, "items": items })))
}

async fn list_symbols(
    State(state): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Result<Json<Value>, ApiError> {
    let kind = params.get("type").map(|value| value.trim().to_lowercase());
    let kind = kind.as_deref().filter(|value| !value.is_empty());
    let limit = params
        .get("limit")
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(1000)
        .clamp(1, 10000);

    if let Some(market) = params
        .get("market")
        .map(|value| value.trim())
        .filter(|value| !value.is_empty())
    {
        let query = params.get("q").cloned().unwrap_or_default();
        let offset = params
            .get("offset")
            .and_then(|value| value.parse::<usize>().ok())
            .unwrap_or(0);
        let (total, rows) = state
            .directory
            .list(market, kind, &query, limit, offset)
            .ok_or_else(|| {
                ApiError::not_found(
                    "unknown_market",
                    format!("no directory for market {market:?}"),
                )
            })?;
        let code = market.to_uppercase();
        let label = state
            .directory
            .market(&code)
            .map(|info| info.label.clone())
            .unwrap_or_default();
        return Ok(Json(json!({
            "market": code,
            "label": label,
            "count": total,
            "symbols": rows,
        })));
    }

    let rows = state.universe.by_kind(kind);
    let selected: Vec<&SymbolInfo> = rows.iter().copied().take(limit).collect();
    Ok(Json(json!({ "count": rows.len(), "symbols": selected })))
}

async fn list_markets(State(state): State<AppState>) -> Json<Value> {
    Json(json!({ "markets": state.directory.markets() }))
}

async fn search_symbols(
    State(state): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Json<Value> {
    let query = params.get("q").cloned().unwrap_or_default();
    let limit = params
        .get("limit")
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(12)
        .clamp(1, 30);
    let results = state.meta.search(&query, limit).await;
    Json(json!({ "query": query, "results": results }))
}

async fn symbol_info(
    State(state): State<AppState>,
    Path(symbol): Path<String>,
) -> Result<Json<Value>, ApiError> {
    let symbol = Symbol::parse(&symbol)
        .map_err(|error| ApiError::bad_request("invalid_symbol", error.to_string()))?;
    let info = state
        .directory
        .get(symbol.as_str())
        .or_else(|| state.universe.get(symbol.as_str()))
        .cloned()
        .unwrap_or_else(|| placeholder(symbol.as_str()));
    Ok(Json(
        serde_json::to_value(info).unwrap_or_else(|_| json!({})),
    ))
}

async fn profile(
    State(state): State<AppState>,
    Path(symbol): Path<String>,
) -> Result<Json<Value>, ApiError> {
    let symbol = Symbol::parse(&symbol)
        .map_err(|error| ApiError::bad_request("invalid_symbol", error.to_string()))?;
    Ok(Json(state.meta.profile(&symbol).await))
}

async fn list_watchlists(State(state): State<AppState>) -> Result<Json<Value>, ApiError> {
    let lists = state.db.list().map_err(db_error)?;
    Ok(Json(json!({ "watchlists": lists })))
}

async fn create_watchlist(
    State(state): State<AppState>,
    payload: Result<Json<Value>, JsonRejection>,
) -> Result<(StatusCode, Json<Watchlist>), ApiError> {
    let name = payload_name(payload)?;
    let watchlist = state.db.create(&name).map_err(db_error)?;
    Ok((StatusCode::CREATED, Json(watchlist)))
}

async fn rename_watchlist(
    State(state): State<AppState>,
    Path(id): Path<String>,
    payload: Result<Json<Value>, JsonRejection>,
) -> Result<Json<Watchlist>, ApiError> {
    let id = parse_id(&id)?;
    let name = payload_name(payload)?;
    let watchlist = state.db.rename(id, &name).map_err(db_error)?;
    Ok(Json(watchlist))
}

async fn delete_watchlist(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<StatusCode, ApiError> {
    let id = parse_id(&id)?;
    state.db.delete(id).map_err(db_error)?;
    Ok(StatusCode::NO_CONTENT)
}

async fn add_item(
    State(state): State<AppState>,
    Path(id): Path<String>,
    payload: Result<Json<Value>, JsonRejection>,
) -> Result<Json<Watchlist>, ApiError> {
    let id = parse_id(&id)?;
    let symbol = payload_symbol(payload)?;
    let watchlist = state.db.add_item(id, &symbol).map_err(db_error)?;
    Ok(Json(watchlist))
}

async fn remove_item(
    State(state): State<AppState>,
    Path((id, symbol)): Path<(String, String)>,
) -> Result<Json<Watchlist>, ApiError> {
    let id = parse_id(&id)?;
    let symbol = Symbol::parse(&symbol)
        .map_err(|error| ApiError::bad_request("invalid_symbol", error.to_string()))?;
    let watchlist = state
        .db
        .remove_item(id, symbol.as_str())
        .map_err(db_error)?;
    Ok(Json(watchlist))
}

async fn index(State(state): State<AppState>) -> Response {
    match tokio::fs::read(state.config.web_dir.join("index.html")).await {
        Ok(bytes) => ([(header::CONTENT_TYPE, "text/html; charset=utf-8")], bytes).into_response(),
        Err(error) => {
            tracing::error!(%error, "index.html missing");
            (StatusCode::NOT_FOUND, "index.html not found").into_response()
        }
    }
}

async fn favicon(State(state): State<AppState>) -> Response {
    match tokio::fs::read(state.config.web_dir.join("favicon.svg")).await {
        Ok(bytes) => ([(header::CONTENT_TYPE, "image/svg+xml")], bytes).into_response(),
        Err(_) => StatusCode::NO_CONTENT.into_response(),
    }
}

async fn not_found() -> ApiError {
    ApiError::not_found("not_found", "Not Found")
}

/// Paper trading exists only in the Python server for now (phase 1 of
/// `docs/paper-trading-plan.md`). Answering explicitly beats a bare 404, which
/// the dashboard would misread as "no account yet".
async fn paper_not_ported() -> ApiError {
    ApiError::new(
        StatusCode::NOT_IMPLEMENTED,
        Envelope::Detail,
        "paper_not_ported",
        "Paper trading is implemented on the Python server; the Rust port is \
         phase 4 of docs/paper-trading-plan.md",
    )
}

/// Alerts are evaluated by the Python server's background loop, against the
/// shared sqlite store. The Rust port has no such loop yet, so it says so.
async fn alerts_not_ported() -> ApiError {
    ApiError::new(
        StatusCode::NOT_IMPLEMENTED,
        Envelope::Detail,
        "alerts_not_ported",
        "Server-side alerts are implemented on the Python server; the Rust port \
         has no alert evaluator yet",
    )
}

fn parse_symbol(params: &HashMap<String, String>) -> Result<Symbol, ApiError> {
    let raw = params
        .get("symbol")
        .filter(|value| !value.trim().is_empty())
        .ok_or_else(|| ApiError::validation("query.symbol: Field required"))?;
    Symbol::parse(raw).map_err(|error| ApiError::bad_request("invalid_symbol", error.to_string()))
}

fn parse_timeframe(params: &HashMap<String, String>) -> Result<Timeframe, ApiError> {
    match params.get("tf") {
        Some(raw) if !raw.is_empty() => raw
            .parse()
            .map_err(|error: String| ApiError::validation(format!("tf: {error}"))),
        _ => Ok(Timeframe::D1),
    }
}

fn parse_bool(raw: Option<&String>, default: bool) -> Result<bool, ApiError> {
    match raw.map(|value| value.trim().to_lowercase()).as_deref() {
        None | Some("") => Ok(default),
        Some("true" | "1" | "yes") => Ok(true),
        Some("false" | "0" | "no") => Ok(false),
        Some(other) => Err(ApiError::validation(format!(
            "adjusted: {other:?} is not a valid boolean"
        ))),
    }
}

fn parse_datetime(raw: &str) -> Option<DateTime<Utc>> {
    if let Ok(value) = DateTime::parse_from_rfc3339(raw) {
        return Some(value.with_timezone(&Utc));
    }
    for format in ["%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"] {
        if let Ok(naive) = NaiveDateTime::parse_from_str(raw, format) {
            return Some(Utc.from_utc_datetime(&naive));
        }
    }
    NaiveDate::parse_from_str(raw, "%Y-%m-%d")
        .ok()
        .and_then(|date| date.and_hms_opt(0, 0, 0))
        .map(|naive| Utc.from_utc_datetime(&naive))
}

fn parse_id(raw: &str) -> Result<i64, ApiError> {
    raw.parse::<i64>()
        .map_err(|_| ApiError::validation("path.id: value is not a valid integer"))
}

fn payload_name(payload: Result<Json<Value>, JsonRejection>) -> Result<String, ApiError> {
    let Json(value) = payload.map_err(|rejection| ApiError::validation(rejection.body_text()))?;
    let name = value
        .get("name")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|name| !name.is_empty())
        .ok_or_else(|| ApiError::validation("name: Field required"))?;
    if name.chars().count() > 64 {
        return Err(ApiError::validation(
            "name: String should have at most 64 characters",
        ));
    }
    Ok(name.to_string())
}

fn payload_symbol(payload: Result<Json<Value>, JsonRejection>) -> Result<String, ApiError> {
    let Json(value) = payload.map_err(|rejection| ApiError::validation(rejection.body_text()))?;
    let raw = value
        .get("symbol")
        .and_then(Value::as_str)
        .ok_or_else(|| ApiError::validation("symbol: Field required"))?;
    Symbol::parse(raw)
        .map(|symbol| symbol.to_string())
        .map_err(|error| ApiError::bad_request("invalid_symbol", error.to_string()))
}

fn db_error(error: DbError) -> ApiError {
    match error {
        DbError::NotFound(id) => {
            ApiError::not_found("not_found", format!("watchlist {id} not found"))
        }
        DbError::ItemNotFound(symbol, id) => {
            ApiError::not_found("not_found", format!("{symbol} not in watchlist {id}"))
        }
        DbError::DuplicateName(name) => ApiError::conflict(
            "duplicate_watchlist",
            format!("watchlist {name:?} already exists"),
        ),
        DbError::DuplicateItem(symbol, id) => ApiError::conflict(
            "duplicate_item",
            format!("{symbol} already in watchlist {id}"),
        ),
        DbError::InvalidName => {
            ApiError::bad_request("invalid_watchlist", "watchlist name must not be empty")
        }
        DbError::Sqlite(error) => {
            tracing::error!(%error, "sqlite error");
            ApiError::internal("state database error")
        }
    }
}
