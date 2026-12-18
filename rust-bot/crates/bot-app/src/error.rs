//! Typed error surface for the application layer.
//!
//! Every variant maps to a safe Arabic user message at the edge
//! (docs annex د.2: typed errors per area, Arabic copy at the boundary).
//! Internal detail stays in the log — never leaked to members.

use thiserror::Error;

/// Application error type shared by all commands and handlers.
#[derive(Debug, Error)]
pub enum BotError {
    #[error("storage: {0}")]
    Storage(#[from] storage_sqlite::StorageError),

    #[error("discord api: {0}")]
    Discord(String),

    #[error("validation: {0}")]
    Validation(String),

    /// The interaction arrived more than 3 s after the message was sent —
    /// a stale click must never be answered with a normal reply.
    #[error("stale interaction")]
    // RUST-PARITY-NOTE: reserved for the interaction freshness gate that the
    // Python bot enforces in on_component; the Rust dispatcher logs instead.
    #[allow(dead_code)]
    StaleInteraction,

    /// An ambiguous Discord outcome — never retried blindly.
    #[error("unknown outcome: {0}")]
    // RUST-PARITY-NOTE: parity variant for uncertain API outcomes (rooms
    // intents); call sites currently surface it via tracing + Validation.
    #[allow(dead_code)]
    UnknownOutcome(String),
}

impl BotError {
    /// Arabic user-facing text for this error (safe, no internals).
    pub fn user_message(&self) -> String {
        match self {
            Self::Validation(msg)
                if msg.starts_with('❌')
                    || msg.starts_with('⚠')
                    || msg.starts_with('🔒')
                    || msg.starts_with('📦') =>
            {
                msg.clone()
            }
            Self::StaleInteraction => domain::catalog::msg::STALE_CLICK.to_string(),
            _ => domain::catalog::msg::COMMAND_ERROR.to_string(),
        }
    }

    /// Builds a validation error carrying a ready-to-send Arabic message.
    pub fn arabic(msg: impl Into<String>) -> Self {
        Self::Validation(msg.into())
    }
}

impl From<storage_sqlite::migrate::MigrationError> for BotError {
    fn from(e: storage_sqlite::migrate::MigrationError) -> Self {
        BotError::Storage(storage_sqlite::StorageError::Migration(e))
    }
}

/// Convenience alias used across the application layer.
// RUST-PARITY-NOTE: part of the documented app-layer API surface (docs annex
// د.2); commands currently return Result<_, BotError> directly.
#[allow(dead_code)]
pub type AppResult<T> = Result<T, BotError>;
