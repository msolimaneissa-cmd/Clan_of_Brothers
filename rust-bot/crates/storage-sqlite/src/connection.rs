//! Connection handling with PRAGMA parity against the Python bot.
//!
//! Python source of truth — `db/schema.py`:
//! ```python
//! db.execute("PRAGMA journal_mode=WAL")        # 31
//! db.execute("PRAGMA synchronous=NORMAL")      # 32
//! db.execute("PRAGMA busy_timeout=15000")      # 33
//! db.execute("PRAGMA temp_store=MEMORY")       # 34
//! db.execute("PRAGMA cache_size=-2000")        # 35
//! db.execute("PRAGMA foreign_keys=ON")         # 38
//! ```
//! `db/connection.py:215` additionally sets `cache_size=-2000` on the legacy
//! connection. WAL mode returns "wal" only after it applies to the file.

use rusqlite::Connection;
use thiserror::Error;

#[derive(Debug, Error)]
pub enum StorageError {
    #[error("sqlite failure: {0}")]
    Sqlite(#[from] rusqlite::Error),
}

/// Applies the exact PRAGMA set the Python bot uses.
pub fn apply_pragmas(conn: &Connection) -> Result<(), StorageError> {
    // journal_mode returns the resulting mode; assert WAL stuck.
    let mode: String = conn.query_row("PRAGMA journal_mode=WAL", [], |r| r.get(0))?;
    if mode != "wal" {
        return Err(StorageError::Sqlite(rusqlite::Error::InvalidParameterName(
            format!("journal_mode did not stick: {mode}"),
        )));
    }
    conn.execute_batch(
        "PRAGMA synchronous=NORMAL;
         PRAGMA busy_timeout=15000;
         PRAGMA temp_store=MEMORY;
         PRAGMA cache_size=-2000;
         PRAGMA foreign_keys=ON;",
    )?;
    Ok(())
}

/// Opens the bot database with full PRAGMA parity.
pub fn open_bot_db(path: &str) -> Result<Connection, StorageError> {
    let conn = Connection::open(path)?;
    apply_pragmas(&conn)?;
    Ok(conn)
}

/// Read-back of the PRAGMAs for audit/parity tests.
///
/// SQLite reports `synchronous` and `temp_store` as integers:
/// `synchronous`: 0=DELETE, 1=NORMAL, 2=FULL, 3=EXTRA.
/// `temp_store`: 0=DEFAULT, 1=FILE, 2=MEMORY, 3=LOCKED.
#[derive(Debug, PartialEq, Eq)]
pub struct PragmaAudit {
    pub journal_mode: String,
    pub synchronous: i64,
    pub busy_timeout_ms: u64,
    pub temp_store: i64,
    pub cache_size_pages: i64,
    pub foreign_keys_on: bool,
}

/// `PRAGMA synchronous` value meaning NORMAL.
pub const SYNCHRONOUS_NORMAL: i64 = 1;
/// `PRAGMA temp_store` value meaning MEMORY.
pub const TEMP_STORE_MEMORY: i64 = 2;

/// Reads the live PRAGMA values from an open connection.
pub fn verify_pragmas(conn: &Connection) -> Result<PragmaAudit, StorageError> {
    let journal_mode: String = conn.query_row("PRAGMA journal_mode", [], |r| r.get(0))?;
    let synchronous: i64 = conn.query_row("PRAGMA synchronous", [], |r| r.get(0))?;
    let busy_timeout_ms: i64 = conn.query_row("PRAGMA busy_timeout", [], |r| r.get(0))?;
    let temp_store: i64 = conn.query_row("PRAGMA temp_store", [], |r| r.get(0))?;
    let cache_size_pages: i64 = conn.query_row("PRAGMA cache_size", [], |r| r.get(0))?;
    let fk_on: i64 = conn.query_row("PRAGMA foreign_keys", [], |r| r.get(0))?;
    Ok(PragmaAudit {
        journal_mode,
        synchronous,
        busy_timeout_ms: busy_timeout_ms.max(0) as u64,
        temp_store,
        cache_size_pages,
        foreign_keys_on: fk_on == 1,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pragmas_match_python_schema() {
        let dir = tempfile::tempdir().expect("tempdir");
        let db_path = dir.path().join("parity.db");
        let conn = open_bot_db(db_path.to_str().expect("utf8 path")).expect("open");
        let audit = verify_pragmas(&conn).expect("audit");

        assert_eq!(audit.journal_mode, "wal");
        assert_eq!(audit.synchronous, SYNCHRONOUS_NORMAL);
        assert_eq!(audit.busy_timeout_ms, 15_000);
        assert_eq!(audit.temp_store, TEMP_STORE_MEMORY);
        assert_eq!(audit.cache_size_pages, -2_000);
        assert!(audit.foreign_keys_on);
    }

    #[test]
    fn integrity_check_passes_on_fresh_file() {
        let dir = tempfile::tempdir().expect("tempdir");
        let db_path = dir.path().join("fresh.db");
        let conn = open_bot_db(db_path.to_str().expect("utf8 path")).expect("open");
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)", [])
            .expect("create");
        conn.execute("INSERT INTO t (id) VALUES (1)", [])
            .expect("insert");
        let ok: String = conn
            .query_row("PRAGMA integrity_check", [], |r| r.get(0))
            .expect("integrity");
        assert_eq!(ok, "ok");
    }

    #[test]
    fn foreign_key_violations_are_enforced() {
        let dir = tempfile::tempdir().expect("tempdir");
        let db_path = dir.path().join("fk.db");
        let conn = open_bot_db(db_path.to_str().expect("utf8 path")).expect("open");
        conn.execute_batch(
            "CREATE TABLE parent (id INTEGER PRIMARY KEY);
             CREATE TABLE child (pid INTEGER REFERENCES parent(id));",
        )
        .expect("schema");
        let insert = conn.execute("INSERT INTO child (pid) VALUES (99)", []);
        assert!(insert.is_err(), "FK must be enforced with foreign_keys=ON");
    }

    #[test]
    fn wal_files_created() {
        let dir = tempfile::tempdir().expect("tempdir");
        let db_path = dir.path().join("wal.db");
        let conn = open_bot_db(db_path.to_str().expect("utf8 path")).expect("open");
        conn.execute("CREATE TABLE w (id INTEGER PRIMARY KEY)", [])
            .expect("create");
        conn.execute("INSERT INTO w (id) VALUES (7)", [])
            .expect("insert");
        assert!(
            db_path.with_extension("db-wal").exists() || {
                // WAL may be checkpointed on close; while open the -wal file exists.
                drop(conn);
                false
            }
        );
    }
}
