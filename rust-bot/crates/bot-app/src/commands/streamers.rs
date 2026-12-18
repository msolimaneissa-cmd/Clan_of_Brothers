//! streamers domain — `/streamer_add` `/streamer_remove` (L3), `/creator`,
//! `/creators`, `/streamer_audit` (L4), presence-based live detection and the
//! honest no-network watch tick.

// MIGRATION CONTRACT: source of truth `cogs/streamers.py` (+ the presence
// stage of bot.py `on_presence_update`). Platform metadata and colors mirror
// `config.py` (PLATFORM_META / PLATFORM_COLORS / LIVE_COOLDOWN_SECONDS).
// Documented deviations (v1): the network probe layer (YouTube/Twitch/Kick/
// TikTok/Facebook fetchers of `stream_watch_task`) is disabled — no new deps —
// so `stream_watch_tick` logs honestly and skips; live detection runs through
// the gateway `on_presence` hook which needs no network. Streamer hubs
// (categories/channels created by `/streamer-admin add`) are recorded in the
// `streamers` table; channel provisioning stays with the hosting `/update`
// flow, exactly as the Python bot resolves them at runtime.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use poise::serenity_prelude as serenity;
use rusqlite::OptionalExtension;

use crate::error::BotError;
use crate::helpers::{self, PoiseCtx};
use crate::state::BotState;

// ─────────────────────────── constants (config.py parity) ───────────────────────────

/// Platform metadata (`config.PLATFORM_META`): (key, emoji, display name).
const PLATFORM_META: [(&str, &str, &str); 5] = [
    ("youtube", "🔴", "YouTube"),
    ("kick", "🟢", "Kick"),
    ("tiktok", "⚫", "TikTok"),
    ("facebook", "🔵", "Facebook"),
    ("twitch", "🟣", "Twitch"),
];

/// Platform colors (`config.PLATFORM_COLORS`).
const PLATFORM_COLORS: [(&str, u32); 5] = [
    ("youtube", 0xFF0000),
    ("kick", 0x53FC18),
    ("tiktok", 0x111111),
    ("facebook", 0x1877F2),
    ("twitch", 0x9146FF),
];

/// Auto-detected live window recorded after an announcement (12 h parity).
const AUTO_LIVE_HOURS: f64 = 12.0;
/// Live announcement message TTL (F-18 parity, 600 s).
const LIVE_MSG_TTL: u64 = 600;

/// Allowed live-URL hosts per platform (`bot._LIVE_URL_DOMAINS`).
const LIVE_URL_DOMAINS: [(&str, &[&str]); 5] = [
    ("youtube", &["youtube.com", "youtu.be"]),
    ("twitch", &["twitch.tv"]),
    ("kick", &["kick.com"]),
    ("tiktok", &["tiktok.com"]),
    ("facebook", &["facebook.com", "fb.com", "fb.watch"]),
];

// ─────────────────────────── pure helpers (unit tested) ───────────────────────────

/// Platform of a streaming activity URL by hostname match (`_LIVE_URL_DOMAINS`).
pub fn platform_from_url(url: &str) -> Option<&'static str> {
    let host = host_of(url)?;
    LIVE_URL_DOMAINS.iter().find_map(|(platform, domains)| {
        domains
            .iter()
            .any(|d| host == *d || host.ends_with(&format!(".{d}")))
            .then_some(*platform)
    })
}

/// Lower-cased hostname of a URL without userinfo handling (parity scope).
fn host_of(url: &str) -> Option<String> {
    let rest = url.split_once("://").map(|(_, r)| r).unwrap_or(url);
    let host_part = rest.split(['/', '?', '#']).next()?;
    let host = host_part
        .rsplit('@')
        .next()?
        .split(':')
        .next()?
        .trim_end_matches('.')
        .to_lowercase();
    if host.is_empty() {
        None
    } else {
        Some(host)
    }
}

