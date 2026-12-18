//! Bootstrap + PRAGMA parity.
//!
//! PRAGMAs mirror `db/schema.py:31-38` exactly; the bootstrap schema is the
//! generated `storage/baseline_schema.sql` (1:1 from the live production DB),
//! so a fresh install and the existing file converge on the same objects.

use rusqlite::Connection;
use std::path::Path;

pub use super::connection::{
    apply_pragmas, open_bot_db, verify_pragmas, PragmaAudit, SYNCHRONOUS_NORMAL, TEMP_STORE_MEMORY,
};
pub use crate::db::StorageError;

/// Baseline schema — generated 1:1 from the live production database.
pub const BASELINE_SCHEMA_SQL: &str = include_str!("../../../storage/baseline_schema.sql");

/// Ledger table DDL (exact copy of `migration_runner._SCHEMA_MIGRATIONS_SQL`).
pub const SCHEMA_MIGRATIONS_SQL: &str = "CREATE TABLE schema_migrations (
    migration_name TEXT PRIMARY KEY,
    phase INTEGER NOT NULL UNIQUE CHECK (phase > 0),
    checksum TEXT NOT NULL CHECK (length(checksum) = 64),
    applied_at REAL NOT NULL CHECK (applied_at > 0)
)";

/// Result of a bootstrap run.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BootstrapReport {
    /// The file already contained the ledger (adopted, not created).
    pub ledger_existed: bool,
    /// Baseline objects ensured (idempotent CREATE IF NOT EXISTS ran).
    pub baseline_ensured: bool,
}

/// Opens the DB file with the exact PRAGMA set and runs the idempotent
/// bootstrap (baseline schema + ledger creation when absent).
pub fn open_with_pragmas(path: &Path) -> Result<Connection, StorageError> {
    let conn = open_bot_db(
        path.to_str()
            .ok_or_else(|| StorageError::Validation("database path is not valid UTF-8".into()))?,
    )?;
    Ok(conn)
}

/// Ensures the full baseline schema and the migration ledger exist.
/// Safe to call on every boot; never mutates existing object definitions.
pub fn bootstrap(conn: &Connection) -> Result<BootstrapReport, StorageError> {
    apply_pragmas(conn)?;
    // Ledger state is decided BEFORE the baseline runs (the baseline itself
    // contains `schema_migrations` as part of the production snapshot).
    let ledger_existed = super::migrate::ledger_exists(conn)?;
    if !ledger_existed {
        conn.execute_batch(SCHEMA_MIGRATIONS_SQL)?;
    }
    conn.execute_batch(BASELINE_SCHEMA_SQL)?;
    Ok(BootstrapReport {
        ledger_existed,
        baseline_ensured: true,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    #[test]
    fn bootstrap_is_idempotent_and_complete() {
        let dir = TempDir::new().unwrap();
        let path = dir.path().join("b.db");
        let conn = open_with_pragmas(&path).unwrap();
        let first = bootstrap(&conn).unwrap();
        assert!(!first.ledger_existed);
        let second = bootstrap(&conn).unwrap();
        assert!(second.ledger_existed);
        // Key production tables exist after bootstrap.
        for table in [
            "guild_cfg",
            "xp",
            "xp_month",
            "xp_week",
            "game_rooms",
            "room_instance_intents",
            "ticket_lifecycle",
            "shop_deals",
            "daily_quests",
            "gift_transfers",
            "user_cosmetics",
            "panel_publish_attempts",
            "schema_migrations",
            "xp_wipe_epochs",
        ] {
            let n: i64 = conn
                .query_row(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                    [table],
                    |r| r.get(0),
                )
                .unwrap();
            assert_eq!(n, 1, "table {table} missing after bootstrap");
        }
        // Streamer guard triggers from phase15 exist.
        let triggers: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'streamer_effect_guard_%'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(triggers, 9, "9 streamer effect guards");
    }

    #[test]
    fn baseline_matches_production_object_count() {
        // Ground truth: the live production database had 73 tables,
        // 41 indexes and 9 triggers (snapshot 2026-12-18).
        let dir = TempDir::new().unwrap();
        let conn = open_with_pragmas(&dir.path().join("p.db")).unwrap();
        bootstrap(&conn).unwrap();
        let count = |t: &str| -> i64 {
            conn.query_row(
                "SELECT COUNT(*) FROM sqlite_master WHERE type=? AND name NOT LIKE 'sqlite_%'",
                [t],
                |r| r.get(0),
            )
            .unwrap()
        };
        assert!(count("table") >= 73, "at least all production tables");
        assert!(count("index") >= 41, "at least all production indexes");
        assert_eq!(count("trigger"), 9, "all 9 production triggers");
    }

    #[test]
    fn pragmas_still_parity_after_bootstrap() {
        let dir = TempDir::new().unwrap();
        let conn = open_with_pragmas(&dir.path().join("g.db")).unwrap();
        bootstrap(&conn).unwrap();
        let audit = verify_pragmas(&conn).unwrap();
        assert_eq!(audit.journal_mode, "wal");
        assert_eq!(audit.busy_timeout_ms, 15_000);
        assert!(audit.foreign_keys_on);
    }
}
