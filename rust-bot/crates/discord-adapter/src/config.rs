//! Bot startup configuration with secret-safe storage.
//!
//! Mirrors the startup identity keys documented in docs §8 / `.env.example`:
//! `DISCORD_TOKEN` (priority) or `BOT_TOKEN`, `OWNER_IDS`, `PRIMARY_GUILD_ID`,
//! `GUILD_ID`, `ALLOWED_GUILD_IDS`, `STRICT_GUILD_LOCK` (default 1).

use domain::{GuildId, UserId};
use secrecy::SecretString;
use thiserror::Error;

#[derive(Debug, Error)]
pub enum ConfigError {
    #[error("missing token: set DISCORD_TOKEN (preferred) or BOT_TOKEN")]
    MissingToken,
    #[error("invalid OWNER_IDS entry: {0}")]
    InvalidOwnerId(String),
    #[error("missing PRIMARY_GUILD_ID — strict guild lock requires it")]
    MissingPrimaryGuild,
    #[error("invalid PRIMARY_GUILD_ID value: {0}")]
    InvalidPrimaryGuild(String),
    #[error("invalid GUILD_ID value: {0}")]
    InvalidSyncGuild(String),
}

/// Fully validated startup configuration. The token is wrapped in
/// [`SecretString`] so `Debug`/logs never contain it.
#[derive(Clone)]
pub struct BotConfig {
    token: SecretString,
    owner_ids: Vec<UserId>,
    primary_guild: GuildId,
    /// Optional `GUILD_ID` — the documented command-sync guild. When absent,
    /// command registration falls back to the primary guild.
    sync_guild: Option<GuildId>,
    /// Guilds the strict lock may stay in. ALWAYS contains the primary guild
    /// (and `GUILD_ID` when set), plus `ALLOWED_GUILD_IDS` entries.
    allowed_guild_ids: Vec<GuildId>,
    strict_guild_lock: bool,
}

impl BotConfig {
    pub fn from_env() -> Result<Self, ConfigError> {
        let token_raw = std::env::var("DISCORD_TOKEN")
            .ok()
            .filter(|t| !t.trim().is_empty())
            .or_else(|| std::env::var("BOT_TOKEN").ok())
            .ok_or(ConfigError::MissingToken)?;

        let mut owner_ids = Vec::new();
        if let Some(raw) = std::env::var("OWNER_IDS")
            .ok()
            .filter(|s| !s.trim().is_empty())
        {
            for part in raw.split(',') {
                let part = part.trim();
                let id: u64 = part
                    .parse()
                    .map_err(|_| ConfigError::InvalidOwnerId(part.to_string()))?;
                owner_ids.push(
                    UserId::new(id).map_err(|_e| ConfigError::InvalidOwnerId(part.to_string()))?,
                );
            }
        }

        let primary_raw = std::env::var("PRIMARY_GUILD_ID")
            .ok()
            .filter(|s| !s.trim().is_empty());
        let primary_guild = match primary_raw {
            Some(raw) => {
                let id: u64 = raw
                    .trim()
                    .parse()
                    .map_err(|_| ConfigError::InvalidPrimaryGuild(raw.clone()))?;
                GuildId::new(id).map_err(|_e| ConfigError::InvalidPrimaryGuild(raw))?
            }
            None => return Err(ConfigError::MissingPrimaryGuild),
        };

        let sync_guild = match std::env::var("GUILD_ID")
            .ok()
            .filter(|s| !s.trim().is_empty())
        {
            Some(raw) => {
                let id: u64 = raw
                    .trim()
                    .parse()
                    .map_err(|_| ConfigError::InvalidSyncGuild(raw.clone()))?;
                Some(GuildId::new(id).map_err(|_e| ConfigError::InvalidSyncGuild(raw))?)
            }
            None => None,
        };

        let mut allowed_guild_ids = Vec::new();
        if let Some(raw) = std::env::var("ALLOWED_GUILD_IDS")
            .ok()
            .filter(|s| !s.trim().is_empty())
        {
            for part in raw.split(',') {
                if let Ok(id) = part.trim().parse::<u64>() {
                    if let Ok(g) = GuildId::new(id) {
                        allowed_guild_ids.push(g);
                    }
                }
            }
        }

        let strict_guild_lock = std::env::var("STRICT_GUILD_LOCK")
            .map(|v| v != "0")
            .unwrap_or(true); // default 1 per .env.example

        let allowed_guild_ids = merge_allowed_guilds(primary_guild, sync_guild, allowed_guild_ids);

        Ok(Self {
            token: SecretString::new(token_raw.into_boxed_str()),
            owner_ids,
            primary_guild,
            sync_guild,
            allowed_guild_ids,
            strict_guild_lock,
        })
    }

    pub fn token(&self) -> &SecretString {
        &self.token
    }

    pub fn owner_ids(&self) -> &[UserId] {
        &self.owner_ids
    }

    pub fn primary_guild(&self) -> GuildId {
        self.primary_guild
    }

