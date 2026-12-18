//! The SQLite storage layer of the Clan of Brothers bot (Rust side).
//!
//! Parity mandate (docs/COMPLETE_BOT_REDESIGN_PLAN.md annex د.4): the file and
//! schema stay untouched by the language migration. The baseline schema in
//! `storage/baseline_schema.sql` was generated 1:1 from the live production
//! database; the 19 checked-in `migrations/phase*.sql` files are applied by
//! the same checksum-ledger protocol as `db/migration_runner.py`.

pub mod connection;
pub mod db;
pub mod migrate;
pub mod schema;
pub mod store;

pub use connection::{
    apply_pragmas, open_bot_db, verify_pragmas, PragmaAudit, StorageError as PragmaStorageError,
};
pub use db::{Db, StorageError};
pub use migrate::{apply_pending, load_migrations, Migration, MigrationError, MIGRATION_SQLS};
pub use schema::{bootstrap, BootstrapReport};
pub use store::*;

/// Seconds since the UNIX epoch (single clock source for created_at fields).
pub fn now_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}
