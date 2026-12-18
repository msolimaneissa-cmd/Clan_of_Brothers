#![forbid(unsafe_code)]
//! Discord adapter — the only crate allowed to depend on `serenity`.
//!
//! Phase-1 PoC slice: intent parity and secret-safe configuration.
//! The Gateway client itself is wired in the adapter port slice; it must not
//! leak serenity types beyond this crate.

pub mod config;
pub mod intents;

pub use config::{BotConfig, ConfigError};
pub use intents::build_intents;