/// `_safe_live_url` parity: HTTPS on the platform's own hosts only, standard
/// port, no userinfo, path present.
pub fn safe_live_url(platform: &str, value: &str) -> Option<String> {
    let candidate = value.trim();
    if !LIVE_URL_DOMAINS.iter().any(|(p, _)| *p == platform) {
        return None;
    }
    if candidate.is_empty() || candidate.bytes().any(|b| b <= 0x20 || b == 0x7f) {
        return None;
    }
    let (scheme, rest) = candidate.split_once("://")?;
    if !scheme.eq_ignore_ascii_case("https") {
        return None;
    }
    let (authority, path) = match rest.split_once('/') {
        Some((a, p)) => (a, format!("/{p}")),
        None => (rest, String::new()),
    };
    // userinfo is rejected outright (Python `parsed.username is not None`).
    if authority.contains('@') {
        return None;
    }
    let host_authority = authority.to_lowercase();
    if host_authority.contains(':') {
        let (_, port) = host_authority.split_once(':')?;
        if port != "443" {
            return None;
        }
    }
    let host = host_authority.split(':').next()?;
    if host.is_empty() || path.is_empty() {
        return None;
    }
    let allowed = LIVE_URL_DOMAINS
        .iter()
        .find(|(p, _)| *p == platform)
        .map(|(_, d)| *d)?;
    if allowed
        .iter()
        .any(|d| host == *d || host.ends_with(&format!(".{d}")))
    {
        Some(candidate.to_string())
    } else {
        None
    }
}

/// Emoji/display lookups (`PLATFORM_META.get` parity); unknown platforms keep
/// their raw key as the display name (owned fallback) and the generic emoji.
pub fn platform_meta(platform: &str) -> (&'static str, String) {
    PLATFORM_META
        .iter()
        .find(|(p, _, _)| *p == platform)
        .map(|(_, e, n)| (*e, (*n).to_string()))
        .unwrap_or(("📡", platform.to_string()))
}

fn platform_color(platform: &str) -> u32 {
    PLATFORM_COLORS
        .iter()
        .find(|(p, _)| *p == platform)
        .map(|(_, c)| *c)
        .unwrap_or(0xFF0000)
}

/// Minimal parser for the `streamers.platforms` JSON object
/// (`{"youtube":"@x","twitch":"y"}`) — tolerates corrupt values.
pub fn platforms_from_json(raw: &str) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for segment in raw
        .trim()
        .trim_start_matches('{')
        .trim_end_matches('}')
        .split(',')
    {
        let Some((key, value)) = segment.split_once(':') else {
            continue;
        };
        let key = key.trim().trim_matches('"');
        let value = value.trim().trim_matches('"');
        if !key.is_empty() && !value.is_empty() && key.len() <= 32 && value.len() <= 300 {
            out.push((key.to_string(), value.to_string()));
        }
    }
    out
}

/// Audit counts for the read-only `/streamer_audit` snapshot (honest, no writes).
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct AuditCounts {
    pub creators: usize,
    pub active_channels: usize,
    pub category_unavailable: usize,
    pub channel_unavailable: usize,
    pub invalid_platforms: usize,
    pub invalid_channels: usize,
    pub duplicate_channels: usize,
    pub orphan_rows: usize,
    pub missing_expected: usize,
}

/// Computes the audit counts from raw table snapshots.
///
/// * `creators` — (user_id, category_id_opt) rows of the `streamers` table.
/// * `channels` — (user_id, platform, channel_id, active, category_id_opt)
///   rows of the `streamer_channels` table.
/// * `known_categories` / `known_channels` — the guild cache snapshots.
pub fn streamer_audit_counts(
    creators: &[(u64, Option<i64>)],
    channels: &[(u64, String, i64, i64, Option<i64>)],
    known_categories: &HashMap<u64, ()>,
    known_channels: &HashMap<u64, ()>,
) -> AuditCounts {
    let mut c = AuditCounts {
        creators: creators.len(),
        ..Default::default()
    };
    let mut seen_channels: HashMap<i64, usize> = HashMap::new();
    let creator_ids: Vec<u64> = creators.iter().map(|(uid, _)| *uid).collect();
    for (uid, category_id) in creators {
        if let Some(cid) = category_id {
            if *cid > 0 && !known_categories.contains_key(&(*cid as u64)) {
                c.category_unavailable += 1;
            }
        }
        let mine: Vec<&(u64, String, i64, i64, Option<i64>)> = channels
            .iter()
            .filter(|(owner, _, _, active, _)| owner == uid && *active == 1)
            .collect();
        if mine.is_empty() {
            c.missing_expected += 1;
        }
    }
    for (uid, platform, channel_id, active, category_id) in channels {
        if *active != 1 {
            continue;
        }
        c.active_channels += 1;
        if !PLATFORM_META
            .iter()
            .any(|(p, _, _)| *p == platform.as_str())
        {
            c.invalid_platforms += 1;
        }
        if *channel_id <= 0 {
            c.invalid_channels += 1;
            continue;
        }
        *seen_channels.entry(*channel_id).or_default() += 1;
        if !known_channels.contains_key(&(*channel_id as u64)) {
            c.channel_unavailable += 1;
        }
        if !creator_ids.contains(uid) {
            c.orphan_rows += 1;
        }
        let _ = category_id;
    }
    for (_, n) in seen_channels {
        if n > 1 {
            c.duplicate_channels += n - 1;
        }
    }
    c
}

