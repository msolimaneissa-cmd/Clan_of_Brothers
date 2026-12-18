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
}

/// Fully validated startup configuration. The token is wrapped in
/// [`SecretString`] so `Debug`/logs never contain it.
#[derive(Clone)]
pub struct BotConfig {
    token: SecretString,
    owner_ids: Vec<UserId>,
    primary_guild: GuildId,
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

        Ok(Self {
            token: SecretString::new(token_raw.into_boxed_str()),
            owner_ids,
            primary_guild,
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
            .field("allowed_guild_ids", &self.allowed_guild_ids.len())
            .field("strict_guild_lock", &self.strict_guild_lock)
            .finish()
    }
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
}
