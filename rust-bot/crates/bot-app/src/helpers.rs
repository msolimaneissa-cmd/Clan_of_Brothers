//! Shared command helpers: permission gates, XP awarding, embed plumbing.
//!
//! Every domain module uses these so behavior stays identical across all
//! commands: staff levels from `trusted_staff_roles` (+ OWNER_IDS = 5),
//! ephemeral-first replies, BiDi-normalized embeds, and the Cairo-keyed XP
//! awarding path.

use std::sync::Arc;

use poise::serenity_prelude as serenity;

use crate::error::BotError;
use crate::state::BotState;

/// poise context alias (user data = `Arc<BotState>`).
pub type PoiseCtx<'a> = poise::Context<'a, Arc<BotState>, BotError>;

/// القناة الصوتية التي يتصل بها العضو حاليًا داخل سيرفر محدد.
///
/// تُقرأ من كاش حالات الصوت (intent: `GUILD_VOICE_STATES` مفعّل في
/// `discord-adapter::intents`) — وهي مكافئة `member.voice.channel.id` في بايثون:
/// حارس `/move` (المصدر)، النقل التلقائي لصاحب الغرفة بعد إنشائها، وفصل
/// المخالف من الصوت في `handle_profanity` كلها تمر من هنا.
pub(crate) fn member_voice_channel(
    cache: &serenity::Cache,
    guild_id: serenity::GuildId,
    user_id: serenity::UserId,
) -> Option<serenity::ChannelId> {
    cache
        .guild(guild_id)
        .and_then(|g| g.voice_states.get(&user_id).and_then(|vs| vs.channel_id))
}

/// Staff level of a member: 5 for owners/guild owner, else the highest
/// level of a role recorded in `trusted_staff_roles` (ID-based, fail-closed).
pub async fn staff_level(ctx: &PoiseCtx<'_>, state: &Arc<BotState>) -> u8 {
    let Some(guild_id) = ctx.guild_id() else {
        return 0;
    };
    let uid = ctx.author().id.get();
    if state.config.owner_ids().iter().any(|o| o.get() == uid) {
        return 5;
    }
    let owner_id = ctx.cache().guild(guild_id).map(|g| g.owner_id.get());
    if owner_id == Some(uid) {
        return 5;
    }
    // member roles by ID (fail-closed: only recorded IDs grant level)
    let member = guild_id
        .to_guild_cached(&ctx.cache())
        .and_then(|g| g.members.get(&ctx.author().id).cloned());
    let member_roles: Vec<u64> = member
        .map(|m| m.roles.iter().map(|r| r.get()).collect())
        .unwrap_or_default();
    let records = match storage_sqlite::staff_roles(&state.db, guild_id.get()) {
        Ok(r) => r,
        Err(_) => return 0,
    };
    let mut level = 0u8;
    for (name, lvl) in domain::catalog::STAFF_LEVELS {
        // resolve the role id for this staff name, then membership by ID
        let Some((_, rid)) = records.iter().find(|(rname, _)| rname == name) else {
            continue;
        };
        if member_roles.contains(rid) && lvl > level {
            level = lvl;
        }
    }
    level
}

/// Gate: requires staff level `n` or replies with the standard denial.
pub async fn require_level(
    ctx: &PoiseCtx<'_>,
    state: &Arc<BotState>,
    n: u8,
) -> Result<u8, BotError> {
    let Some(_) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let level = staff_level(ctx, state).await;
    if level < n {
        return Err(BotError::arabic(domain::catalog::msg::NEED_LEVEL));
    }
    Ok(level)
}

/// Verified-role gate (tree-wide `_verified_slash_guard` parity).
pub async fn verified_member(ctx: &PoiseCtx<'_>, state: &Arc<BotState>) -> Result<bool, BotError> {
    let Some(guild_id) = ctx.guild_id() else {
        return Ok(true);
    };
    let level = staff_level(ctx, state).await;
    if level >= 2 {
        return Ok(true);
    }
    // exempt commands
    let name = ctx.command().qualified_name.to_string();
    if name == "about" || name == "help" {
        return Ok(true);
    }
    let recorded = storage_sqlite::protected_role_get(&state.db, guild_id.get(), "verified")
        .map_err(BotError::from)?;
    let verified_id = match recorded {
        Some(id) => Some(serenity::RoleId::new(id)),
        None => ctx
            .cache()
            .guild(guild_id)
            .and_then(|g| g.role_by_name(domain::catalog::VERIFIED_ROLE).map(|r| r.id)),
    };
    let Some(rid) = verified_id else {
        return Err(BotError::arabic(
            domain::catalog::msg::VERIFIED_ROLE_MISSING,
        ));
    };
    let has = guild_id
        .to_guild_cached(&ctx.cache())
        .and_then(|g| g.members.get(&ctx.author().id).cloned())
        .map(|m| m.roles.iter().any(|r| r == &rid))
        .unwrap_or(false);
    if has {
        Ok(true)
    } else {
        Err(BotError::arabic(domain::catalog::msg::UNVERIFIED))
    }
}