// ─────────────────────────── storage helpers ───────────────────────────

/// Live channel id of a streamer/platform (`_streamer_channel_id` parity).
fn streamer_channel_id(
    state: &Arc<BotState>,
    gid: u64,
    uid: u64,
    platform: &str,
    kind: &str,
) -> Option<i64> {
    state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT channel_id FROM streamer_channels \
                 WHERE guild_id=?1 AND user_id=?2 AND platform=?3 AND kind=?4 AND active=1",
                rusqlite::params![gid as i64, uid as i64, platform, kind],
                |r| r.get(0),
            )
            .optional()?)
        })
        .unwrap_or(None)
}

/// Whether the member is a registered streamer (`_is_registered_streamer`).
fn is_registered_streamer(state: &Arc<BotState>, gid: u64, uid: u64) -> bool {
    state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT 1 FROM streamers WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![gid as i64, uid as i64],
                |r| r.get::<_, i64>(0),
            )
            .optional()?
            .is_some())
        })
        .unwrap_or(false)
}

/// Per-platform live state (`_streamer_platform_state` parity).
fn platform_state(
    state: &Arc<BotState>,
    gid: u64,
    uid: u64,
    platform: &str,
) -> (i64, i64, f64, Option<String>) {
    state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT is_live, auto_live, live_until, last_video_id \
                 FROM streamer_platform_state WHERE guild_id=?1 AND user_id=?2 AND platform=?3",
                rusqlite::params![gid as i64, uid as i64, platform],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()?)
        })
        .unwrap_or(None)
        .unwrap_or((0, 0, 0.0, None))
}

/// Recomputes the `streamers` summary row from the per-platform states
/// (`_refresh_streamer_live_summary` parity).
fn refresh_live_summary(state: &Arc<BotState>, gid: u64, uid: u64) {
    let _ = state.db.with_tx(|tx| {
        let rows: Vec<(String, i64, i64, f64, Option<String>)> = {
            let mut stmt = tx.prepare(
                "SELECT platform, is_live, auto_live, live_until, last_video_id \
                 FROM streamer_platform_state WHERE guild_id=?1 AND user_id=?2",
            )?;
            let rows = stmt
                .query_map(rusqlite::params![gid as i64, uid as i64], |r| {
                    Ok((
                        r.get(0)?,
                        r.get(1)?,
                        r.get(2)?,
                        r.get(3)?,
                        r.get(4)?,
                    ))
                })?
                .filter_map(|r| r.ok())
                .collect();
            rows
        };
        let order = |p: &str| PLATFORM_META.iter().position(|(k, _, _)| *k == p).unwrap_or(999);
        let mut live: Vec<&(String, i64, i64, f64, Option<String>)> =
            rows.iter().filter(|(_, is_live, _, _, _)| *is_live == 1).collect();
        live.sort_by_key(|(p, _, _, _, _)| order(p));
        let any_live = !live.is_empty();
        let any_auto = rows.iter().any(|(_, _, auto, _, _)| *auto == 1);
        let live_platform = live.first().map(|(p, _, _, _, _)| p.clone());
        let live_until = live.iter().map(|(_, _, _, u, _)| *u).fold(0.0f64, f64::max);
        let yt_last = rows.iter().find(|(p, _, _, _, _)| p == "youtube").and_then(|(_, _, _, _, v)| v.clone());
        tx.execute(
            "UPDATE streamers SET is_live=?1, auto_live=?2, live_platform=?3, live_until=?4, last_video_id=?5 \
             WHERE guild_id=?6 AND user_id=?7",
            rusqlite::params![
                i64::from(any_live),
                i64::from(any_auto),
                live_platform,
                live_until,
                yt_last,
                gid as i64,
                uid as i64
            ],
        )?;
        Ok(())
    });
}

