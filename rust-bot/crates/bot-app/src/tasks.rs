//! Background task scheduler — parity of the bot.py tasks.loop set.
//!
//! Each loop is a named tokio task with a heartbeat for /health and a
//! bounded memory footprint. Enabled flags mirror the Python defaults
//! (all optional cleanup loops default-off).

use std::sync::Arc;
use std::time::Duration;

use serenity::client::Context;

use crate::state::BotState;

/// Starts every scheduled task. Idempotent per session.
pub fn start_all(ctx: Context, state: Arc<BotState>) {
    // presence rotator (75 s) — always
    spawn("presence", 75, state.clone(), {
        let ctx = ctx.clone();
        let state = state.clone();
        move || {
            let ctx = ctx.clone();
            let state = state.clone();
            Box::pin(async move {
                presence_tick(&ctx, &state).await;
            }) as std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>>
        }
    });
    // voice XP (60 s) — always
    spawn("voice_xp", 60, state.clone(), {
        let ctx = ctx.clone();
        let state = state.clone();
        move || {
            let ctx = ctx.clone();
            let state = state.clone();
            Box::pin(async move {
                voice_xp_tick(&ctx, &state).await;
            }) as std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>>
        }
    });
    // streamer watch (60 s) — always
    spawn("stream_watch", 60, state.clone(), {
        let ctx = ctx.clone();
        let state = state.clone();
        move || {
            let ctx = ctx.clone();
            let state = state.clone();
            Box::pin(async move {
                crate::commands::streamers::stream_watch_tick(&ctx, &state).await;
            }) as std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>>
        }
    });
    // MVP spotlight (1 h) — always
    spawn("mvp_spotlight", 3600, state.clone(), {
        let state = state.clone();
        move || {
            let state = state.clone();
            Box::pin(async move {
                crate::commands::admin::mvp_spotlight_tick(&state).await;
            }) as std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>>
        }
    });
    // content sync (30 min) — flag-gated
    if flag_on("CONTENT_AUTOPUBLISH_ENABLED") {
        spawn("content_publish", 1800, state.clone(), {
            let ctx = ctx.clone();
            let state = state.clone();
            move || {
                let ctx = ctx.clone();
                let state = state.clone();
                Box::pin(async move {
                    crate::commands::content::publish_tick(&ctx, &state).await;
                })
                    as std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>>
            }
        });
    }
    // room cleanup (30 s) — flag-gated (AUTO_ROOM_CLEANUP_ENABLED)
    if flag_on("AUTO_ROOM_CLEANUP_ENABLED") {
        spawn("room_cleanup", 30, state.clone(), {
            let ctx = ctx.clone();
            let state = state.clone();
            move || {
                let ctx = ctx.clone();
                let state = state.clone();
                Box::pin(async move {
                    crate::commands::rooms::cleanup_tick(&ctx, &state).await;
                })
                    as std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>>
            }
        });
    }
    // session scheduler (45 s) — social /when reminders
    spawn("sessions", 45, state.clone(), {
        let ctx = ctx.clone();
        let state = state.clone();
        move || {
            let ctx = ctx.clone();
            let state = state.clone();
            Box::pin(async move {
                crate::commands::social::sessions_tick(&ctx, &state).await;
            }) as std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>>
        }
    });
}

fn flag_on(name: &str) -> bool {
    std::env::var(name).map(|v| v == "1").unwrap_or(false)
}

/// Spawns a named repeating task with heartbeat bookkeeping — every tick
/// stamps `state.task_heartbeats`, which `/health` (admin.rs) reads. The
/// heartbeat lives in the shared state, not thread-locals: tokio workers
/// move tasks between threads, so a thread_local map would scatter and
/// silently lose the beats.
fn spawn<F, Fut>(name: &'static str, interval_secs: u64, state: Arc<BotState>, make_task: F)
where
    F: Fn() -> Fut + Send + 'static,
    Fut: std::future::Future<Output = ()> + Send + 'static,
{
    tokio::spawn(async move {
        let mut ticker = tokio::time::interval(Duration::from_secs(interval_secs));
        ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        ticker.tick().await; // immediate first tick skipped (startup burst guard)
        loop {
            ticker.tick().await;
            make_task().await;
            state.heartbeat(name);
        }
    });
}

/// Rotating presence slides (bot.py presence_rotator).
async fn presence_tick(ctx: &Context, state: &Arc<BotState>) {
    let member_count = ctx
        .cache
        .guild(poise::serenity_prelude::GuildId::new(
            state.config.primary_guild().get(),
        ))
        .map(|g| g.member_count)
        .unwrap_or(0);
    let slide = format!(
        "🔥 {}/help • {} عضو",
        domain::catalog::SERVER_NAME_PLAIN,
        member_count
    );
    ctx.set_activity(Some(poise::serenity_prelude::ActivityData::custom(slide)));
}

/// Voice XP: ≥2 eligible humans in the same voice channel every 60 s.
async fn voice_xp_tick(ctx: &Context, state: &Arc<BotState>) {
    let guild = poise::serenity_prelude::GuildId::new(state.config.primary_guild().get());
    let Some(g) = ctx.cache.guild(guild) else {
        return;
    };
    let mut channels: std::collections::HashMap<u64, Vec<u64>> = std::collections::HashMap::new();
    for vs in g.voice_states.values() {
        if vs.mute || vs.self_mute || vs.deaf || vs.self_deaf || vs.channel_id.is_none() {
            continue;
        }
        let Some(member) = g.members.get(&vs.user_id) else {
            continue;
        };
        if member.user.bot {
            continue;
        }
        let Some(channel_id) = vs.channel_id else {
            continue;
        };
        channels
            .entry(channel_id.get())
            .or_default()
            .push(vs.user_id.get());
    }
    let month = domain::text::now_cairo().format("%Y-%m").to_string();
    let week = domain::text::now_cairo().format("%G-W%V").to_string();
    let periods = storage_sqlite::PeriodKeys { month, week };
    for (_, users) in channels {
        if users.len() < 2 {
            continue;
        }
        let amount = rand::Rng::random_range(
            &mut rand::rng(),
            domain::progression::XP_MIN..=domain::progression::XP_MAX,
        ) as i64;
        for user in &users {
            if !state.voice_xp_ready(guild.get(), *user) {
                continue;
            }
            let _ = storage_sqlite::xp_adjust(&state.db, guild.get(), *user, 0, amount, &periods);
        }
    }
}
