#![forbid(unsafe_code)]
//! Shared test fixtures: temporary SQLite databases with the exact PRAGMA
//! profile the bot uses, so every crate's tests run against parity-grade
//! fixtures instead of hand-rolled connections.

use rusqlite::Connection;

/// A temporary database file with the production PRAGMA profile applied.
pub struct TempDb {
    _dir: tempfile::TempDir,
    pub conn: Connection,
}

impl TempDb {
    pub fn new(tag: &str) -> Self {
        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join(format!("{tag}.db"));
        let conn =
            storage_sqlite::open_bot_db(path.to_str().expect("utf8")).expect("open parity db");
        Self { _dir: dir, conn }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn temp_db_has_production_pragmas() {
        let db = TempDb::new("fixture");
        let audit = storage_sqlite::verify_pragmas(&db.conn).expect("audit");
        assert_eq!(audit.journal_mode, "wal");
        assert_eq!(audit.busy_timeout_ms, 15_000);
        assert!(audit.foreign_keys_on);
    }
}