// ─────────────────────────── slash commands ───────────────────────────

/// ➕ إنشاء سجل صانع محتوى (القنوات تُنشر من /update)
#[poise::command(slash_command, guild_only)]
async fn streamer_add(
    ctx: PoiseCtx<'_>,
    #[description = "صانع المحتوى"] member: serenity::Member,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    helpers::require_level(&ctx, &state, 3).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = member.user.id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let inserted = state
        .db
        .with_tx(|tx| {
            let changed = tx.execute(
                "INSERT OR IGNORE INTO streamers (guild_id, user_id, platforms) VALUES (?1,?2,'{}')",
                rusqlite::params![gid as i64, uid as i64],
            )?;
            Ok(changed > 0)
        })
        .map_err(helpers::storage_arabic)?;
    let text = if inserted {
        format!(
            "✅ تم تسجيل **{}** كصانع محتوى — المزامنة النهائية للقنوات تتم عبر `/update`.",
            domain::text::bidi_fix(member.display_name(), None)
        )
    } else {
        format!(
            "ℹ️ **{}** مسجّل بالفعل كصانع محتوى.",
            domain::text::bidi_fix(member.display_name(), None)
        )
    };
    helpers::reply_text(&ctx, text).await?;
    Ok(())
}

/// ➖ إزالة سجل صانع محتوى وقنواته المسجّلة
#[poise::command(slash_command, guild_only)]
async fn streamer_remove(
    ctx: PoiseCtx<'_>,
    #[description = "صانع المحتوى"] member: serenity::Member,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    helpers::require_level(&ctx, &state, 3).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = member.user.id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let removed = state
        .db
        .with_tx(|tx| {
            let channels = tx.execute(
                "DELETE FROM streamer_channels WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![gid as i64, uid as i64],
            )?;
            let state_rows = tx.execute(
                "DELETE FROM streamer_platform_state WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![gid as i64, uid as i64],
            )?;
            let streamer = tx.execute(
                "DELETE FROM streamers WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![gid as i64, uid as i64],
            )?;
            Ok(streamer > 0 || channels > 0 || state_rows > 0)
        })
        .map_err(helpers::storage_arabic)?;
    let text = if removed {
        format!(
            "✅ تمت إزالة سجل **{}** وقنواته المسجّلة.",
            domain::text::bidi_fix(member.display_name(), None)
        )
    } else {
        "ℹ️ لا يوجد سجل صانع محتوى لهذا العضو.".to_string()
    };
    helpers::reply_text(&ctx, text).await?;
    Ok(())
}

