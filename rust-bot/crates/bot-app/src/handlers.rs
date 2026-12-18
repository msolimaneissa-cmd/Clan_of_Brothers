//! Gateway event pipeline — exact order of the Python `on_message` chain
//! and the other bot.py listeners, implemented through the poise event
//! handler (typed payloads with data access).

use std::sync::Arc;

use poise::serenity_prelude::FullEvent;
use serenity::all::{Context, Member, Message};

use crate::commands;
use crate::error::BotError;
use crate::state::BotState;

/// Framework error hook: Arabic-only replies, internal detail logged.
pub async fn on_framework_error(
    err: poise::FrameworkError<'_, std::sync::Arc<BotState>, BotError>,
) {
    match err {
        poise::FrameworkError::Command { error, ctx, .. } => {
            tracing::error!(
                "command /{} failed: {error} (user {})",
                ctx.command().qualified_name,
                ctx.author().id
            );
            let reply = poise::CreateReply::default()
                .content(error.user_message())
                .ephemeral(true);
            let _ = poise::send_reply(ctx, reply).await;
        }
        poise::FrameworkError::Setup { error, .. } => {
            // Setup failures used to be logged as a bare "poise setup error"
            // that hid the underlying cause — keep the full source chain so
            // Discord HTTP details are always visible in the logs.
            tracing::error!("setup error: {error}{}", source_chain(&error));
        }
        other => {
            tracing::error!("framework error: {other}{}", source_chain(&other));
        }
    }
}

/// `" ← source ← source…"` suffix so nested error causes are never swallowed.
fn source_chain(error: &dyn std::error::Error) -> String {
    let mut out = String::new();
    let mut current = error.source();
    while let Some(source) = current {
        out.push_str(&format!(" ← {source}"));
        current = source.source();
    }
    out
}

/// Central poise event handler — the single dispatch point.
pub async fn poise_event_handler(
    framework: poise::FrameworkContext<'_, Arc<BotState>, BotError>,
    event: &FullEvent,
) -> Result<(), BotError> {
    let ctx = framework.serenity_context;
    let state: &Arc<BotState> = framework.user_data;
    match event {
        FullEvent::Ready { data_about_bot } => {
            tracing::info!("gateway ready — {}", data_about_bot.user.name);
            on_ready(ctx, state).await
        }
        FullEvent::Message { new_message } => {
            let msg = new_message;
            if msg.author.bot {
                return Ok(());
            }
            message_pipeline(ctx, state, msg).await
        }
        FullEvent::GuildMemberAddition { new_member } => {
            member_join_pipeline(ctx, state, new_member).await
        }
        FullEvent::GuildMemberRemoval {
            guild_id,
            user,
            member_data_if_available,
        } => {
            let _ =
                storage_sqlite::member_history_departure(&state.db, guild_id.get(), user.id.get());
            let fallback = Member::default();
            let member = member_data_if_available.as_ref().unwrap_or(&fallback);
            if let Err(err) = commands::community::on_member_remove(ctx, state, member).await {
                tracing::error!("member remove hook: {err}");
            }
            if let Err(err) = commands::rooms::on_member_remove(ctx, state, member).await {
                tracing::error!("room owner-left hook: {err}");
            }
            Ok(())
        }
        FullEvent::VoiceStateUpdate { old, new } => {
            commands::rooms::on_voice_state(ctx, state, old.as_ref(), new).await
        }
        FullEvent::PresenceUpdate { new_data } => {
            commands::streamers::on_presence(ctx, state, None, new_data).await
        }
        FullEvent::GuildAuditLogEntryCreate { entry, .. } => {
            commands::moderation::on_audit_entry(ctx, state, entry).await
        }
        FullEvent::InteractionCreate { interaction } => {
            if let poise::serenity_prelude::Interaction::Component(component) = interaction {
                match dispatch_component(ctx, state, component).await {
                    Ok(true) => {}
                    Ok(false) => {
                        let _ = component.defer(&ctx.http).await;
                    }
                    Err(err) => {
                        tracing::error!("component {}: {err}", component.data.custom_id);
                        let _ = component
                            .edit_response(
                                &ctx.http,
                                poise::serenity_prelude::EditInteractionResponse::new()
                                    .content(err.user_message()),
                            )
                            .await;
                    }
                }
            }
            Ok(())
        }
        _ => Ok(()),
    }
}

/// on_ready: guild lock enforcement, trusted-staff bootstrap.
pub async fn on_ready(ctx: &Context, state: &Arc<BotState>) -> Result<(), BotError> {
    if state.config.strict_guild_lock() {
        for guild in ctx.cache.guilds() {
            let gid = guild.get();
            let allowed = state
                .config
                .allowed_guild_ids()
                .iter()
                .any(|a| a.get() == gid);
            if !allowed {
                tracing::warn!("guild {gid} not allowed — enforcing guild lock");
                let _ = poise::serenity_prelude::GuildId::new(gid)
                    .leave(&ctx.http)
                    .await;
            }
        }
    }
    bootstrap_trusted_staff(ctx, state).await;
    Ok(())
}

