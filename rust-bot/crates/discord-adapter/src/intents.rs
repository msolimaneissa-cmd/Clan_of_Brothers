//! Gateway intents — parity with `bot.py:1909-1918`.
//!
//! Python:
//! ```python
//! intents = discord.Intents.default()   # كل non-privileged intents
//! intents.presences = True
//! intents.members = True
//! intents.message_content = True
//! intents.voice_states = True
//! intents.guilds = True
//! intents.reactions = True
//! intents.moderation = True
//! ```
//! `discord.Intents.default()` enables every non-privileged intent; the code
//! then switches ON all three privileged ones. serenity's `GatewayIntents::
//! non_privileged()` is the exact equivalent of `Intents.default()`, so the
//! Rust adapter requests non_privileged + the same three privileged bits.
//! No silent reduction (docs §5: لا تقليل أو إضافة قبل إثبات الاستخدام).

use serenity::model::gateway::GatewayIntents;

pub fn build_intents() -> GatewayIntents {
    GatewayIntents::non_privileged()
        | GatewayIntents::GUILD_MEMBERS
        | GatewayIntents::GUILD_PRESENCES
        | GatewayIntents::MESSAGE_CONTENT
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn intents_cover_the_documented_bot_py_set() {
        let i = build_intents();
        // Privileged trio explicitly enabled in bot.py:
        assert!(
            i.contains(GatewayIntents::GUILD_MEMBERS),
            "intents.members = True"
        );
        assert!(
            i.contains(GatewayIntents::GUILD_PRESENCES),
            "intents.presences = True"
        );
        assert!(
            i.contains(GatewayIntents::MESSAGE_CONTENT),
            "intents.message_content = True"
        );
        // Named set from bot.py comments:
        assert!(i.contains(GatewayIntents::GUILDS), "intents.guilds = True");
        assert!(
            i.contains(GatewayIntents::GUILD_VOICE_STATES),
            "intents.voice_states = True"
        );
        assert!(
            i.contains(GatewayIntents::GUILD_MESSAGE_REACTIONS),
            "intents.reactions = True"
        );
        assert!(
            i.contains(GatewayIntents::GUILD_MODERATION),
            "intents.moderation = True (anti-nuke)"
        );
        // auto-moderation events stay enabled as in discord.py default():
        assert!(i.contains(GatewayIntents::AUTO_MODERATION_EXECUTION));
    }
}
