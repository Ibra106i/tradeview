use std::env;
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Runtime configuration. Env names mirror the Python settings so an existing
/// `.env` keeps working; unknown keys are ignored.
#[derive(Debug, Clone)]
pub struct Config {
    pub data_dir: PathBuf,
    pub web_dir: PathBuf,
    pub host: String,
    pub port: u16,
    pub quote_ttl: Duration,
    pub quote_stale: Duration,
    pub http_timeout: Duration,
    pub persist_candles: bool,
    pub quote_concurrency: usize,
}

impl Config {
    pub fn from_env() -> anyhow::Result<Self> {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(Path::parent)
            .map(Path::to_path_buf)
            .unwrap_or_else(|| PathBuf::from("."));

        let data_dir = env_path("DATA_DIR").unwrap_or_else(|| root.join("data"));
        let web_dir = env_path("WEB_DIR").unwrap_or_else(|| root.join("app").join("web"));
        let host = env_string("HOST").unwrap_or_else(|| "127.0.0.1".to_string());
        let port = env_string("PORT")
            .and_then(|value| value.parse().ok())
            .unwrap_or(8000);

        Ok(Self {
            data_dir,
            web_dir,
            host,
            port,
            quote_ttl: Duration::from_secs_f64(env_f64("QUOTE_CACHE_SECONDS", 10.0)),
            quote_stale: Duration::from_secs_f64(env_f64("QUOTE_STALE_SECONDS", 900.0)),
            http_timeout: Duration::from_secs_f64(env_f64("HTTP_TIMEOUT_SECONDS", 20.0)),
            persist_candles: env_bool("TV_PERSIST_CANDLES", true),
            quote_concurrency: env_usize("TV_QUOTE_CONCURRENCY", 6).clamp(1, 16),
        })
    }

    pub fn bind_addr(&self) -> String {
        format!("{}:{}", self.host, self.port)
    }
}

fn env_string(key: &str) -> Option<String> {
    env::var(key)
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
}

fn env_path(key: &str) -> Option<PathBuf> {
    env_string(key).map(PathBuf::from)
}

fn env_f64(key: &str, default: f64) -> f64 {
    env_string(key)
        .and_then(|value| value.parse().ok())
        .unwrap_or(default)
}

fn env_usize(key: &str, default: usize) -> usize {
    env_string(key)
        .and_then(|value| value.parse().ok())
        .unwrap_or(default)
}

fn env_bool(key: &str, default: bool) -> bool {
    match env_string(key).as_deref() {
        Some("1" | "true" | "TRUE" | "yes" | "on") => true,
        Some("0" | "false" | "FALSE" | "no" | "off") => false,
        _ => default,
    }
}