/// Adopts role IDs for staff role names; ambiguous names stay unregistered
/// (fail-closed parity of `_bootstrap_trusted_staff_roles`).
async fn bootstrap_trusted_staff(ctx: &Context, state: &Arc<BotState>) {
    // Snapshot role data OUT of the cache guard — the guard is not Send and
    // must never be held across an await.
    let snapshot: Vec<(String, u64, Vec<u64>)> = {
        let Some(guild) = ctx.cache.guild(poise::serenity_prelude::GuildId::new(
            state.config.primary_guild().get(),
        )) else {
            return;
        };
        domain::catalog::STAFF_LEVELS
            .iter()
            .map(|(name, _)| {
                let matches: Vec<u64> = guild
                    .roles
                    .values()
                    .filter(|r| r.name == *name)
                    .map(|r| r.id.get())
                    .collect();
                (name.to_string(), guild.id.get(), matches)
            })
            .collect()
    };
    for (name, guild_id, matches) in snapshot {
        let level = domain::catalog::STAFF_LEVELS
            .iter()
            .find(|(n, _)| *n == name)
            .map(|(_, l)| *l)
            .unwrap_or(0);
        if matches.len() == 1 {
            let _ = storage_sqlite::staff_role_register(&state.db, guild_id, &name, matches[0]);
            tracing::info!("trusted staff role '{name}' (L{level}) registered");
        } else if matches.len() > 1 {
            tracing::warn!("ambiguous staff role '{name}' — skipped (fail-closed)");
        }
    }
}

/// The exact on_message chain of bot.py (§1 inventory).
async fn message_pipeline(
    ctx: &Context,
    state: &Arc<BotState>,
    msg: &Message,
) -> Result<(), BotError> {
    // 1) moderation: trap / everyone-guard / profanity / links / spam
    if commands::moderation::on_message(ctx, state, msg).await? {
        return Ok(());
    }
    // 2) community: suggestions channel intake
    if commands::community::on_message(ctx, state, msg).await? {
        return Ok(());
    }
    // 3) social: chat XP + intro XP + quest slots
    commands::social::on_message(ctx, state, msg).await?;
    Ok(())
}

/// on_member_join chain (bot.py §1): raid shield → history → welcome.
async fn member_join_pipeline(
    ctx: &Context,
    state: &Arc<BotState>,
    member: &Member,
) -> Result<(), BotError> {
    let guild = member.guild_id.get();
    if member.user.bot {
        // snapshot the bots role id before awaiting (cache guard is !Send)
        let bots_role = ctx
            .cache
            .guild(member.guild_id)
            .and_then(|g| g.role_by_name(domain::catalog::BOTS_ROLE).map(|r| r.id));
        if let Some(role_id) = bots_role {
            let _ = member.add_role(&ctx.http, role_id).await;
        }
        return Ok(());
    }
    let raid = {
        let mut window = state.join_window.lock();
        window.record(guild)
    };
    if raid {
        commands::moderation::on_join_raid(ctx, state, member).await?;
        return Ok(()); // welcome skipped during raid
    }
    let _ = storage_sqlite::member_history_join(&state.db, guild, member.user.id.get());
    commands::community::on_member_join(ctx, state, member).await
}

/// Component dispatch by custom_id — mirrors the bot.add_view registry.
async fn dispatch_component(
    ctx: &Context,
    state: &Arc<BotState>,
    component: &poise::serenity_prelude::ComponentInteraction,
) -> Result<bool, BotError> {
    let cid = component.data.custom_id.as_str();
    // verification gate first (pre-verified members can only press it)
    if cid == domain::catalog::cid::GATE_VERIFY {
        return commands::community::verify_gate_click(ctx, state, component).await;
    }
    if commands::shop::on_component(ctx, state, component).await? {
        return Ok(true);
    }
    if commands::tickets::on_component(ctx, state, component).await? {
        return Ok(true);
    }
    if commands::panels::on_component(ctx, state, component).await? {
        return Ok(true);
    }
    if commands::moderation::on_component(ctx, state, component).await? {
        return Ok(true);
    }
    if commands::rooms::on_component(ctx, state, component).await? {
        return Ok(true);
    }
    if commands::social::on_component(ctx, state, component).await? {
        return Ok(true);
    }
    if commands::community::on_component(ctx, state, component).await? {
        return Ok(true);
    }
    tracing::warn!("unhandled component custom_id={cid}");
    Ok(false)
}