/// 🎛️ لوحة صانع المحتوى الخاصة — الحسابات والقنوات وحالة البث
#[poise::command(slash_command, guild_only)]
async fn creator(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = ctx.author().id.get();
    if !is_registered_streamer(&state, gid, uid) {
        return Err(BotError::arabic(
            "🔒 اللوحة متاحة لصنّاع المحتوى المعتمدين فقط. قدّم من تذكرة الستريمر أولًا.",
        ));
    }
    helpers::defer_ephemeral(&ctx).await?;
    let platforms_raw: String = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT platforms FROM streamers WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![gid as i64, uid as i64],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or_else(|| "{}".to_string()))
        })
        .map_err(helpers::storage_arabic)?;
    let mut lines: Vec<String> = Vec::new();
    for (platform, handle) in platforms_from_json(&platforms_raw) {
        if !PLATFORM_META
            .iter()
            .any(|(p, _, _)| *p == platform.as_str())
        {
            continue;
        }
        let (emoji, name) = platform_meta(&platform);
        let live_ch = streamer_channel_id(&state, gid, uid, &platform, "live");
        let video_ch = streamer_channel_id(&state, gid, uid, &platform, "videos");
        let (is_live, auto, until, last_video) = platform_state(&state, gid, uid, &platform);
        let mut line = format!("{emoji} **{name}** — `{handle}`");
        if let Some(ch) = live_ch {
            let tag = if is_live == 1 { "🔴" } else { "📡" };
            line.push_str(&format!("\n> {tag} بث: <#{ch}>"));
        }
        if let Some(ch) = video_ch {
            line.push_str(&format!(" • 🎞️ فيديوهات: <#{ch}>"));
        }
        if is_live == 1 {
            let source = if auto == 1 {
                "كشف تلقائي"
            } else {
                "إعلان يدوي"
            };
            line.push_str(&format!(
                "\n> مباشر الآن ({source}) — ينتهي الكولداون {}",
                domain::text::discord_ts(until as i64, "F")
            ));
        }
        if let Some(video) = last_video {
            line.push_str(&format!("\n> آخر فيديو مسجّل: `{video}`"));
        }
        lines.push(line);
    }
    let desc = if lines.is_empty() {
        "لا توجد منصات مربوطة بعد؛ استخدم أمر الربط من الإدارة عبر `/update`.".to_string()
    } else {
        lines.join("\n\n")
    };
    let embed = helpers::styled_embed("📺 لوحة قنواتك وحالة البث", 0x9B59B6)
        .description(domain::text::bidi_fit(&desc, 4096));
    let embed = helpers::embed_footer(
        embed,
        "🔒 هذه اللوحة خاصة بك؛ التنبيهات تُنشر في قناة الصانع والمنصة المناسبة فقط.",
    );
    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);
    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// 📺 قائمة قنوات صنّاع المحتوى حسب المنصة
#[poise::command(slash_command, guild_only)]
async fn creators(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let rows: Vec<u64> = state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare("SELECT user_id FROM streamers WHERE guild_id=?1")?;
            let rows = stmt
                .query_map(rusqlite::params![gid as i64], |r| {
                    r.get::<_, i64>(0).map(|v| v as u64)
                })?
                .filter_map(|r| r.ok())
                .collect();
            Ok(rows)
        })
        .map_err(helpers::storage_arabic)?;
    if rows.is_empty() {
        return Err(BotError::arabic("لا يوجد صنّاع محتوى معتمدون بعد."));
    }
    let mut lines: Vec<String> = Vec::new();
    for uid in rows {
        lines.push(format!("• <@{uid}>"));
        let channels: Vec<(String, String, i64)> = state
            .db
            .with_conn(|c| {
                let mut stmt = c.prepare(
                    "SELECT platform, kind, channel_id FROM streamer_channels \
                     WHERE guild_id=?1 AND user_id=?2 AND active=1",
                )?;
                let rows = stmt
                    .query_map(rusqlite::params![gid as i64, uid as i64], |r| {
                        Ok((r.get(0)?, r.get(1)?, r.get(2)?))
                    })?
                    .filter_map(|r| r.ok())
                    .collect();
                Ok(rows)
            })
            .unwrap_or_default();
        if channels.is_empty() {
            lines.push("  ↳ لا توجد منصة مرتبطة بعد.".to_string());
            continue;
        }
        for (platform, kind, channel_id) in channels {
            let (_, name) = platform_meta(&platform);
            let kind_name = if kind == "videos" {
                "فيديوهات"
            } else {
                "بث مباشر"
            };
            lines.push(format!("  ↳ **{name} / {kind_name}:** <#{channel_id}>"));
        }
    }
    let embed = helpers::styled_embed("📺 قنوات صنّاع المحتوى حسب المنصة", 0x9B59B6)
        .description(domain::text::bidi_fit(&lines.join("\n"), 4000));
    let embed = helpers::embed_footer(
        embed,
        "كل قناة تخص صانعًا ومنصة محددين؛ لا توجد قنوات عامة ثابتة للمنصات.",
    );
    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);
    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// 🔎 معاينة سجلات وقنوات الصنّاع دون تعديل
