//! Slash-command registry — one module per product domain.
//!
//! Contract for every domain module (parity contract of the Python cogs):
//! ```ignore
//! pub fn commands() -> Vec<poise::Command<std::sync::Arc<BotState>, BotError>>
//! pub async fn on_message(ctx, state, msg) -> Result<bool, BotError>   // true = consumed
//! pub async fn on_member_join(ctx, state, member) -> Result<(), BotError>
//! pub async fn on_member_remove(ctx, state, member) -> Result<(), BotError>
//! pub async fn on_voice_state(ctx, state, old, new) -> Result<(), BotError>
//! pub async fn on_component(ctx, state, interaction) -> Result<bool, BotError> // true = handled
//! ```
//! Modules own exactly one file; shared state lives in `state.rs`.

use crate::error::BotError;
use crate::state::BotState;

pub mod admin;
pub mod community;
pub mod content;
pub mod moderation;
pub mod panels;
pub mod rooms;
pub mod shop;
pub mod social;
pub mod streamers;
pub mod tickets;

/// Full command surface (order defines /help grouping).
pub fn all_commands() -> Vec<poise::Command<std::sync::Arc<BotState>, BotError>> {
    let mut v = Vec::new();
    v.extend(community::commands());
    v.extend(community::profile_commands());
    v.extend(social::commands());
    v.extend(admin::commands());
    v.extend(moderation::commands());
    v.extend(rooms::commands());
    v.extend(shop::commands());
    v.extend(tickets::commands());
    v.extend(panels::commands());
    v.extend(streamers::commands());
    v.extend(content::commands());
    v
}