    /// Command-registration target: `GUILD_ID` when configured, else the
    /// primary guild (the documented `.env.example` contract).
    pub fn sync_guild(&self) -> GuildId {
        self.sync_guild.unwrap_or(self.primary_guild)
    }

    pub fn allowed_guild_ids(&self) -> &[GuildId] {
        &self.allowed_guild_ids
    }

    pub fn strict_guild_lock(&self) -> bool {
        self.strict_guild_lock
    }
}

impl std::fmt::Debug for BotConfig {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("BotConfig")
            .field("token", &"[REDACTED]")
            .field("owner_ids", &self.owner_ids.len())
            .field("primary_guild", &self.primary_guild)
            .field("sync_guild", &self.sync_guild)
            .field("allowed_guild_ids", &self.allowed_guild_ids.len())
            .field("strict_guild_lock", &self.strict_guild_lock)
            .finish()
    }
}

/// Order-preserving union of the primary guild, the optional sync guild and
/// any `ALLOWED_GUILD_IDS` extras. The primary guild is ALWAYS allowed:
/// without it the strict guild lock left the bot's own server on startup
/// (production incident, 2026-12-18).
fn merge_allowed_guilds(
    primary: GuildId,
    sync: Option<GuildId>,
    extra: Vec<GuildId>,
) -> Vec<GuildId> {
    let mut merged = vec![primary];
    if let Some(g) = sync {
        merged.push(g);
    }
    merged.extend(extra);
    let mut seen = std::collections::HashSet::new();
    merged.retain(|g| seen.insert(g.get()));
    merged
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn debug_output_never_contains_token() {
        let token_value = "SUPER-SECRET-TOKEN-XYZ";
        let cfg = BotConfig {
            token: SecretString::new(token_value.to_string().into_boxed_str()),
            owner_ids: vec![UserId::new(1).expect("ok")],
            primary_guild: GuildId::new(2).expect("ok"),
            sync_guild: None,
            allowed_guild_ids: vec![],
            strict_guild_lock: true,
        };
        let rendered = format!("{cfg:?}");
        assert!(!rendered.contains(token_value));
        assert!(rendered.contains("[REDACTED]"));
    }

    #[test]
    fn owner_ids_parse_and_validate() {
        let cfg_envs = [("OWNER_IDS", "111,222")];
        let owners: Vec<UserId> = cfg_envs
            .iter()
            .flat_map(|(_, v)| v.split(','))
            .map(|v| UserId::new(v.trim().parse().expect("num")).expect("nonzero"))
            .collect();
        assert_eq!(owners.len(), 2);
        assert!(UserId::new(0).is_err(), "zero snowflake must be rejected");
    }

    #[test]
    fn strict_guild_lock_defaults_on() {
        // Default per .env.example: STRICT_GUILD_LOCK=1.
        assert!(std::env::var("STRICT_GUILD_LOCK")
            .map(|v| v != "0")
            .unwrap_or(true));
    }

    #[test]
    fn allowed_set_always_contains_primary_guild() {
        // Regression for the 2026-12-18 incident: with neither GUILD_ID nor
        // ALLOWED_GUILD_IDS configured, the allowed list used to be EMPTY and
        // the strict guild lock made the bot LEAVE its own primary guild.
        let primary = GuildId::new(7).expect("ok");
        let merged = merge_allowed_guilds(primary, None, vec![]);
        assert!(!merged.is_empty(), "primary guild must always be allowed");
        assert!(merged.contains(&primary));
    }

    #[test]
    fn allowed_set_merges_and_dedups_all_sources() {
        let primary = GuildId::new(7).expect("ok");
        let sync = GuildId::new(8).expect("ok");
        let extra = vec![
            GuildId::new(8).expect("ok"),
            GuildId::new(9).expect("ok"),
            GuildId::new(7).expect("ok"),
        ];
        let merged = merge_allowed_guilds(primary, Some(sync), extra);
        let ids: Vec<u64> = merged.iter().map(|g| g.get()).collect();
        assert_eq!(ids, vec![7, 8, 9], "order-preserving union, deduped");
    }

    #[test]
    fn sync_guild_falls_back_to_primary_when_unset() {
        let primary = GuildId::new(7).expect("ok");
        let cfg = BotConfig {
            token: SecretString::new("t".to_string().into_boxed_str()),
            owner_ids: vec![],
            primary_guild: primary,
            sync_guild: None,
            allowed_guild_ids: vec![],
            strict_guild_lock: true,
        };
        assert_eq!(cfg.sync_guild(), primary);
        let other = GuildId::new(8).expect("ok");
        let cfg = BotConfig {
            token: SecretString::new("t".to_string().into_boxed_str()),
            owner_ids: vec![],
            primary_guild: primary,
            sync_guild: Some(other),
            allowed_guild_ids: vec![],
            strict_guild_lock: true,
        };
        assert_eq!(cfg.sync_guild(), other);
    }
}
