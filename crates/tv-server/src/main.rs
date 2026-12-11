mod adjust;
mod api;
mod config;
mod db;
mod directory;
mod error;
mod history;
mod market;
mod market_meta;
mod quotes;
mod store;
mod timefmt;
mod universe;
mod yahoo;

use std::sync::Arc;
use std::time::Instant;

use anyhow::Context;
use tracing_subscriber::EnvFilter;

use crate::api::AppState;
use crate::config::Config;
use crate::db::StateDb;
use crate::directory::Directory;
use crate::history::HistoryService;
use crate::market_meta::MarketMeta;
use crate::quotes::QuoteService;
use crate::store::CandleStore;
use crate::universe::Universe;
use crate::yahoo::YahooClient;

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let boot = Instant::now();
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| EnvFilter::new("tv_server=info,tower_http=info")),
        )
        .init();

    let config = Arc::new(Config::from_env()?);
    let store = Arc::new(CandleStore::new(&config.data_dir)?);
    let db = Arc::new(StateDb::open(config.data_dir.join("state.db"))?);
    let universe_path = config
        .web_dir
        .parent()
        .map(|app| app.join("data").join("universe.json"))
        .unwrap_or_else(|| config.data_dir.join("universe.json"));
    let universe = Arc::new(match Universe::load(&universe_path) {
        Ok(universe) => {
            tracing::info!(path = %universe_path.display(), count = universe.len(), "universe loaded");
            universe
        }
        Err(error) => {
            tracing::warn!(%error, path = %universe_path.display(), "universe unavailable");
            Universe::empty()
        }
    });
    let directory_root = config
        .web_dir
        .parent()
        .map(|app| app.join("data").join("directory"))
        .unwrap_or_else(|| config.data_dir.join("directory"));
    let directory = Arc::new(Directory::load(&directory_root, universe.clone()));
    tracing::info!(
        path = %directory_root.display(),
        markets = directory.markets().len(),
        "symbol directory loaded"
    );
    let yahoo = Arc::new(YahooClient::new(config.http_timeout)?);
    let history = Arc::new(HistoryService::new(
        store.clone(),
        yahoo.clone(),
        config.persist_candles,
    ));
    let quotes = Arc::new(QuoteService::new(
        yahoo.clone(),
        store.clone(),
        config.quote_ttl,
        config.quote_stale,
        config.quote_concurrency,
    ));
    let meta = Arc::new(MarketMeta::new(
        universe.clone(),
        directory.clone(),
        yahoo.clone(),
    ));

    let state = AppState {
        config: config.clone(),
        db,
        universe,
        directory,
        yahoo,
        history,
        quotes,
        meta,
    };
    let app = api::router(state);
    let listener = tokio::net::TcpListener::bind(config.bind_addr())
        .await
        .with_context(|| format!("bind {}", config.bind_addr()))?;

    tracing::info!(
        ready_ms = boot.elapsed().as_millis(),
        addr = %config.bind_addr(),
        data_dir = %config.data_dir.display(),
        persist = config.persist_candles,
        "tradeview ready"
    );
    println!("Tradeview listening on http://{}", config.bind_addr());

    axum::serve(listener, app)
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await?;
    Ok(())
}