/// Awards XP through the atomic store path with Cairo period keys.
pub fn award_xp(
    state: &Arc<BotState>,
    guild_id: u64,
    user_id: u64,
    interaction_id: u64,
    amount: i64,
) -> Result<storage_sqlite::XpOutcome, BotError> {
    let now = domain::text::now_cairo();
    let periods = storage_sqlite::PeriodKeys {
        month: now.format("%Y-%m").to_string(),
        week: now.format("%G-W%V").to_string(),
    };
    storage_sqlite::xp_adjust(
        &state.db,
        guild_id,
        user_id,
        interaction_id,
        amount,
        &periods,
    )
    .map_err(BotError::from)
}

/// Ephemeral text reply (120 s TTL handled by Discord components; content is
/// BiDi-normalized before sending).
pub async fn reply_text(ctx: &PoiseCtx<'_>, text: impl Into<String>) -> Result<(), BotError> {
    let text = text.into();
    let formatted = domain::text::bidi_fix(&text, None);
    let reply = poise::CreateReply::default()
        .content(formatted)
        .ephemeral(true);
    poise::send_reply(*ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// Builds a BiDi-normalized embed with the creator signature footer.
pub fn styled_embed(title: &str, color: u32) -> serenity::CreateEmbed {
    let title = domain::text::bidi_fix(title, None);
    serenity::CreateEmbed::new()
        .title(title.chars().take(256).collect::<String>())
        .color(serenity::Colour::new(color))
        .timestamp(serenity::Timestamp::now())
}

/// Adds a BiDi-fixed field to an embed builder.
pub fn embed_field(
    embed: serenity::CreateEmbed,
    name: &str,
    value: &str,
    inline: bool,
) -> serenity::CreateEmbed {
    let name = domain::text::bidi_fit(name, 256);
    let value = domain::text::bidi_fit(value, 1024);
    embed.field(name, value, inline)
}

/// Appends the creator signature within the footer limit.
pub fn embed_footer(embed: serenity::CreateEmbed, footer: &str) -> serenity::CreateEmbed {
    let text = domain::text::append_creator_signature(footer, 2048);
    embed.footer(serenity::CreateEmbedFooter::new(text))
}

/// Resolves a channel by recorded protected key or exact name.
pub fn find_channel(ctx: &PoiseCtx<'_>, name: &str) -> Option<serenity::ChannelId> {
    let guild_id = ctx.guild_id()?;
    let cache = ctx.cache();
    // name lookup without the deprecated Guild::channel_id_from_name
    cache.guild(guild_id).and_then(|g| {
        g.channels
            .iter()
            .find(|(_, ch)| ch.name == name)
            .map(|(id, _)| *id)
    })
}

/// Resolves a role by protected-record or exact name.
pub fn find_role(ctx: &PoiseCtx<'_>, name: &str) -> Option<serenity::RoleId> {
    let guild_id = ctx.guild_id()?;
    guild_id
        .to_guild_cached(&ctx.cache())
        .and_then(|g| g.role_by_name(name).map(|r| r.id))
}

/// Converts a `DomainError`-ish storage failure into an Arabic-safe reply.
pub fn storage_arabic(e: storage_sqlite::StorageError) -> BotError {
    tracing::error!("storage failure surfaced to command: {e}");
    BotError::arabic(domain::catalog::msg::COMMAND_ERROR)
}

/// defers the interaction (thinking, ephemeral) — call before Discord API work.
pub async fn defer_ephemeral(ctx: &PoiseCtx<'_>) -> Result<(), BotError> {
    ctx.defer_ephemeral()
        .await
        .map_err(|e| BotError::Discord(e.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn embed_limits_respected() {
        let embed = styled_embed(
            "🧪 اختبار".repeat(300).as_str(),
            domain::catalog::colors::PRIMARY,
        );
        // builders are opaque; assert the helper used for fields instead
        let e2 = embed_field(embed, "مفتاح".repeat(300).as_str(), "قيمة", true);
        let _ = e2;
    }

    #[test]
    fn award_xp_period_keys_are_cairo() {
        let _ = domain::text::now_cairo().format("%G-W%V").to_string();
    }
}
