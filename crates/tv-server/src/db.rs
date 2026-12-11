use std::path::Path;
use std::sync::{Arc, Mutex};

use rusqlite::{params, Connection, ErrorCode, OptionalExtension};
use serde::Serialize;

const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS watchlists (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS watchlist_items (
    watchlist_id INTEGER NOT NULL REFERENCES watchlists(id) ON DELETE CASCADE,
    symbol       TEXT NOT NULL,
    PRIMARY KEY (watchlist_id, symbol)
);
CREATE TABLE IF NOT EXISTS provider_health (
    provider   TEXT PRIMARY KEY,
    state      TEXT NOT NULL,
    last_error TEXT,
    updated_at TEXT NOT NULL
);
"#;

#[derive(Debug, Clone, Serialize)]
pub struct Watchlist {
    pub id: i64,
    pub name: String,
    pub items: Vec<String>,
}

#[derive(Debug, thiserror::Error)]
pub enum DbError {
    #[error("watchlist {0} not found")]
    NotFound(i64),
    #[error("watchlist {0:?} already exists")]
    DuplicateName(String),
    #[error("{0} already in watchlist {1}")]
    DuplicateItem(String, i64),
    #[error("{0} not in watchlist {1}")]
    ItemNotFound(String, i64),
    #[error("watchlist name must not be empty")]
    InvalidName,
    #[error(transparent)]
    Sqlite(#[from] rusqlite::Error),
}

/// Single-user SQLite state. One connection behind a mutex is enough for this
/// workload and avoids async pool plumbing for a two-table database.
pub struct StateDb {
    conn: Arc<Mutex<Connection>>,
}

impl StateDb {
    pub fn open(path: impl AsRef<Path>) -> rusqlite::Result<Self> {
        let path = path.as_ref();
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).ok();
        }
        let conn = Connection::open(path)?;
        conn.pragma_update(None, "journal_mode", "WAL")?;
        conn.pragma_update(None, "foreign_keys", "ON")?;
        conn.pragma_update(None, "busy_timeout", 15_000)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Arc::new(Mutex::new(conn)),
        })
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Connection> {
        self.conn
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    pub fn list(&self) -> Result<Vec<Watchlist>, DbError> {
        let conn = self.lock();
        let mut lists = conn.prepare("SELECT id, name FROM watchlists ORDER BY id")?;
        let rows = lists
            .query_map([], |row| {
                Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;

        let mut items = conn.prepare(
            "SELECT watchlist_id, symbol FROM watchlist_items ORDER BY watchlist_id, symbol",
        )?;
        let mut grouped: std::collections::HashMap<i64, Vec<String>> =
            std::collections::HashMap::new();
        let item_rows = items.query_map([], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?))
        })?;
        for row in item_rows {
            let (id, symbol) = row?;
            grouped.entry(id).or_default().push(symbol);
        }

        Ok(rows
            .into_iter()
            .map(|(id, name)| Watchlist {
                id,
                name,
                items: grouped.remove(&id).unwrap_or_default(),
            })
            .collect())
    }

    pub fn get(&self, id: i64) -> Result<Watchlist, DbError> {
        let conn = self.lock();
        let name: Option<String> = conn
            .query_row("SELECT name FROM watchlists WHERE id = ?1", [id], |row| {
                row.get(0)
            })
            .optional()?;
        let Some(name) = name else {
            return Err(DbError::NotFound(id));
        };
        let mut statement = conn.prepare(
            "SELECT symbol FROM watchlist_items WHERE watchlist_id = ?1 ORDER BY symbol",
        )?;
        let items = statement
            .query_map([id], |row| row.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(Watchlist { id, name, items })
    }

    pub fn create(&self, name: &str) -> Result<Watchlist, DbError> {
        let clean = name.trim();
        if clean.is_empty() {
            return Err(DbError::InvalidName);
        }
        let conn = self.lock();
        match conn.execute("INSERT INTO watchlists (name) VALUES (?1)", [clean]) {
            Ok(_) => {
                let id = conn.last_insert_rowid();
                Ok(Watchlist {
                    id,
                    name: clean.to_string(),
                    items: Vec::new(),
                })
            }
            Err(error) if is_constraint(&error) => Err(DbError::DuplicateName(clean.to_string())),
            Err(error) => Err(error.into()),
        }
    }

    pub fn rename(&self, id: i64, name: &str) -> Result<Watchlist, DbError> {
        let clean = name.trim();
        if clean.is_empty() {
            return Err(DbError::InvalidName);
        }
        self.get(id)?;
        let conn = self.lock();
        match conn.execute(
            "UPDATE watchlists SET name = ?1 WHERE id = ?2",
            params![clean, id],
        ) {
            Ok(_) => Ok(Watchlist {
                id,
                name: clean.to_string(),
                items: self.items_locked(&conn, id)?,
            }),
            Err(error) if is_constraint(&error) => Err(DbError::DuplicateName(clean.to_string())),
            Err(error) => Err(error.into()),
        }
    }

    pub fn delete(&self, id: i64) -> Result<(), DbError> {
        self.get(id)?;
        let conn = self.lock();
        conn.execute("DELETE FROM watchlists WHERE id = ?1", [id])?;
        Ok(())
    }

    pub fn add_item(&self, id: i64, symbol: &str) -> Result<Watchlist, DbError> {
        let existing = self.get(id)?;
        if existing.items.iter().any(|item| item == symbol) {
            return Err(DbError::DuplicateItem(symbol.to_string(), id));
        }
        let conn = self.lock();
        conn.execute(
            "INSERT INTO watchlist_items (watchlist_id, symbol) VALUES (?1, ?2)",
            params![id, symbol],
        )?;
        let mut items = existing.items;
        items.push(symbol.to_string());
        items.sort();
        Ok(Watchlist {
            id,
            name: existing.name,
            items,
        })
    }

    pub fn remove_item(&self, id: i64, symbol: &str) -> Result<Watchlist, DbError> {
        let existing = self.get(id)?;
        let conn = self.lock();
        let changed = conn.execute(
            "DELETE FROM watchlist_items WHERE watchlist_id = ?1 AND symbol = ?2",
            params![id, symbol],
        )?;
        if changed == 0 {
            return Err(DbError::ItemNotFound(symbol.to_string(), id));
        }
        Ok(Watchlist {
            id,
            name: existing.name,
            items: existing
                .items
                .into_iter()
                .filter(|item| item != symbol)
                .collect(),
        })
    }

    fn items_locked(&self, conn: &Connection, id: i64) -> rusqlite::Result<Vec<String>> {
        let mut statement = conn.prepare(
            "SELECT symbol FROM watchlist_items WHERE watchlist_id = ?1 ORDER BY symbol",
        )?;
        let collected = statement
            .query_map([id], |row| row.get::<_, String>(0))?
            .collect();
        collected
    }
}

fn is_constraint(error: &rusqlite::Error) -> bool {
    matches!(
        error,
        rusqlite::Error::SqliteFailure(inner, _) if inner.code == ErrorCode::ConstraintViolation
    )
}
