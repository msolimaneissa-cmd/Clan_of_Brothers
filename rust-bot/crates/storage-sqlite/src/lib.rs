#![forbid(unsafe_code)]
//! SQLite storage layer — Rust side of the shared database.
//!
//! Parity mandate (docs/COMPLETE_BOT_REDESIGN_PLAN.md annex د.4): the file and
//! schema stay untouched during the migration; PRAGMAs must match
//! `db/schema.py:31-38` exactly so the same file behaves identically under
//! Python and Rust.

pub mod connection;

pub use connection::{apply_pragmas, open_bot_db, verify_pragmas, PragmaAudit};