#[poise::command(slash_command, guild_only)]
async fn streamer_audit(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    helpers::require_level(&ctx, &state, 4).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let (creators, channels) = read_audit_snapshot(&state, gid).map_err(helpers::storage_arabic)?;
    // guild cache snapshots (known categories / text channels)
    let (known_categories, known_channels) = ctx
        .cache()
        .guild(guild_id)
        .map(|g| {
            let cats: HashMap<u64, ()> = g
                .channels
                .iter()
                .filter(|(_, ch)| ch.kind == serenity::ChannelType::Category)
                .map(|(id, _)| (id.get(), ()))
                .collect();
            let chans: HashMap<u64, ()> = g
                .channels
                .iter()
                .filter(|(_, ch)| ch.kind == serenity::ChannelType::Text)
                .map(|(id, _)| (id.get(), ()))
                .collect();
            (cats, chans)
        })
        .unwrap_or_default();
    let counts = streamer_audit_counts(&creators, &channels, &known_categories, &known_channels);
    let text = format!(
        "📺 **معاينة السجلات والكاش فقط**\n\
         صنّاع: {creators}، قنوات نشطة مسجلة: {active}.\n\
         أقسام غير ظاهرة: {cat_un}، قنوات غير ظاهرة: {ch_un}.\n\
         بيانات منصات غير صالحة: {inv_p}، سجلات قنوات غير صالحة: {inv_c}، مراجع قنوات متكررة: {dup}، سجلات بلا صانع في العينة: {orph}.\n\
         صنّاع بلا قناة نشطة في العينة: {miss}.\n\
         عدم الظهور في الكاش لا يثبت الحذف؛ لم نفحص صلاحيات أو نعدل شيئًا.",
        creators = counts.creators,
        active = counts.active_channels,
        cat_un = counts.category_unavailable,
        ch_un = counts.channel_unavailable,
        inv_p = counts.invalid_platforms,
        inv_c = counts.invalid_channels,
        dup = counts.duplicate_channels,
        orph = counts.orphan_rows,
        miss = counts.missing_expected,
    );
    helpers::reply_text(&ctx, text).await?;
    Ok(())
}

/// Full read-only snapshot for the audit (creators + active channel rows).
type AuditSnapshot = (
    Vec<(u64, Option<i64>)>,
    Vec<(u64, String, i64, i64, Option<i64>)>,
);

fn read_audit_snapshot(
    state: &Arc<BotState>,
    gid: u64,
) -> Result<AuditSnapshot, storage_sqlite::StorageError> {
    state.db.with_conn(|c| {
        let mut creators_stmt =
            c.prepare("SELECT user_id, category_id FROM streamers WHERE guild_id=?1")?;
        let creators: Vec<(u64, Option<i64>)> = creators_stmt
            .query_map(rusqlite::params![gid as i64], |r| {
                Ok((r.get::<_, i64>(0)? as u64, r.get::<_, Option<i64>>(1)?))
            })?
            .filter_map(|r| r.ok())
            .collect();
        let mut channels_stmt = c.prepare(
            "SELECT user_id, platform, channel_id, active, category_id \
             FROM streamer_channels WHERE guild_id=?1",
        )?;
        let channels: Vec<(u64, String, i64, i64, Option<i64>)> = channels_stmt
            .query_map(rusqlite::params![gid as i64], |r| {
                Ok((
                    r.get::<_, i64>(0)? as u64,
                    r.get(1)?,
                    r.get(2)?,
                    r.get(3)?,
                    r.get(4)?,
                ))
            })?
            .filter_map(|r| r.ok())
            .collect();
        Ok((creators, channels))
    })
}

/// Registered slash commands of this domain.
pub fn commands() -> Vec<poise::Command<Arc<BotState>, BotError>> {
    vec![
        streamer_add(),
        streamer_remove(),
        creator(),
        creators(),
        streamer_audit(),
    ]
}

// ─────────────────────────── presence hook (auto live detection) ───────────────────────────

