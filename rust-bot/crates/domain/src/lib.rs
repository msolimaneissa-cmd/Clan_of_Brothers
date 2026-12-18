#![forbid(unsafe_code)]
//! Pure domain layer of the Clan of Brothers bot.
//!
//! No Discord library, no SQLite library — only policies, typed identifiers,
//! progression math and constants mirrored 1:1 from the Python sources that
//! are the source of truth (`config.py`, `db/`).
//!
//! Parity rule (docs/COMPLETE_BOT_REDESIGN_PLAN.md §3.1): every value here is
//! copied verbatim from the referenced Python constant and guarded by a test.

pub mod catalog;
pub mod error;
pub mod ids;
pub mod progression;
pub mod rooms_policy;
pub mod text;

pub use error::DomainError;
pub use ids::{ChannelId, GuildId, MessageId, RoleId, UserId};