/// Presence-based live detection: streaming activity on a registered platform
/// announces into that streamer's own live channel (4 h cooldown, 12 h state).
pub async fn on_presence(
    ctx: &serenity::all::Context,
    state: &Arc<BotState>,
    _old: Option<&serenity::all::Presence>,
    new: &serenity::all::Presence,
) -> Result<(), BotError> {
    if new.user.bot.unwrap_or(false) {
        return Ok(());
    }
    let Some(guild_id) = new.guild_id else {
        return Ok(());
    };
    let gid = guild_id.get();
    let uid = new.user.id.get();
    let Some(activity) = new
        .activities
        .iter()
        .find(|a| a.kind == serenity::ActivityType::Streaming)
    else {
        return Ok(());
    };
    let raw_url = activity
        .url
        .as_ref()
        .map(|u| u.as_str().to_string())
        .unwrap_or_default();
    let Some(platform) = platform_from_url(&raw_url) else {
        return Ok(());
    };
    if !is_registered_streamer(state, gid, uid) {
        return Ok(());
    }
    let Some(ch_id) = streamer_channel_id(state, gid, uid, platform, "live") else {
        return Ok(());
    };
    let (is_live, _auto, _until, _last) = platform_state(state, gid, uid, platform);
    if is_live == 1 {
        return Ok(());
    }
    if !state.live_announce_ready(uid, platform) {
        return Ok(());
    }
    // Resolve the channel and the member display name out of the cache first.
    let Some(member) = guild_id
        .to_guild_cached(&ctx.cache)
        .and_then(|g| g.members.get(&serenity::UserId::new(uid)).cloned())
    else {
        return Ok(());
    };
    let (_, p_name) = platform_meta(platform);
    let sname = domain::text::safe_external_text(member.display_name(), 32, true);
    let stream_title: String = activity.name.clone();
    let safe_title = domain::text::safe_external_text(&stream_title, 200, true);
    let headline = if safe_title.is_empty() {
        format!("{sname} دخل لايف على {p_name}!")
    } else {
        safe_title
    };
    let safe_url = safe_live_url(platform, &raw_url);
    let mut desc = format!("### 🎬 **{}**", domain::text::bidi_fix(&headline, None));
    if let Some(url) = &safe_url {
        desc.push_str(&format!(
            "\n> ▶️ [**اضغط هنا لمشاهدة البث على {p_name}**]({url})"
        ));
    }
    desc.push_str(&format!("\n-# ✦ بث مباشر على {p_name} • رصد تلقائي"));
    let color = platform_color(platform);
    let embed = helpers::styled_embed(
        &format!("{} مباشر الآن — {p_name}", platform_meta(platform).0),
        color,
    )
    .description(domain::text::bidi_fit(&desc, 4096));
    let embed = helpers::embed_footer(
        embed,
        &format!("✦ بث {p_name} ｜ {}", domain::catalog::SERVER_NAME),
    );
    let mut message = serenity::CreateMessage::new().embed(embed);
    if let Some(url) = &safe_url {
        message = message.components(vec![serenity::CreateActionRow::Buttons(vec![
            serenity::CreateButton::new_link(url.clone()).label(format!("▶️ شاهد على {p_name}")),
        ])]);
    }
    let channel = serenity::ChannelId::new(ch_id as u64);
    match channel.send_message(&ctx.http, message).await {
        Ok(sent) => {
            let http = ctx.http.clone();
            tokio::spawn(async move {
                tokio::time::sleep(Duration::from_secs(LIVE_MSG_TTL)).await;
                let _ = channel.delete_message(&http, sent.id).await;
            });
        }
        Err(e) => {
            tracing::warn!("live announcement send failed for {gid}/{uid}/{platform}: {e}");
            return Ok(());
        }
    }
    // Persist the live window (is_live + auto flag) and refresh the summary row.
    let until = crate::util::now_secs() + AUTO_LIVE_HOURS * 3600.0;
    let _ = state.db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO streamer_platform_state (guild_id, user_id, platform, is_live, auto_live, live_until) \
             VALUES (?1,?2,?3,1,1,?4) \
             ON CONFLICT(guild_id, user_id, platform) DO UPDATE SET \
             is_live=1, auto_live=1, live_until=excluded.live_until",
            rusqlite::params![gid as i64, uid as i64, platform, until],
        )?;
        Ok(())
    });
    refresh_live_summary(state, gid, uid);
    Ok(())
}

/// Stream watch tick — the v1 port has no network layer, so this is an honest
/// no-op with a heartbeat (NO new dependencies; parity documented).
pub async fn stream_watch_tick(_ctx: &serenity::all::Context, _state: &Arc<BotState>) {
    // Debug-level: a per-minute INFO line kept the production console busy
    // forever, which made the hosting platform's deploy verification think
    // the runtime "did not become ready" and kept recording failed deploys
    // for perfectly healthy boots. /health reads this task's liveness from
    // state.task_heartbeats, which `tasks::spawn` stamps every tick — the
    // console line is redundant for monitoring.
    tracing::debug!(
        "stream_watch_tick: network probe layer disabled in v1 — registered streamers \
         announce manually via /creator or automatically via presence detection; no HTTP probes attempted"
    );
}

// ─────────────────────────── tests ───────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn platform_detection_matches_python_domains() {
        assert_eq!(
            platform_from_url("https://www.youtube.com/watch?v=x"),
            Some("youtube")
        );
        assert_eq!(platform_from_url("https://youtu.be/abc"), Some("youtube"));
        assert_eq!(platform_from_url("https://twitch.tv/sam"), Some("twitch"));
        assert_eq!(platform_from_url("https://kick.com/sam"), Some("kick"));
        assert_eq!(
            platform_from_url("https://tiktok.com/@sam/live"),
            Some("tiktok")
        );
        assert_eq!(platform_from_url("https://fb.watch/x"), Some("facebook"));
        assert_eq!(platform_from_url("https://example.com/x"), None);
        assert_eq!(platform_from_url(""), None);
        // subdomain passthrough like Python's endswith('.' + domain)
        assert_eq!(
            platform_from_url("https://gaming.youtube.com/live"),
            Some("youtube")
        );
    }

    #[test]
    fn safe_live_url_rejects_non_platform_and_bad_scheme() {
        assert!(safe_live_url("youtube", "https://www.youtube.com/watch?v=1").is_some());
        assert!(safe_live_url("youtube", "http://youtube.com/live").is_none());
        assert!(safe_live_url("twitch", "https://evil.com/twitch").is_none());
        assert!(safe_live_url("twitch", "https://user:pass@twitch.tv/x").is_none());
        assert!(safe_live_url("kick", "https://kick.com:8080/x").is_none());
        assert!(
            safe_live_url("kick", "https://kick.com").is_none(),
            "path required"
        );
        assert!(safe_live_url("unknown", "https://unknown.com/x").is_none());
        assert!(safe_live_url("youtube", "").is_none());
    }

    #[test]
    fn platforms_json_roundtrip_tolerates_garbage() {
        let parsed = platforms_from_json(r#"{"youtube":"@sam","twitch":"sam_tv"}"#);
        assert_eq!(parsed.len(), 2);
        assert_eq!(parsed[0], ("youtube".to_string(), "@sam".to_string()));
        assert!(platforms_from_json("{}").is_empty());
        assert!(platforms_from_json("not-json").is_empty());
        assert!(platforms_from_json("").is_empty());
    }

    #[test]
    fn platform_meta_lookup_is_verbatim() {
        assert_eq!(platform_meta("youtube"), ("🔴", "YouTube".to_string()));
        assert_eq!(platform_meta("kick"), ("🟢", "Kick".to_string()));
        assert_eq!(platform_meta("tiktok"), ("⚫", "TikTok".to_string()));
        assert_eq!(platform_meta("facebook"), ("🔵", "Facebook".to_string()));
        assert_eq!(platform_meta("twitch"), ("🟣", "Twitch".to_string()));
        assert_eq!(platform_color("twitch"), 0x9146FF);
        assert_eq!(platform_color("kick"), 0x53FC18);
    }

    #[test]
    fn audit_counts_match_snapshot_semantics() {
        let creators = vec![(1u64, Some(10i64)), (2, None)];
        let channels = vec![
            (1u64, "youtube".to_string(), 100, 1, Some(10)),
            (1, "bogus".to_string(), 101, 1, Some(10)),
            (2, "twitch".to_string(), 100, 1, None),
            (3, "twitch".to_string(), 102, 1, None),
        ];
        let mut cats = HashMap::new();
        cats.insert(10u64, ());
        let mut chans = HashMap::new();
        chans.insert(100u64, ());
        chans.insert(101u64, ());
        let c = streamer_audit_counts(&creators, &channels, &cats, &chans);
        assert_eq!(c.creators, 2);
        assert_eq!(c.active_channels, 4);
        assert_eq!(c.invalid_platforms, 1);
        assert_eq!(c.duplicate_channels, 1, "channel 100 referenced twice");
        assert_eq!(c.orphan_rows, 1, "user 3 not in streamers snapshot");
        assert_eq!(c.channel_unavailable, 1, "102 missing from the guild cache");
        assert_eq!(c.category_unavailable, 0);
        assert_eq!(c.missing_expected, 0);
    }
}
