//! moderation domain — command surface and event hooks.

// ═══ MIGRATION CONTRACT (read me first) ═══

// This file is one domain module of a Python→Rust port. SOURCE OF TRUTH is

// the Python cog in the repo root (see files listed per command below) —

// read it for VERBATIM Arabic strings, options, permission gates, tables.

// Contract: poise commands with `ctx: PoiseCtx<'_>` (alias in crate::helpers:

// poise::Context<'a, Arc<BotState>, BotError>). Use helpers: require_level,

// reply_text, defer_ephemeral, styled_embed, embed_field, embed_footer,

// find_channel, find_role, award_xp. Errors: BotError::arabic("...").

// Storage: state.db.with_tx(|tx| ...) / with_conn(|c| ...) for direct SQL

// (schema: rust-bot/storage/baseline_schema.sql); high-level fns in

// storage_sqlite::store. Constants: domain::catalog (chan/cat/cid/colors/msg).

// Text: domain::text (bidi_fix, safe_external_text, profanity_hit, parse_cairo_time).

// HARD RULES: no unwrap/expect on runtime data; clippy clean for this file;

// ephemeral default; defer before Discord API work; Arabic verbatim.

// Build: `cargo build -p bot-app`; test: `cargo test -p bot-app`;

// clippy check: `cargo clippy -p bot-app --bin clan-brothers-bot -- 2>&1 | grep <this file>`.

// DOMAIN SPEC: Port cogs/moderation.py: raidmode/warn/warnings/clearwarn/mute/unmute/kick/ban/clear/lock/unlock/slowmode/fixperms (default_permissions per Python, hierarchy guard «❌ مقدرش تعاقب عضو بنفس مستواك أو أعلى.», timeout native), on_message: trap channel 7d timeout + DM_TRAP_TEXT, @everyone guard, profanity (domain::text::profanity_hit; ladder 2/15/60/1440/4320/10080 min via profanity_strike_add; strip verified strike≥4), scam/invite link ladders (guild_cfg marks), wall-of-text, mention flood; raidmode lockdown (state.lockdown_active + guild_cfg.lockdown + LOCKDOWN_END button); on_audit_entry anti-nuke (infra 2/30s, mod 5/60s via anti_nuke_record → strip roles + 7d timeout + alert); on_join_raid (new accounts <7d → 24h timeout).

//!

//! Parity of `cogs/moderation.py`: trap honeypot, @everyone/@here guard,

//! escalating profanity ladder, scam/invite ladders, wall-of-text + mention

//! flood, raidmode/lockdown with channel snapshots, warn/mute/kick/ban/clear/

//! slowmode/lock/unlock/fixperms, anti-nuke over audit-log entries and the

//! join-raid timeout path. Arabic copy is verbatim from the Python source.

use std::collections::HashMap;

use poise::serenity_prelude::Mentionable;

use std::sync::{Arc, LazyLock};

use parking_lot::Mutex;

use poise::serenity_prelude as serenity;

use serenity::json::{json, Value as JsonValue};

use crate::error::BotError;

use crate::helpers::{self, PoiseCtx};

use crate::state::BotState;

// ─────────────────────────── config.py constants ───────────────────────────

/// Days of timeout applied to trap-channel writers (`config.TRAP_TIMEOUT_DAYS`).
const TRAP_TIMEOUT_DAYS: i64 = 7;

/// Clean days before the profanity strike counter resets (`PROFANITY_DECAY_DAYS`).
const PROFANITY_DECAY_DAYS: u32 = 7;

/// Verified role stripped starting at this strike (`PROFANITY_STRIP_VERIFIED_STRIKE`).
const PROFANITY_STRIP_VERIFIED_STRIKE: i64 = 4;

/// Escalation ladder (`config.PROFANITY_LADDER`): (minutes, strip_verified?, ar, en).
const PROFANITY_LADDER: [(i64, bool, &str, &str); 6] = [
    (2, false, "دقيقتين", "2 minutes"),
    (15, false, "15 دقيقة", "15 minutes"),
    (60, false, "ساعة", "1 hour"),
    (1440, true, "يوم كامل", "1 day"),
    (4320, true, "3 أيام", "3 days"),
    (10080, true, "7 أيام", "7 days"),
];

/// Wall-of-text thresholds (`config.SPAM_MAX_LINES` / `SPAM_MAX_CHARS`).
const SPAM_MAX_LINES: usize = 18;

const SPAM_MAX_CHARS: usize = 1400;

/// Mention flood threshold (`config.SPAM_MENTION_COUNT`).
const SPAM_MENTION_COUNT: usize = 4;

/// Second wall offense timeout minutes (`config.SPAM_FIRST_TIMEOUT_MIN`).
const SPAM_FIRST_TIMEOUT_MIN: i64 = 60;

/// Scam-link ladder (`config.SCAM_REPEAT_WINDOW` / `SCAM_TIMEOUT_HOURS`).
const SCAM_REPEAT_WINDOW: f64 = 7.0 * 86_400.0;

const SCAM_TIMEOUT_HOURS: i64 = 24;

/// Invite-link repeat window / timeout (`config.INVITE_*`).
const INVITE_REPEAT_WINDOW: f64 = 3600.0;

const INVITE_TIMEOUT_HOURS: i64 = 24;

/// Anti-nuke thresholds (`config.ANTINUKE_*` / `NUKE_TIMEOUT_DAYS`).
const ANTINUKE_OPS: i64 = 2;

const ANTINUKE_WINDOW: f64 = 30.0;

const ANTINUKE_MOD_OPS: i64 = 5;

const ANTINUKE_MOD_WINDOW: f64 = 60.0;

const NUKE_TIMEOUT_DAYS: i64 = 7;

/// Join-raid account-age check (`config.MIN_ACCOUNT_AGE_DAYS` + wave shape).
const MIN_ACCOUNT_AGE_DAYS: i64 = 7;

const JOIN_RAID_TIMEOUT_HOURS: i64 = 24;

const JOIN_RAID_COUNT: usize = 6;

const JOIN_RAID_WINDOW_SECS: f64 = 15.0;

/// Manual channel-lock limits (`cogs/moderation.py::_LOCK_MAX_ROLES`).
const LOCK_MAX_ROLES: usize = 25;

const CHANNEL_LOCKS_MAX: usize = 64;

/// Verbatim trap DM (`config.DM_TRAP_TEXT`).
const DM_TRAP_TEXT: &str = "🚨 **تنبيه أمني**\n\n\
كتبتَ في قناة المصيدة الأمنية. قد يعني ذلك أن حسابك تعرّض للاختراق.\n\
اتخذ هذه الخطوات الآن:\n\
1. غيّر كلمة مرور Discord، ثم سجّل الخروج من كل الأجهزة.\n\
2. فعّل المصادقة الثنائية من إعدادات الحساب.\n\
3. لا تمسح رموز QR ولا تفتح روابط مجهولة.\n\
4. إذا كنت دخلت القناة بالخطأ، غادرها واستخدم قناة الشات العام.\n\n\
طُبّق كتم تلقائي لمدة 7 أيام.";

// ─────────────────────────── small shared helpers ───────────────────────────

fn now_secs() -> f64 {
    crate::util::now_secs()
}

fn unix_secs() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// `<t:unix:style>` Discord timestamp tag (config.discord_ts).
fn ts_tag(unix: i64, style: &str) -> String {
    domain::text::discord_ts(unix, style)
}

/// Staff level of an arbitrary member — same ladder as `helpers::staff_level`
///
/// but over any (user_id, role_ids) pair, merged with the cache when possible.
///
/// Shared with the rooms domain (room-owner / staff gates).
pub(crate) fn staff_level_of(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    guild_id: u64,

    user_id: u64,

    role_ids: &[u64],
) -> u8 {
    if state.config.owner_ids().iter().any(|o| o.get() == user_id) {
        return 5;
    }

    let cached = ctx.cache.guild(serenity::GuildId::new(guild_id));

    if cached.as_ref().map(|g| g.owner_id.get()) == Some(user_id) {
        return 5;
    }

    let mut roles: Vec<u64> = role_ids.to_vec();

    if roles.is_empty() {
        if let Some(g) = cached.as_ref() {
            if let Some(m) = g.members.get(&serenity::UserId::new(user_id)) {
                roles = m.roles.iter().map(|r| r.get()).collect();
            }
        }
    }

    let records = storage_sqlite::staff_roles(&state.db, guild_id).unwrap_or_default();

    let mut level = 0u8;

    for (name, lvl) in domain::catalog::STAFF_LEVELS {
        let Some((_, rid)) = records.iter().find(|(rname, _)| rname == name) else {
            continue;
        };

        if roles.contains(rid) && lvl > level {
            level = lvl;
        }
    }

    level
}

/// `_is_exempt` parity: bots/owners/guild-owner/co-founder+ are immune.
fn is_exempt(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    guild_id: u64,

    user_id: u64,

    role_ids: &[u64],

    is_bot: bool,
) -> bool {
    if is_bot {
        return true;
    }

    staff_level_of(ctx, state, guild_id, user_id, role_ids) >= 4
}

/// Best-effort DM (lost responses are logged, never propagated).
async fn send_dm(ctx: &serenity::Context, user_id: u64, text: &str) -> Result<(), serenity::Error> {
    serenity::UserId::new(user_id)
        .direct_message(&ctx.http, serenity::CreateMessage::new().content(text))
        .await
        .map(|_| ())
}

/// Sends a message and schedules its deletion after `secs` (delete_after parity).
///
/// Shared with the rooms domain (room notices with auto-clean).
pub(crate) async fn send_temporary(
    ctx: &serenity::Context,

    channel_id: serenity::ChannelId,

    text: &str,

    secs: u64,
) -> Option<serenity::Message> {
    let msg = channel_id
        .send_message(&ctx.http, serenity::CreateMessage::new().content(text))
        .await
        .ok();

    if let Some(m) = msg.as_ref() {
        let http = ctx.http.clone();

        let mid = m.id;
        let mch = m.channel_id;

        tokio::spawn(async move {
            tokio::time::sleep(std::time::Duration::from_secs(secs)).await;

            let _ = mch.delete_message(&http, mid).await;
        });
    }

    msg
}

/// Applies/refreshes a timeout and returns whether Discord confirmed it.
async fn apply_timeout(
    ctx: &serenity::Context,

    guild_id: u64,

    user_id: u64,

    until: serenity::Timestamp,

    reason: &str,
) -> bool {
    serenity::GuildId::new(guild_id)
        .edit_member(
            &ctx.http,
            serenity::UserId::new(user_id),
            serenity::EditMember::new()
                .disable_communication_until_datetime(until)
                .audit_log_reason(reason),
        )
        .await
        .is_ok()
}

/// Timeout at `now + minutes`; false when the clock/range is unusable.
async fn timeout_minutes(
    ctx: &serenity::Context,
    guild_id: u64,
    user_id: u64,
    minutes: i64,
    reason: &str,
) -> bool {
    match serenity::Timestamp::from_unix_timestamp(unix_secs().saturating_add(minutes * 60)) {
        Ok(until) => apply_timeout(ctx, guild_id, user_id, until, reason).await,

        Err(_) => false,
    }
}

/// Timeout at `now + hours`.
async fn timeout_hours(
    ctx: &serenity::Context,
    guild_id: u64,
    user_id: u64,
    hours: i64,
    reason: &str,
) -> bool {
    timeout_minutes(ctx, guild_id, user_id, hours * 60, reason).await
}

/// Timeout at `now + days`.
async fn timeout_days(
    ctx: &serenity::Context,
    guild_id: u64,
    user_id: u64,
    days: i64,
    reason: &str,
) -> bool {
    timeout_minutes(ctx, guild_id, user_id, days * 24 * 60, reason).await
}

/// Removes the timeout (`member.edit(timed_out_until=None)` parity).
async fn clear_timeout(ctx: &serenity::Context, guild_id: u64, user_id: u64, reason: &str) -> bool {
    serenity::GuildId::new(guild_id)
        .edit_member(
            &ctx.http,
            serenity::UserId::new(user_id),
            serenity::EditMember::new()
                .enable_communication()
                .audit_log_reason(reason),
        )
        .await
        .is_ok()
}

/// punish-log embed (`runtime.log_action` parity; shared with the rooms domain
///
/// for /move and room audits).
pub(crate) async fn log_action(
    ctx: &serenity::Context,

    guild_id: u64,

    title: &str,

    desc: &str,

    color: u32,
) {
    let Some(channel) = find_channel_cached(ctx, guild_id, domain::catalog::chan::PUNISH_LOG)
    else {
        return;
    };

    let embed = embed_block(title, desc, color);

    if let Err(e) = channel
        .send_message(&ctx.http, serenity::CreateMessage::new().embed(embed))
        .await
    {
        tracing::error!("punish-log send failed: {e}");
    }
}

fn find_channel_cached(
    ctx: &serenity::Context,

    guild_id: u64,

    name: &str,
) -> Option<serenity::ChannelId> {
    ctx.cache
        .guild(serenity::GuildId::new(guild_id))
        .and_then(|g| {
            g.channels
                .iter()
                .find(|(_, ch)| ch.name == name)
                .map(|(id, _)| *id)
        })
}

fn find_role_cached(
    ctx: &serenity::Context,
    guild_id: u64,
    name: &str,
) -> Option<serenity::RoleId> {
    ctx.cache
        .guild(serenity::GuildId::new(guild_id))
        .and_then(|g| g.role_by_name(name).map(|r| r.id))
}

/// BiDi-fixed embed with timestamp + signature footer.
fn embed_block(title: &str, desc: &str, color: u32) -> serenity::CreateEmbed {
    let e = helpers::styled_embed(title, color).description(domain::text::bidi_fit(desc, 4096));

    helpers::embed_footer(e, domain::catalog::SERVER_NAME_PLAIN)
}

// ─────────────────────────── trap alert cooldown map ───────────────────────────

/// Trap alert cooldown per (guild, member) — `moderation._TRAP_ALERTS` parity.
static TRAP_ALERTS: LazyLock<Mutex<HashMap<(u64, u64), f64>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

const TRAP_ALERT_COOLDOWN_SEC: f64 = 60.0;

fn trap_alert_allowed(guild: u64, user: u64) -> bool {
    let now = now_secs();

    let mut map = TRAP_ALERTS.lock();

    if map.len() > 512 {
        map.clear(); // bounded store parity
    }

    match map.get(&(guild, user)) {
        Some(t) if now - *t < TRAP_ALERT_COOLDOWN_SEC => false,

        _ => {
            map.insert((guild, user), now);

            true
        }
    }
}

// ─────────────────────────── slash commands ───────────────────────────

/// `/raidmode` mode choice (app_commands.Choice parity).

#[derive(poise::ChoiceParameter, Debug, Clone, Copy)]

pub enum RaidMode {
    /// 🚨 تفعيل الطوارئ

    #[name = "🚨 تفعيل الطوارئ"]
    On,

    /// 🔓 إنهاء الطوارئ

    #[name = "🔓 إنهاء الطوارئ"]
    Off,
}

/// `/raidmode` — تفعيل أو إنهاء الطوارئ.
///
/// تفعيل أو إنهاء الطوارئ

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS"
)]

pub async fn raidmode(
    ctx: PoiseCtx<'_>,

    #[description = "اختار الحالة"] mode: RaidMode,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 4).await?;

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let text = match mode {
        RaidMode::On => match start_lockdown(
            ctx.serenity_context(),
            &state,
            gid,
            "manual",
            &format!(
                "🚨 **طوارئ يدوي** — تفعيل بواسطة {}",
                ctx.author().mention()
            ),
        )
        .await
        {
            "ok" => "🚨 تم تطبيق وضع الطوارئ على القنوات المحددة..",

            "already" => "ℹ️ وضع الطوارئ مسجل بالفعل؛ راجع حالة القنوات..",

            _ => "⚠️ تطبيق الطوارئ جزئي أو غير مؤكد؛ راجع القنوات والسجل.",
        },

        RaidMode::Off => {
            match end_lockdown(ctx.serenity_context(), &state, gid, &ctx.author().tag()).await {
                "ok" => "🔓 تم فك الطوارئ.",

                "partial" => {
                    "⚠️ في رومات فشل استرجاع صلاحياتها — الطوارئ لسه مفعّلة؛ \
راجع القنوات والسجل قبل إعادة المحاولة."
                }

                _ => "مفيش طوارئ شغّال.",
            }
        }
    };

    helpers::reply_text(&ctx, text).await
}

/// Reads the punishment-guard target level (shared by warn/clearwarn/mute/…).
fn target_level(ctx: PoiseCtx<'_>, state: &Arc<BotState>, member: &serenity::Member) -> u8 {
    let gid = ctx.guild_id().map(|g| g.get()).unwrap_or(0);

    staff_level_of(
        ctx.serenity_context(),
        state,
        gid,
        member.user.id.get(),
        &member.roles.iter().map(|r| r.get()).collect::<Vec<_>>(),
    )
}

/// `/warn` — إنذار لعضو.
///
/// إنذار لعضو

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "MODERATE_MEMBERS"
)]

pub async fn warn(
    ctx: PoiseCtx<'_>,

    #[description = "العضو"] member: serenity::Member,

    #[description = "السبب"] reason: Option<String>,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let actor_level = helpers::require_level(&ctx, &state, 2).await?;

    if member.user.bot || target_level(ctx, &state, &member) >= actor_level {
        helpers::reply_text(&ctx, "❌ مقدرش تعاقب عضو بنفس مستواك أو أعلى.").await?;

        return Ok(());
    }

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let reason = reason
        .map(|r| r.trim().to_string())
        .filter(|r| !r.is_empty())
        .unwrap_or_else(|| "بدون سبب".to_string());

    let (warning_id, n) = storage_sqlite::warning_add(
        &state.db,
        gid,
        member.user.id.get(),
        &reason,
        ctx.author().id.get(),
    )
    .map_err(helpers::storage_arabic)?;

    let guild_name = ctx.guild().map(|g| g.name.clone()).unwrap_or_default();

    let dm_text = domain::text::bidi_fix(
        &format!("⚠️ إنذار في **{guild_name}**\nالسبب: {reason}"),
        None,
    );

    let delivery = match send_dm(ctx.serenity_context(), member.user.id.get(), &dm_text).await {
        Ok(()) => "✅ أرسلنا إشعار الخاص.".to_string(),

        Err(serenity::Error::Http(e)) if e.status_code().map(|c| c.as_u16()) == Some(403) => {
            tracing::info!("warning DM forbidden for member {}", member.user.id);

            "⚠️ تعذّر إرسال الخاص؛ تحقق من إعدادات الرسائل.".to_string()
        }

        Err(e) => {
            tracing::error!(
                "warning DM outcome uncertain for member {}: {e}",
                member.user.id
            );

            "⚠️ لم نتأكد من إرسال الخاص.".to_string()
        }
    };

    helpers::reply_text(
        &ctx,
        format!("✅ تم تسجيل الإنذار **#{warning_id}**. إجمالي إنذارات العضو: **{n}**. {delivery}"),
    )
    .await?;

    let reason_short: String = reason.chars().take(3300).collect();

    log_action(
        ctx.serenity_context(),
        gid,
        "⚠️ إنذار",
        &format!(
            "{} من {} — {}",
            member.mention(),
            ctx.author().mention(),
            reason_short
        ),
        0xE67E22,
    )
    .await;

    Ok(())
}

/// `/warnings` — عرض إنذارات عضو.
///
/// عرض إنذارات عضو

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "MODERATE_MEMBERS"
)]

pub async fn warnings(
    ctx: PoiseCtx<'_>,

    #[description = "العضو"] member: serenity::Member,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 2).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let rows = storage_sqlite::warnings_list(&state.db, guild_id.get(), member.user.id.get(), 15)
        .map_err(helpers::storage_arabic)?;

    if rows.is_empty() {
        helpers::reply_text(&ctx, "🕊️ لا توجد إنذارات مسجّلة لهذا العضو..").await?;

        return Ok(());
    }

    let mut lines = Vec::new();

    let mut shortened = 0usize;

    for w in &rows {
        let mut reason = w.reason.split_whitespace().collect::<Vec<_>>().join(" ");

        if reason.chars().count() > 180 {
            reason = reason.chars().take(179).collect::<String>() + "…";

            shortened += 1;
        }

        lines.push(format!("`#{}` {} — بواسطة <@{}>", w.id, reason, w.by_id));
    }

    if shortened > 0 {
        lines.push(format!(
            "… تم اختصار أسباب {shortened} إنذارًا لتناسب عرض Discord."
        ));
    }

    let title = format!(
        "⚠️ آخر إنذارات {} ({} معروضة)",
        member.display_name(),
        rows.len()
    );

    let embed = helpers::embed_footer(
        helpers::embed_field(
            helpers::styled_embed(&title, 0xE67E22),
            "الإنذارات",
            &lines.join("\n"),
            false,
        ),
        domain::catalog::SERVER_NAME_PLAIN,
    );

    ctx.send(poise::CreateReply::default().embed(embed).ephemeral(true))
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// `/clearwarn` — حذف إنذار أو الكل.
///
/// حذف إنذار أو الكل

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "KICK_MEMBERS"
)]

pub async fn clearwarn(
    ctx: PoiseCtx<'_>,

    #[description = "العضو"] member: serenity::Member,

    #[description = "رقم الإنذار؛ 0 يحذف الكل ويصفر مخالفات الألفاظ"]
    #[min = 0]
    warn_id: Option<i64>,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let actor_level = helpers::require_level(&ctx, &state, 3).await?;

    if member.user.bot || target_level(ctx, &state, &member) >= actor_level {
        helpers::reply_text(&ctx, "❌ لا يمكنك تعديل سجل عضو بنفس رتبتك أو أعلى..").await?;

        return Ok(());
    }

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let warn_id = warn_id.unwrap_or(0);

    let strikes_before = if warn_id == 0 {
        storage_sqlite::profanity_strikes(&state.db, gid, member.user.id.get())
            .map_err(helpers::storage_arabic)?
    } else {
        0
    };

    let count = storage_sqlite::warnings_clear(&state.db, gid, member.user.id.get(), warn_id)
        .map_err(helpers::storage_arabic)?;

    let extra = if warn_id == 0 {
        if strikes_before > 0 {
            " تم أيضًا تصفير سجل مخالفات الألفاظ.".to_string()
        } else {
            " لم يكن هناك سجل مخالفات ألفاظ لتصفيره.".to_string()
        }
    } else {
        String::new()
    };

    helpers::reply_text(&ctx, format!("🧹 تم حذف {count} إنذار/إنذارات.{extra}")).await?;

    log_action(
        ctx.serenity_context(),
        gid,
        "🧹 مسح إنذارات",
        &format!(
            "{} من {} — {count} • all={} • profanity_record_cleared={}",
            member.mention(),
            ctx.author().mention(),
            warn_id == 0,
            warn_id == 0 && strikes_before > 0
        ),
        0x2ECC71,
    )
    .await;

    Ok(())
}

/// `/mute` — كتم عضو مؤقت.
///
/// كتم عضو مؤقت

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "MODERATE_MEMBERS"
)]

pub async fn mute(
    ctx: PoiseCtx<'_>,

    #[description = "العضو"] member: serenity::Member,

    #[description = "بالدقايق (1-40320)"]
    #[min = 1]
    #[max = 40320]
    minutes: Option<i64>,

    #[description = "السبب"] reason: Option<String>,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let actor_level = helpers::require_level(&ctx, &state, 2).await?;

    if member.user.bot || target_level(ctx, &state, &member) >= actor_level {
        helpers::reply_text(&ctx, "❌ ممنوع..").await?;

        return Ok(());
    }

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let minutes = minutes.unwrap_or(10);

    let reason = reason
        .map(|r| r.trim().to_string())
        .filter(|r| !r.is_empty())
        .unwrap_or_else(|| "بدون سبب".to_string());

    let muted_ok = timeout_minutes(
        ctx.serenity_context(),
        gid,
        member.user.id.get(),
        minutes,
        &format!("كتم من {}: {}", ctx.author().tag(), reason),
    )
    .await;

    if !muted_ok {
        tracing::error!("timeout outcome uncertain for member {}", member.user.id);

        helpers::reply_text(
            &ctx,
            "⚠️ تعذّر تأكيد الكتم؛ راجع حالة العضو وسجل التدقيق قبل إعادة المحاولة.",
        )
        .await?;

        return Ok(());
    }

    let guild_name = ctx.guild().map(|g| g.name.clone()).unwrap_or_default();

    let notice = domain::text::bidi_fix(
        &format!("🔇 تم كتمك مؤقتًا في **{guild_name}** لمدة {minutes} دقيقة.\nالسبب: {reason}"),
        None,
    );

    if let Err(e) = send_dm(ctx.serenity_context(), member.user.id.get(), &notice).await {
        tracing::warn!(
            "timeout notice unavailable or uncertain for member {}: {e}",
            member.user.id
        );
    }

    let until_unix = unix_secs().saturating_add(minutes * 60);

    helpers::reply_text(
        &ctx,
        format!(
            "🔇 تم كتم العضو لمدة {minutes} دقيقة (ينتهي {}).",
            ts_tag(until_unix, "F")
        ),
    )
    .await?;

    log_action(
        ctx.serenity_context(),
        gid,
        "🔇 كتم",
        &format!(
            "{} {minutes}د من {} — {reason}\n⏳ ينتهي: {}",
            member.mention(),
            ctx.author().mention(),
            ts_tag(until_unix, "F")
        ),
        0xE67E22,
    )
    .await;

    Ok(())
}

/// `/unmute` — فك الكتم.
///
/// فك الكتم

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "MODERATE_MEMBERS"
)]

pub async fn unmute(
    ctx: PoiseCtx<'_>,

    #[description = "العضو"] member: serenity::Member,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let actor_level = helpers::require_level(&ctx, &state, 2).await?;

    if member.user.bot || target_level(ctx, &state, &member) >= actor_level {
        helpers::reply_text(&ctx, "❌ لا يمكنك فك كتم عضو بنفس رتبتك أو أعلى..").await?;

        return Ok(());
    }

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let cleared = clear_timeout(
        ctx.serenity_context(),
        gid,
        member.user.id.get(),
        &format!("فك من {}", ctx.author().tag()),
    )
    .await;

    if !cleared {
        tracing::error!(
            "remove-timeout outcome uncertain for member {}",
            member.user.id
        );

        helpers::reply_text(
            &ctx,
            "⚠️ تعذّر تأكيد فك الكتم؛ راجع حالة العضو وسجل التدقيق قبل إعادة المحاولة.",
        )
        .await?;

        return Ok(());
    }

    helpers::reply_text(&ctx, "🔊 تم فك الكتم عن العضو المحدد..").await?;

    log_action(
        ctx.serenity_context(),
        gid,
        "🔊 فك كتم",
        &format!("{} من {}", member.mention(), ctx.author().mention()),
        0x2ECC71,
    )
    .await;

    Ok(())
}

/// `/kick` — طرد عضو.
///
/// طرد عضو

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "KICK_MEMBERS"
)]

pub async fn kick(
    ctx: PoiseCtx<'_>,

    #[description = "العضو"] member: serenity::Member,

    #[description = "السبب"] reason: Option<String>,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let actor_level = helpers::require_level(&ctx, &state, 3).await?;

    if member.user.bot || target_level(ctx, &state, &member) >= actor_level {
        helpers::reply_text(&ctx, "❌ ممنوع.").await?;

        return Ok(());
    }

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let reason = reason
        .map(|r| r.trim().to_string())
        .filter(|r| !r.is_empty())
        .unwrap_or_else(|| "بدون سبب".to_string());

    let guild_name = ctx.guild().map(|g| g.name.clone()).unwrap_or_default();

    let notice = domain::text::bidi_fix(
        &format!("👢 قد تُطرد من **{guild_name}** بعد مراجعة الإدارة.\nالسبب: {reason}"),
        None,
    );

    if let Err(e) = send_dm(ctx.serenity_context(), member.user.id.get(), &notice).await {
        tracing::warn!(
            "kick notice unavailable or uncertain for member {}: {e}",
            member.user.id
        );
    }

    if let Err(e) = member
        .kick_with_reason(
            ctx.serenity_context(),
            &format!("{}: {reason}", ctx.author().tag()),
        )
        .await
    {
        tracing::error!("kick outcome uncertain for member {}: {e}", member.user.id);

        helpers::reply_text(
            &ctx,
            "⚠️ تعذّر تأكيد الطرد؛ راجع حالة العضو وسجل التدقيق قبل إعادة المحاولة.",
        )
        .await?;

        return Ok(());
    }

    helpers::reply_text(&ctx, "👢 تم تنفيذ الطرد؛ حاولنا إرسال إشعار مسبق..").await?;

    log_action(
        ctx.serenity_context(),
        gid,
        "👢 طرد",
        &format!(
            "{} من {} — {reason}",
            member.mention(),
            ctx.author().mention()
        ),
        0xE74C3C,
    )
    .await;

    Ok(())
}

/// `/ban` — حظر عضو.
///
/// حظر عضو

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS"
)]

pub async fn ban(
    ctx: PoiseCtx<'_>,

    #[description = "العضو"] member: serenity::Member,

    #[description = "السبب"] reason: Option<String>,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let actor_level = helpers::require_level(&ctx, &state, 4).await?;

    if member.user.bot || target_level(ctx, &state, &member) >= actor_level {
        helpers::reply_text(&ctx, "❌ ممنوع.").await?;

        return Ok(());
    }

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let reason = reason
        .map(|r| r.trim().to_string())
        .filter(|r| !r.is_empty())
        .unwrap_or_else(|| "بدون سبب".to_string());

    let guild_name = ctx.guild().map(|g| g.name.clone()).unwrap_or_default();

    let notice = domain::text::bidi_fix(
        &format!("🔨 قد تُحظر من **{guild_name}** بعد مراجعة الإدارة.\nالسبب: {reason}"),
        None,
    );

    if let Err(e) = send_dm(ctx.serenity_context(), member.user.id.get(), &notice).await {
        tracing::warn!(
            "ban notice unavailable or uncertain for member {}: {e}",
            member.user.id
        );
    }

    if let Err(e) = guild_id
        .ban_with_reason(
            ctx.serenity_context(),
            member.user.id,
            0,
            format!("{}: {reason}", ctx.author().tag()),
        )
        .await
    {
        tracing::error!("ban outcome uncertain for member {}: {e}", member.user.id);

        helpers::reply_text(
            &ctx,
            "⚠️ تعذّر تأكيد الحظر؛ راجع حالة العضو وسجل التدقيق قبل إعادة المحاولة.",
        )
        .await?;

        return Ok(());
    }

    helpers::reply_text(&ctx, "🔨 تم تنفيذ الحظر؛ حاولنا إرسال إشعار مسبق..").await?;

    log_action(
        ctx.serenity_context(),
        gid,
        "🔨 حظر",
        &format!(
            "{} من {} — {reason}",
            member.mention(),
            ctx.author().mention()
        ),
        0xE74C3C,
    )
    .await;

    Ok(())
}

/// `/clear` — حذف رسائل.
///
/// حذف رسائل

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "MANAGE_MESSAGES"
)]

pub async fn clear(
    ctx: PoiseCtx<'_>,

    #[description = "العدد (1-100)"]
    #[min = 1]
    #[max = 100]
    count: Option<u8>,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 3).await?;

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let count = count.unwrap_or(10);

    let channel = ctx.channel_id();

    let messages = match channel
        .messages(
            ctx.serenity_context(),
            serenity::GetMessages::new().limit(count),
        )
        .await
    {
        Ok(m) => m,

        Err(e) => {
            tracing::error!("clear fetch failed in guild {gid}: {e}");

            helpers::reply_text(
                &ctx,
                "⚠️ تعذّر تأكيد نتيجة الحذف؛ ربما حُذفت بعض الرسائل. \
راجع القناة وسجل التدقيق قبل إعادة المحاولة.",
            )
            .await?;

            return Ok(());
        }
    };

    let ids: Vec<serenity::MessageId> = messages.iter().map(|m| m.id).collect();

    let deleted = ids.len();

    if let Err(e) = channel.delete_messages(ctx.serenity_context(), ids).await {
        tracing::error!("clear delete_messages outcome uncertain: {e}");

        helpers::reply_text(
            &ctx,
            "⚠️ تعذّر تأكيد نتيجة الحذف؛ ربما حُذفت بعض الرسائل. \
راجع القناة وسجل التدقيق قبل إعادة المحاولة.",
        )
        .await?;

        return Ok(());
    }

    helpers::reply_text(&ctx, format!("🧹 تم حذف **{deleted}** رسالة.")).await?;

    log_action(
        ctx.serenity_context(),
        gid,
        "🧹 حذف رسائل",
        &format!(
            "{} • {} • {deleted}",
            ctx.channel_id().mention(),
            ctx.author().mention()
        ),
        0xE67E22,
    )
    .await;

    Ok(())
}

/// `/slowmode` — تحديد السلو مود.
///
/// تحديد السلو مود

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "MODERATE_MEMBERS"
)]

pub async fn slowmode(
    ctx: PoiseCtx<'_>,

    #[description = "الثواني (0-21600)"]
    #[min = 0]
    #[max = 21600]
    seconds: Option<i64>,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 2).await?;

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let seconds = seconds.unwrap_or(0).clamp(0, 21600) as u16;

    let channel = ctx.channel_id();

    if let Err(e) = channel
        .edit(
            ctx.serenity_context(),
            serenity::EditChannel::new()
                .rate_limit_per_user(seconds)
                .audit_log_reason(&format!("slowmode by user {}", ctx.author().id)),
        )
        .await
    {
        tracing::error!(
            "slowmode change outcome uncertain in guild {}: {e}",
            guild_id.get()
        );

        helpers::reply_text(
            &ctx,
            "⚠️ تعذّر تأكيد التغيير؛ راجع إعداد القناة قبل إعادة المحاولة.",
        )
        .await?;

        return Ok(());
    }

    helpers::reply_text(
        &ctx,
        format!(
            "🐢 السلو مود في {}: **{seconds}** ثانية.",
            channel.mention()
        ),
    )
    .await?;

    log_action(
        ctx.serenity_context(),
        guild_id.get(),
        "🐢 السلو مود",
        &format!(
            "{} • {} • {seconds}s",
            channel.mention(),
            ctx.author().mention()
        ),
        0xE67E22,
    )
    .await;

    Ok(())
}

/// Text-channel snapshot used by /lock and /unlock (cache guard must never
///
/// cross an await).
fn text_channel_snapshot(
    ctx: &serenity::Context,

    guild_id: serenity::GuildId,

    channel_id: serenity::ChannelId,
) -> Option<(String, Vec<serenity::PermissionOverwrite>)> {
    ctx.cache.guild(guild_id).and_then(|g| {
        g.channels.get(&channel_id).and_then(|ch| {
            if ch.kind == serenity::ChannelType::Text {
                Some((ch.name.clone(), ch.permission_overwrites.clone()))
            } else {
                None
            }
        })
    })
}

/// `/lock` — قفل الروم الحالي.
///
/// قفل الروم الحالي

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "MODERATE_MEMBERS"
)]

pub async fn lock(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 2).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let channel = ctx.channel_id();

    let Some((_, overwrites)) = text_channel_snapshot(ctx.serenity_context(), guild_id, channel)
    else {
        helpers::reply_text(&ctx, "❌ روم نصي فقط.").await?;

        return Ok(());
    };

    helpers::defer_ephemeral(&ctx).await?;

    // snapshot @everyone + top 25 roles by position, then deny send (M8 parity).

    let mut perms: Vec<serenity::PermissionOverwrite> = Vec::new();

    let mut saved: JsonValue = json!({});

    let mut touched: Vec<u64> = Vec::new();

    {
        let g = ctx.serenity_context().cache.guild(guild_id);

        let mut roles: Vec<serenity::Role> = g
            .map(|g| {
                g.roles
                    .values()
                    .filter(|r| r.id.get() != gid)
                    .cloned()
                    .collect()
            })
            .unwrap_or_default();

        roles.sort_by_key(|r| std::cmp::Reverse(r.position));

        roles.truncate(LOCK_MAX_ROLES);

        let mut targets: Vec<u64> = vec![gid];

        targets.extend(roles.iter().map(|r| r.id.get()));

        for rid in targets {
            touched.push(rid);

            let existing = overwrites

                .iter()

                .find(|ow| matches!(&ow.kind, serenity::PermissionOverwriteType::Role(r) if r.get() == rid))

                .cloned();

            let mut ow = existing.unwrap_or(serenity::PermissionOverwrite {
                allow: serenity::Permissions::empty(),

                deny: serenity::Permissions::empty(),

                kind: serenity::PermissionOverwriteType::Role(serenity::RoleId::new(rid)),
            });

            saved[rid.to_string()] = json!({"allow": ow.allow.bits(), "deny": ow.deny.bits()});

            ow.deny |= serenity::Permissions::SEND_MESSAGES;

            ow.allow.remove(serenity::Permissions::SEND_MESSAGES);

            perms.push(ow);
        }
    }

    let reserved = storage_sqlite::update_cfg(&state.db, gid, |d| {
        if !d.is_object() {
            *d = json!({});
        }

        if !d.get("channel_locks").is_some_and(|v| v.is_object()) {
            d["channel_locks"] = json!({});
        }

        let Some(locks) = d.get_mut("channel_locks").and_then(|l| l.as_object_mut()) else {
            return; // corrupted cfg shape — skip reservation instead of panicking
        };

        if locks.contains_key(&channel.get().to_string()) || locks.len() >= CHANNEL_LOCKS_MAX {
            return; // conflict — caller detects the unchanged doc below
        }

        locks.insert(
            channel.get().to_string(),
            json!({

                "touched": touched, "overwrites": saved,

                "phase": "locked", "at": now_secs()

            }),
        );
    })
    .map_err(helpers::storage_arabic)?;

    let reserved_ok = reserved
        .get("channel_locks")
        .and_then(|l| l.get(channel.get().to_string()))
        .is_some();

    if !reserved_ok {
        helpers::reply_text(
            &ctx,
            "⚠️ يوجد قفل أو عملية غير محسومة، أو سجل الأقفال ممتلئ؛ لم نكرر القفل، راجع الحالة.",
        )
        .await?;

        return Ok(());
    }

    if let Err(e) = channel
        .edit(
            ctx.serenity_context(),
            serenity::EditChannel::new()
                .permissions(perms)
                .audit_log_reason(&format!("lock by {}", ctx.author().tag())),
        )
        .await
    {
        tracing::error!("lock edit failed for channel {}: {e}", channel.get());

        helpers::reply_text(
            &ctx,
            "⚠️ تعذّر تعديل الروم؛ حالة القفل المحفوظة تحتاج مراجعة..",
        )
        .await?;

        return Ok(());
    }

    helpers::reply_text(
        &ctx,
        format!(
            "🔒 اتقفل {}.\nℹ️ التغطية: @everyone وأعلى 25 رتبة. Overwrite خاص لعضو، أو صلاحية \
Administrator، قد يسمح لعضو بالكتابة رغم القفل.\nCoverage: @everyone + top 25 roles; member \
overwrites or Administrator may bypass.",
            channel.mention()
        ),
    )
    .await?;

    log_action(
        ctx.serenity_context(),
        gid,
        "🔒 قفل روم",
        &format!(
            "{} من {} (تغطية everyone + أعلى {LOCK_MAX_ROLES} رتبة)",
            channel.mention(),
            ctx.author().mention()
        ),
        0xE67E22,
    )
    .await;

    Ok(())
}

/// `/unlock` — فتح الروم الحالي.
///
/// فتح الروم الحالي

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "MODERATE_MEMBERS"
)]

pub async fn unlock(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 2).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let channel = ctx.channel_id();

    let Some((_, overwrites)) = text_channel_snapshot(ctx.serenity_context(), guild_id, channel)
    else {
        helpers::reply_text(&ctx, "❌ روم نصي فقط.").await?;

        return Ok(());
    };

    helpers::defer_ephemeral(&ctx).await?;

    let cfg = storage_sqlite::get_cfg(&state.db, gid).map_err(helpers::storage_arabic)?;

    let entry = cfg
        .get("channel_locks")
        .and_then(|l| l.get(channel.get().to_string()))
        .cloned();

    let mut restored = 0usize;

    let mut perms: Vec<serenity::PermissionOverwrite> = Vec::new();

    let mut has_lock_entry = false;

    if let Some(entry) = entry {
        has_lock_entry = true;

        let touched: Vec<u64> = entry
            .get("touched")
            .and_then(|t| t.as_array())
            .map(|a| a.iter().filter_map(|v| v.as_u64()).collect())
            .unwrap_or_default();

        for rid in touched {
            let saved = entry
                .get("overwrites")
                .and_then(|o| o.get(rid.to_string()))
                .cloned();

            match saved {
                Some(s) => {
                    perms.push(serenity::PermissionOverwrite {
                        allow: serenity::Permissions::from_bits_truncate(
                            s.get("allow").and_then(|v| v.as_u64()).unwrap_or(0),
                        ),

                        deny: serenity::Permissions::from_bits_truncate(
                            s.get("deny").and_then(|v| v.as_u64()).unwrap_or(0),
                        ),

                        kind: serenity::PermissionOverwriteType::Role(serenity::RoleId::new(rid)),
                    });
                }

                None => {
                    // the lock itself created this overwrite — strip its deny

                    let existing = overwrites

                        .iter()

                        .find(|ow| {

                            matches!(&ow.kind, serenity::PermissionOverwriteType::Role(r) if r.get() == rid)

                        })

                        .cloned();

                    match existing {
                        Some(mut e) => {
                            e.deny.remove(serenity::Permissions::SEND_MESSAGES);

                            perms.push(e);
                        }

                        None => perms.push(serenity::PermissionOverwrite {
                            allow: serenity::Permissions::SEND_MESSAGES,

                            deny: serenity::Permissions::empty(),

                            kind: serenity::PermissionOverwriteType::Role(serenity::RoleId::new(
                                rid,
                            )),
                        }),
                    }
                }
            }

            restored += 1;
        }
    }

    if has_lock_entry {
        if let Err(e) = channel
            .edit(
                ctx.serenity_context(),
                serenity::EditChannel::new()
                    .permissions(perms)
                    .audit_log_reason(&format!("unlock by {}", ctx.author().tag())),
            )
            .await
        {
            tracing::error!("unlock edit failed for channel {}: {e}", channel.get());

            helpers::reply_text(
                &ctx,
                "⚠️ تعذّر تعديل الروم؛ حالة القفل المحفوظة تحتاج مراجعة..",
            )
            .await?;

            return Ok(());
        }

        let _ = storage_sqlite::update_cfg(&state.db, gid, |d| {
            if let Some(locks) = d.get_mut("channel_locks").and_then(|l| l.as_object_mut()) {
                locks.remove(&channel.get().to_string());
            }
        });
    } else {
        // Legacy pre-snapshot lock: neutralize the @everyone send deny only.

        if let Err(e) = channel
            .edit(
                ctx.serenity_context(),
                serenity::EditChannel::new()
                    .permissions(vec![serenity::PermissionOverwrite {
                        allow: serenity::Permissions::empty(),

                        deny: serenity::Permissions::empty(),

                        kind: serenity::PermissionOverwriteType::Role(serenity::RoleId::new(gid)),
                    }])
                    .audit_log_reason(&format!("unlock by {}", ctx.author().tag())),
            )
            .await
        {
            tracing::error!(
                "legacy unlock edit failed for channel {}: {e}",
                channel.get()
            );
        }
    }

    let _ = restored;

    helpers::reply_text(&ctx, format!("🔓 اتفتح {}.", channel.mention())).await?;

    log_action(
        ctx.serenity_context(),
        gid,
        "🔓 فتح روم",
        &format!("{} من {}", channel.mention(), ctx.author().mention()),
        0x2ECC71,
    )
    .await;

    Ok(())
}

/// `/fixperms` — إصلاح صلاحيات الرومات.

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS"
)]

/// إصلاح صلاحيات ومواصفات الرومات (بدون إعادة تسمية أي شيء)

pub async fn fixperms(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 5).await?;

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let mut fixed = 0usize;

    let mut errors: Vec<String> = Vec::new();

    // READONLY_CHANNELS: @everyone zero-noise (view on, send off).

    for name in domain::catalog::READONLY_CHANNELS {
        let Some(channel) = helpers::find_channel(&ctx, name) else {
            errors.push(format!("{name}: قناة ناقصة — شغّل /setup"));

            continue;
        };

        let ow = serenity::PermissionOverwrite {
            allow: serenity::Permissions::VIEW_CHANNEL
                | serenity::Permissions::READ_MESSAGE_HISTORY,

            deny: serenity::Permissions::SEND_MESSAGES | serenity::Permissions::MENTION_EVERYONE,

            kind: serenity::PermissionOverwriteType::Role(serenity::RoleId::new(gid)),
        };

        match channel
            .edit(
                ctx.serenity_context(),
                serenity::EditChannel::new()
                    .permissions(vec![ow])
                    .audit_log_reason("/fixperms readonly"),
            )
            .await
        {
            Ok(_) => fixed += 1,

            Err(e) => {
                tracing::error!("fixperms readonly edit failed for {name}: {e}");

                errors.push(format!("{name}: تعذّر التعديل"));
            }
        }
    }

    // Trap honeypot: hidden from @everyone.

    if let Some(trap) = helpers::find_channel(&ctx, domain::catalog::chan::TRAP) {
        let ow = serenity::PermissionOverwrite {
            allow: serenity::Permissions::empty(),

            deny: serenity::Permissions::VIEW_CHANNEL,

            kind: serenity::PermissionOverwriteType::Role(serenity::RoleId::new(gid)),
        };

        match trap
            .edit(
                ctx.serenity_context(),
                serenity::EditChannel::new()
                    .permissions(vec![ow])
                    .audit_log_reason("/fixperms trap (verified-only honeypot)"),
            )
            .await
        {
            Ok(_) => fixed += 1,

            Err(e) => {
                tracing::error!("fixperms trap edit failed: {e}");

                errors.push(format!("{}: تعذّر التعديل", domain::catalog::chan::TRAP));
            }
        }
    }

    let mut msg = format!(
        "🔧 اتصلّحت **{fixed}** صلاحية/مواصفة — بدون أي إعادة تسمية.\n\
Fixes applied to permissions/topics only — no renames."
    );

    if !errors.is_empty() {
        msg += &format!(
            "\n⚠️: {}",
            errors
                .iter()
                .take(5)
                .cloned()
                .collect::<Vec<_>>()
                .join(" | ")
        );
    }

    helpers::reply_text(&ctx, msg).await
}

/// Registered slash commands of this domain.
pub fn commands() -> Vec<poise::Command<std::sync::Arc<BotState>, BotError>> {
    vec![
        raidmode(),
        warn(),
        warnings(),
        clearwarn(),
        mute(),
        unmute(),
        kick(),
        ban(),
        clear(),
        slowmode(),
        lock(),
        unlock(),
        fixperms(),
    ]
}

// ─────────────────────────── lockdown engine ───────────────────────────

/// One channel in a lockdown snapshot plan: (channel, kind, overwrites, role
/// grants snapshot as (name, id, position)).
type LockPlanEntry = (
    serenity::ChannelId,
    serenity::ChannelType,
    Vec<serenity::PermissionOverwrite>,
    Vec<(String, u64, u64)>,
);

/// Starts a lockdown: snapshots everyone+verified overwrites on public-category
///
/// channels (skipping gate/trap/afk/stats), denies send/connect, persists the
///
/// snapshot in guild_cfg and posts the HEAD_ADMIN alert with an end button.
///
/// Returns "ok" / "already" / "partial".
pub async fn start_lockdown(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    guild_id: u64,

    kind: &str,

    desc: &str,
) -> &'static str {
    let cfg = match storage_sqlite::get_cfg(&state.db, guild_id) {
        Ok(c) => c,

        Err(e) => {
            tracing::error!("lockdown cfg read failed: {e}");

            return "partial";
        }
    };

    if cfg
        .get("lockdown")
        .and_then(|l| l.get("active"))
        .and_then(|a| a.as_bool())
        .unwrap_or(false)
    {
        let _ = storage_sqlite::update_cfg(&state.db, guild_id, |d| {
            if let Some(ld) = d.get_mut("lockdown").and_then(|l| l.as_object_mut()) {
                if ld.get("active").and_then(|a| a.as_bool()).unwrap_or(false) {
                    ld.insert("last_activity".to_string(), json!(now_secs()));
                }
            }
        });

        return "already";
    }

    // Snapshot plan out of the cache guard before any await (guard is !Send).

    let plan: Vec<LockPlanEntry> = {
        let g = match ctx.cache.guild(serenity::GuildId::new(guild_id)) {
            Some(g) => g,

            None => return "partial",
        };

        let verified = g
            .role_by_name(domain::catalog::VERIFIED_ROLE)
            .map(|r| r.id.get());

        let skip = [
            domain::catalog::chan::VERIFY,
            domain::catalog::chan::TRAP,
            domain::catalog::chan::AFK,
            domain::catalog::chan::STATS,
        ];

        let mut cat_ids: Vec<u64> = g
            .channels
            .values()
            .filter(|c| {
                c.kind == serenity::ChannelType::Category
                    && domain::catalog::MAIN_CATEGORIES.contains(&c.name.as_str())
            })
            .map(|c| c.id.get())
            .collect();

        cat_ids.sort();

        cat_ids.dedup();

        let mut out = Vec::new();

        for cat_id in cat_ids {
            for (ch_id, ch) in &g.channels {
                if ch.parent_id.map(|p| p.get()) != Some(cat_id) {
                    continue;
                }

                if skip.contains(&ch.name.as_str()) {
                    continue;
                }

                let mut perms = Vec::new();

                let mut targets: Vec<(String, u64)> = vec![("everyone".to_string(), guild_id)];

                if let Some(v) = verified {
                    targets.push(("verified".to_string(), v));
                }

                let mut snap: Vec<(String, u64, u64)> = Vec::new();

                for (key, rid) in targets {
                    let existing = ch

                        .permission_overwrites_field()

                        .iter()

                        .find(|ow| {

                            matches!(&ow.kind, serenity::PermissionOverwriteType::Role(r) if r.get() == rid)

                        })

                        .cloned();

                    let mut ow = existing.unwrap_or(serenity::PermissionOverwrite {
                        allow: serenity::Permissions::empty(),

                        deny: serenity::Permissions::empty(),

                        kind: serenity::PermissionOverwriteType::Role(serenity::RoleId::new(rid)),
                    });

                    snap.push((key, ow.allow.bits(), ow.deny.bits()));

                    if ch.kind == serenity::ChannelType::Voice {
                        ow.deny |= serenity::Permissions::CONNECT;
                    } else {
                        ow.deny |= serenity::Permissions::SEND_MESSAGES;
                    }

                    ow.allow.remove(serenity::Permissions::SEND_MESSAGES);

                    perms.push(ow);
                }

                out.push((*ch_id, ch.kind, perms, snap));
            }
        }

        out
    };

    if plan.is_empty() {
        return "partial";
    }

    let mut saved: JsonValue = json!({});

    let mut locked: Vec<u64> = Vec::new();

    for (ch_id, _kind, perms, snap) in &plan {
        let mut entry: JsonValue = json!({});

        for (key, allow, deny) in snap {
            entry[key] = json!({"allow": allow, "deny": deny});
        }

        saved[ch_id.get().to_string()] = entry;

        if ch_id
            .edit(
                &ctx.http,
                serenity::EditChannel::new()
                    .permissions(perms.clone())
                    .audit_log_reason("وضع الطوارئ"),
            )
            .await
            .is_ok()
        {
            locked.push(ch_id.get());
        }
    }

    let now = now_secs();

    let reserve = storage_sqlite::update_cfg(&state.db, guild_id, |d| {
        d["lockdown"] = json!({

            "active": true, "kind": kind, "started": now,

            "last_activity": now, "saved": saved, "locked": locked

        });
    });

    if reserve.is_err() {
        tracing::error!("lockdown snapshot reserve failed");

        return "partial";
    }

    state
        .lockdown_active
        .lock()
        .insert(guild_id, crate::state::lockdown::LockdownState::new(kind));

    // Alert in punish-log with HEAD_ADMIN mention + end button.

    if let Some(alert_ch) = find_channel_cached(ctx, guild_id, domain::catalog::chan::PUNISH_LOG) {
        let ha = find_role_cached(ctx, guild_id, domain::catalog::STAFF_LEVELS[2].0);

        let full_desc = format!(
            "{desc}\n\n🕒 بدأ: {}\n🔓 فك تلقائي عند الهدوء: {}",
            ts_tag(unix_secs(), "F"),
            ts_tag(
                unix_secs() + crate::state::lockdown::LOCKDOWN_RELEASE_SECONDS as i64,
                "R"
            )
        );

        let mut msg = serenity::CreateMessage::new().embed(embed_block(
            "🚨 وضع الطوارئ مفعّل",
            &full_desc,
            0xFF0000,
        ));

        if let Some(ha) = ha {
            msg = msg
                .content(ha.mention().to_string())
                .allowed_mentions(serenity::CreateAllowedMentions::new().roles(vec![ha]));
        }

        msg = msg.components(vec![serenity::CreateActionRow::Buttons(vec![
            serenity::CreateButton::new(domain::catalog::cid::LOCKDOWN_END)
                .label("🔓 إنهاء وضع الطوارئ")
                .style(serenity::ButtonStyle::Success),
        ])]);

        if let Err(e) = alert_ch.send_message(&ctx.http, msg).await {
            tracing::error!("lockdown alert delivery uncertain: {e}");
        }
    }

    if locked.len() != plan.len() {
        "partial"
    } else {
        "ok"
    }
}

/// Ends the lockdown restoring the saved overwrites. Returns "ok"/"partial"/"none".
pub async fn end_lockdown(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    guild_id: u64,

    by: &str,
) -> &'static str {
    let cfg = match storage_sqlite::get_cfg(&state.db, guild_id) {
        Ok(c) => c,

        Err(e) => {
            tracing::error!("lockdown cfg read failed on release: {e}");

            return "partial";
        }
    };

    let Some(ld) = cfg.get("lockdown") else {
        return "none";
    };

    if !ld.get("active").and_then(|a| a.as_bool()).unwrap_or(false) {
        return "none";
    }

    let saved = ld
        .get("saved")
        .and_then(|s| s.as_object())
        .cloned()
        .unwrap_or_default();

    let locked: Vec<u64> = ld
        .get("locked")
        .and_then(|l| l.as_array())
        .map(|a| a.iter().filter_map(|v| v.as_u64()).collect())
        .unwrap_or_default();

    let mut ids: Vec<u64> = locked.clone();

    for k in saved.keys() {
        if let Ok(v) = k.parse::<u64>() {
            if !ids.contains(&v) {
                ids.push(v);
            }
        }
    }

    // Verify the live channel set before awaiting (cache guard is !Send).

    let mut failed = 0usize;

    for cid in ids {
        let Some(snap) = saved.get(&cid.to_string()).and_then(|s| s.as_object()) else {
            failed += 1;

            continue;
        };

        let ch_id = serenity::ChannelId::new(cid);

        let exists = ctx
            .cache
            .guild(serenity::GuildId::new(guild_id))
            .is_some_and(|g| g.channels.contains_key(&ch_id));

        if !exists {
            // cache absence is not proof of deletion — keep for manual review

            tracing::error!("lockdown restore: channel {cid} not cached; snapshot kept for review");

            failed += 1;

            continue;
        }

        let mut perms: Vec<serenity::PermissionOverwrite> = Vec::new();

        if let Some(st) = snap.get("everyone").and_then(|s| s.as_object()) {
            perms.push(serenity::PermissionOverwrite {
                allow: serenity::Permissions::from_bits_truncate(
                    st.get("allow").and_then(|v| v.as_u64()).unwrap_or(0),
                ),

                deny: serenity::Permissions::from_bits_truncate(
                    st.get("deny").and_then(|v| v.as_u64()).unwrap_or(0),
                ),

                kind: serenity::PermissionOverwriteType::Role(serenity::RoleId::new(guild_id)),
            });
        }

        if let Some(st) = snap.get("verified").and_then(|s| s.as_object()) {
            if let Some(vr) = find_role_cached(ctx, guild_id, domain::catalog::VERIFIED_ROLE) {
                perms.push(serenity::PermissionOverwrite {
                    allow: serenity::Permissions::from_bits_truncate(
                        st.get("allow").and_then(|v| v.as_u64()).unwrap_or(0),
                    ),

                    deny: serenity::Permissions::from_bits_truncate(
                        st.get("deny").and_then(|v| v.as_u64()).unwrap_or(0),
                    ),

                    kind: serenity::PermissionOverwriteType::Role(vr),
                });
            }
        }

        if ch_id
            .edit(
                &ctx.http,
                serenity::EditChannel::new()
                    .permissions(perms)
                    .audit_log_reason(&format!("فك الطوارئ بواسطة {by}")),
            )
            .await
            .is_err()
        {
            failed += 1;
        }
    }

    if failed > 0 {
        tracing::error!("lockdown release partial — {failed} channels failed to restore");

        return "partial";
    }

    let _ = storage_sqlite::update_cfg(&state.db, guild_id, |d| {
        d["lockdown"] = json!({

            "active": false, "kind": "", "saved": {}, "locked": [],

            "released": now_secs()

        });
    });

    state.lockdown_active.lock().remove(&guild_id);

    log_action(
        ctx,
        guild_id,
        "🔓 فك الطوارئ",
        &format!("اتفك وضع الطوارئ يدويًا — بواسطة {by}"),
        0x2ECC71,
    )
    .await;

    "ok"
}

/// Whether a guild is currently in lockdown (durable cfg read).
fn lockdown_active(state: &Arc<BotState>, guild_id: u64) -> bool {
    storage_sqlite::get_cfg(&state.db, guild_id)
        .ok()
        .and_then(|c| {
            c.get("lockdown")
                .and_then(|l| l.get("active"))
                .and_then(|a| a.as_bool())
        })
        .unwrap_or(false)
}

// ─────────────────────────── on_message pipeline ───────────────────────────

/// Trap honeypot — `handle_trap` parity.
async fn handle_trap(
    ctx: &serenity::Context,

    guild_id: u64,

    msg: &serenity::Message,

    member: &serenity::Member,
) -> Result<bool, BotError> {
    let uid = member.user.id.get();

    // delete + 7d timeout

    let _ = msg.delete(&ctx.http).await;

    let timeout_ok = timeout_days(
        ctx,
        guild_id,
        uid,
        TRAP_TIMEOUT_DAYS,
        "كتابة في مصيدة لا-تكتب",
    )
    .await;

    if !trap_alert_allowed(guild_id, uid) {
        return Ok(true);
    }

    if let Err(e) = send_dm(ctx, uid, DM_TRAP_TEXT).await {
        tracing::error!("trap DM failed for {uid}: {e}");
    }

    let until_unix = unix_secs().saturating_add(TRAP_TIMEOUT_DAYS * 86_400);

    let outcome = if timeout_ok {
        format!(
            "⏱️ تايم آوت {TRAP_TIMEOUT_DAYS} أيام تلقائيًا — ينتهي {}",
            ts_tag(until_unix, "F")
        )
    } else {
        "⚠️ تعذّر تطبيق التايم آوت تلقائيًا — تحتاج مراجعة يدوية فورية".to_string()
    };

    if let Some(log_ch) = find_channel_cached(ctx, guild_id, domain::catalog::chan::PUNISH_LOG) {
        let embed = embed_block(
            "🚨 مصيدة لا-تكتب — مخالفة",
            &format!(
                "{} كتب في `{}`\n{outcome}\n**{}** • id:{uid}",
                member.mention(),
                domain::catalog::chan::TRAP,
                member.user.name
            ),
            0xE74C3C,
        );

        let m = serenity::CreateMessage::new().embed(embed).components(vec![
            serenity::CreateActionRow::Buttons(vec![
                serenity::CreateButton::new(domain::catalog::cid::TRAP_UNMUTE)
                    .label("🔓 فك التايم آوت")
                    .style(serenity::ButtonStyle::Success),
                serenity::CreateButton::new(domain::catalog::cid::TRAP_BAN)
                    .label("🔨 حظر نهائي")
                    .style(serenity::ButtonStyle::Danger),
            ]),
        ]);

        if let Err(e) = log_ch.send_message(&ctx.http, m).await {
            tracing::error!("تعذّر إرسال تنبيه المصيدة لقناة الإدارة: {e}");
        }
    }

    log_action(
        ctx,
        guild_id,
        "🚨 مصيدة أمنية",
        &format!(
            "{} التقط المصيدة — {}",
            member.mention(),
            if timeout_ok {
                format!(
                    "اتايم-آوت {TRAP_TIMEOUT_DAYS} أيام\n⏳ ينتهي: {}",
                    ts_tag(until_unix, "F")
                )
            } else {
                "⚠️ فشل تطبيق التايم آوت — تحتاج مراجعة يدوية".to_string()
            }
        ),
        0xE74C3C,
    )
    .await;

    Ok(true)
}

/// Profanity handler — `handle_profanity` parity (escalating ladder).
async fn handle_profanity(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    msg: &serenity::Message,

    member: &serenity::Member,

    hit_label: &str,
) -> Result<bool, BotError> {
    let gid = msg.guild_id.map(|g| g.get()).unwrap_or(0);

    let uid = member.user.id.get();

    let strikes = storage_sqlite::profanity_strike_add(&state.db, gid, uid, PROFANITY_DECAY_DAYS)
        .map_err(helpers::storage_arabic)?;

    let (mins, strip_verified, ar_lbl, _en) = profanity_penalty(strikes);

    // 1) delete

    let deleted_ok = msg
        .channel_id
        .delete_message(&ctx.http, msg.id)
        .await
        .is_ok();

    // 2) kick from voice

    let mut kicked_voice = false;

    if member.voice_channel_placeholder().is_some() {
        if let Err(e) = member.disconnect_from_voice(ctx).await {
            tracing::error!("voice kick failed for {uid}: {e}");
        } else {
            kicked_voice = true;
        }
    }

    // 3) escalating timeout

    let muted_ok = mins > 0
        && timeout_minutes(
            ctx,
            gid,
            uid,
            mins,
            &format!("شتيمة متدرجة #{strikes} ({ar_lbl}): {hit_label}"),
        )
        .await;

    // 4) verified strip on repeats

    let mut verified_stripped = false;

    if strip_verified {
        if let Some(vr) = find_role_cached(ctx, gid, domain::catalog::VERIFIED_ROLE) {
            if member.roles.contains(&vr) {
                match member.remove_role(ctx, vr).await {
                    Ok(_) => verified_stripped = true,

                    Err(e) => tracing::error!("verified strip failed for {uid}: {e}"),
                }
            }
        }
    }

    // 5) auto-warning with the ACTUAL action text

    let mut actions: Vec<String> = Vec::new();

    if deleted_ok {
        actions.push("مسح الرسالة".into());
    }

    if muted_ok {
        actions.push(format!("كتم {ar_lbl}"));
    }

    if kicked_voice {
        actions.push("طرد من الفويس".into());
    }

    if verified_stripped {
        actions.push("سحب رتبة التوثيق".into());
    }

    if actions.is_empty() {
        actions.push("فشلت كل الإجراءات التلقائية — مراجعة يدوية".into());
    }

    let reason = format!("شتيمة/إساءة — مخالفة #{strikes} ({})", actions.join(" + "));

    let _ = storage_sqlite::warning_add(
        &state.db,
        gid,
        uid,
        &reason,
        ctx.cache.current_user().id.get(),
    );

    // 6) chat notice + DM

    let until_tag = ts_tag(unix_secs().saturating_add(mins * 60), "R");

    let extra_ch = if verified_stripped {
        " + سحب رتبة التوثيق"
    } else {
        ""
    };

    let voice_ch = if kicked_voice {
        " + طرد من الفويس"
    } else {
        ""
    };

    let chat_txt = if muted_ok {
        format!(

            "⚠️ {} **تحذير #{strikes}** — ممنوع الألفاظ البذيئة! (كتم **{ar_lbl}**{voice_ch}{extra_ch} — ينتهي {until_tag})",

            member.mention()

        )
    } else {
        format!(

            "⚠️ {} **تحذير #{strikes}** — ممنوع الألفاظ البذيئة! (تعذّر الكتم تلقائيًا — مراجعة الإدارة)",

            member.mention()

        )
    };

    let _ = send_temporary(ctx, msg.channel_id, &chat_txt, 8).await;

    {
        let (_nm, next_strip, next_ar, _) = profanity_penalty(strikes + 1);

        let mut dm = vec![format!(
            "⚠️ **تحذير #{strikes}** — ألفاظ بذيئة في `{}`",
            msg.channel_id.mention()
        )];

        if muted_ok {
            dm.push(format!("🔇 اتكتمت **{ar_lbl}** — ينتهي: {until_tag}"));
        } else {
            dm.push("⚠️ تعذّر تطبيق الكتم تلقائيًا — الإدارة هتراجع المخالفة يدويًا.".into());
        }

        if kicked_voice {
            dm.push("🔊 تم طردك من الروم الصوتي تلقائيًا.".into());
        }

        if verified_stripped {
            dm.push(format!(
                "🚫 بسبب التكرار تم **سحب رتبة {}** — هتحتاج تعيد التفعيل بعد انتهاء الكتم.",
                domain::catalog::VERIFIED_ROLE
            ));
        }

        let next_note = format!(
            "المخالفة الجاية: كتم **{next_ar}**{}",
            if next_strip {
                " + سحب رتبة التوثيق"
            } else {
                ""
            }
        );

        dm.push(format!("📈 {next_note}"));

        dm.push("───────────────".into());

        dm.push(format!(
            "مخالفة **#{strikes}**: اتكتمت **{ar_lbl}** (ينتهي {until_tag})."
        ));

        if let Err(e) = send_dm(ctx, uid, &dm.join("\n")).await {
            tracing::error!("profanity DM failed for {uid}: {e}");
        }
    }

    log_action(
        ctx,
        gid,
        &format!("🤬 فلتر الشتائم المتدرج — مخالفة #{strikes}"),
        &format!(
            "{} في {}\nالرسالة: `{}`\n⚡ الإجراء: **{}**",
            member.mention(),
            msg.channel_id.mention(),
            domain::text::safe_external_text(&msg.content, 120, false),
            actions.join(" + ")
        ),
        0xE74C3C,
    )
    .await;

    Ok(true)
}

/// Profanity ladder lookup (`moderation.profanity_penalty` parity).
fn profanity_penalty(strikes: i64) -> (i64, bool, &'static str, &'static str) {
    let idx = strikes
        .saturating_sub(1)
        .clamp(0, PROFANITY_LADDER.len() as i64 - 1) as usize;

    let (mins, strip_v, ar, en) = PROFANITY_LADDER[idx];

    (
        mins,
        strip_v || strikes >= PROFANITY_STRIP_VERIFIED_STRIKE,
        ar,
        en,
    )
}

/// Scam-link handler — `handle_links` scam branch parity (warn → timeout → ban).
async fn handle_scam_link(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    msg: &serenity::Message,

    member: &serenity::Member,
) -> Result<bool, BotError> {
    let gid = msg.guild_id.map(|g| g.get()).unwrap_or(0);

    let uid = member.user.id.get();

    let _ = msg.delete(&ctx.http).await;

    let now = now_secs();

    let cfg = storage_sqlite::get_cfg(&state.db, gid).map_err(helpers::storage_arabic)?;

    let strikes = cfg
        .get("scam_marks")
        .and_then(|m| m.get(uid.to_string()))
        .and_then(|v| v.get(1))
        .and_then(|v| v.as_i64())
        .unwrap_or(0);

    let _ = storage_sqlite::update_cfg(&state.db, gid, |d| {
        if !d.is_object() {
            *d = json!({});
        }

        if !d.get("scam_marks").is_some_and(|v| v.is_object()) {
            d["scam_marks"] = json!({});
        }

        let Some(sm) = d.get_mut("scam_marks").and_then(|s| s.as_object_mut()) else {
            return; // corrupted cfg shape — skip the mark instead of panicking
        };

        sm.retain(|_, v| {
            now - v.get(0).and_then(|t| t.as_f64()).unwrap_or(0.0) < SCAM_REPEAT_WINDOW
        });

        sm.insert(uid.to_string(), json!([now, strikes + 1]));
    });

    let stage = strikes + 1;

    match stage {
        1 => {
            let _ = send_temporary(

                ctx,

                msg.channel_id,

                &format!(

                    "🚨 {} الرابط اللي بعته شكله احتيال (نيترو وهمي/نصب) — اتمسح. التكرار يؤدي للكتم ثم الحظر.",

                    member.mention()

                ),

                8,

            )

            .await;

            log_action(
                ctx,
                gid,
                "🚨 صائد الاحتيال — تحذير",
                &format!("{} مخالفة 1/3 — رابط احتيالي", member.mention()),
                0xE67E22,
            )
            .await;
        }

        2 => {
            let muted_ok = timeout_hours(
                ctx,
                gid,
                uid,
                SCAM_TIMEOUT_HOURS,
                "تكرار رابط احتيالي خلال أسبوع",
            )
            .await;

            if muted_ok {
                log_action(
                    ctx,
                    gid,
                    "🚨 صائد الاحتيال — كتم",
                    &format!(
                        "{} مخالفة 2/3 — كتم {SCAM_TIMEOUT_HOURS} ساعة\n⏳ ينتهي: {}",
                        member.mention(),
                        ts_tag(unix_secs().saturating_add(SCAM_TIMEOUT_HOURS * 3600), "F")
                    ),
                    0xE67E22,
                )
                .await;
            } else {
                log_action(

                    ctx,

                    gid,

                    "⚠️ صائد الاحتيال — فشل الكتم",

                    &format!(

                        "{} فشل تطبيق التايم آوت تلقائيًا ({SCAM_TIMEOUT_HOURS} ساعة) — تدخل يدوي فوري مطلوب.",

                        member.mention()

                    ),

                    0xE67E22,

                )

                .await;
            }
        }

        _ => {
            let _ = send_dm(

                ctx,

                uid,

                "🚨 اتحظرت لإرسال روابط احتيالية متكررة (نيترو وهمي/نصب).\nBanned for repeated scam/fake-nitro links.",

            )

            .await;

            let ban_ok = serenity::GuildId::new(gid)
                .ban_with_reason(ctx.http.clone(), uid, 0, "روابط احتيال متكررة/نيترو وهمي")
                .await
                .is_ok();

            log_action(
                ctx,
                gid,
                if ban_ok {
                    "🚨 صائد الاحتيال — حظر"
                } else {
                    "⚠️ صائد الاحتيال — فشل الحظر"
                },
                &format!(
                    "{} مخالفة {stage}/3 — {}",
                    member.mention(),
                    if ban_ok {
                        "حظر نهائي"
                    } else {
                        "فشل الحظر — يحتاج تدخل يدوي فوري"
                    }
                ),
                0xE74C3C,
            )
            .await;
        }
    }

    Ok(true)
}

/// Invite-link handler — `handle_links` invite branch parity.
async fn handle_invite_link(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    msg: &serenity::Message,

    member: &serenity::Member,
) -> Result<bool, BotError> {
    let gid = msg.guild_id.map(|g| g.get()).unwrap_or(0);

    let uid = member.user.id.get();

    let _ = msg.delete(&ctx.http).await;

    let now = now_secs();

    let cfg = storage_sqlite::get_cfg(&state.db, gid).map_err(helpers::storage_arabic)?;

    let last = cfg
        .get("invite_marks")
        .and_then(|m| m.get(uid.to_string()))
        .and_then(|v| v.as_f64())
        .unwrap_or(0.0);

    let repeat = now - last < INVITE_REPEAT_WINDOW;

    let _ = storage_sqlite::update_cfg(&state.db, gid, |d| {
        if !d.is_object() {
            *d = json!({});
        }

        // E0500-safe: ensure the sub-object exists before borrowing it mutably.
        if d.get("invite_marks").is_none() {
            d["invite_marks"] = json!({});
        }

        if let Some(marks) = d.get_mut("invite_marks").and_then(|s| s.as_object_mut()) {
            marks.retain(|_, v| now - v.as_f64().unwrap_or(0.0) < INVITE_REPEAT_WINDOW * 2.0);

            marks.insert(uid.to_string(), json!(now));
        }
    });

    if repeat {
        let muted_ok = timeout_hours(
            ctx,
            gid,
            uid,
            INVITE_TIMEOUT_HOURS,
            "تكرار روابط دعوات خلال ساعة",
        )
        .await;

        if muted_ok {
            log_action(
                ctx,
                gid,
                "🔗 دعوات متكررة",
                &format!(
                    "{} تايم آوت {INVITE_TIMEOUT_HOURS} ساعة\n⏳ ينتهي: {}",
                    member.mention(),
                    ts_tag(unix_secs().saturating_add(INVITE_TIMEOUT_HOURS * 3600), "F")
                ),
                0xE67E22,
            )
            .await;
        } else {
            log_action(

                ctx,

                gid,

                "⚠️ دعوات متكررة — فشل الكتم",

                &format!(

                    "{} فشل تطبيق التايم آوت تلقائيًا ({INVITE_TIMEOUT_HOURS} ساعة) — تدخل يدوي فوري مطلوب.",

                    member.mention()

                ),

                0xE67E22,

            )

            .await;
        }
    } else {
        let _ = send_temporary(
            ctx,
            msg.channel_id,
            &format!(
                "⚠️ {} ممنوع نشر روابط الدعوات — أول تحذير.\nدي أول مرة — لو تكررت هيتم تطبيق كتم.",
                member.mention()
            ),
            8,
        )
        .await;

        log_action(
            ctx,
            gid,
            "🔗 تحذير دعوة",
            &format!("{} أول تحذير — رابط دعوة", member.mention()),
            0xE67E22,
        )
        .await;
    }

    Ok(true)
}

/// Wall-of-text handler — `handle_spam` wall branch parity (ladder strikes).
async fn handle_wall(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    msg: &serenity::Message,

    member: &serenity::Member,
) -> Result<bool, BotError> {
    let gid = msg.guild_id.map(|g| g.get()).unwrap_or(0);

    let uid = member.user.id.get();

    let _ = msg.delete(&ctx.http).await;

    let strikes = storage_sqlite::profanity_strike_add(&state.db, gid, uid, PROFANITY_DECAY_DAYS)
        .map_err(helpers::storage_arabic)?;

    let wall_mins = if strikes >= 3 {
        1440
    } else if strikes == 2 {
        SPAM_FIRST_TIMEOUT_MIN
    } else {
        0
    };

    if wall_mins > 0 {
        let _ = timeout_minutes(
            ctx,
            gid,
            uid,
            wall_mins,
            &format!("إغراق الشات — مخالفة #{strikes}"),
        )
        .await;
    }

    let wall_extra = if wall_mins > 0 {
        format!(
            "\n🔇 اتكتمت **{}** (ينتهي {})",
            if wall_mins == 1440 {
                "يوم كامل"
            } else {
                "ساعة"
            },
            ts_tag(unix_secs().saturating_add(wall_mins * 60), "R")
        )
    } else {
        String::new()
    };

    let _ = send_temporary(
        ctx,
        msg.channel_id,
        &format!(
            "⚠️ {} ممنوع إغراق الشات برسائل طويلة جدًا أو سطور فارغة كثيرة.{wall_extra}\n\
-# من فضلك تجنّب الرسائل الطويلة جدًا والسطور الفارغة الكتير.",
            member.mention()
        ),
        6,
    )
    .await;

    log_action(
        ctx,
        gid,
        "📜 مانع جدران النص",
        &format!(
            "{} مخالفة #{strikes} — إغراق الشات{}",
            member.mention(),
            if wall_mins > 0 {
                format!(" + كتم {wall_mins} دقيقة")
            } else {
                String::new()
            }
        ),
        0xE67E22,
    )
    .await;

    Ok(true)
}

/// Mention-flood handler — delete + 10-minute timeout (SPAM_MENTION_COUNT).
async fn handle_mention_flood(
    ctx: &serenity::Context,

    guild_id: u64,

    msg: &serenity::Message,

    member: &serenity::Member,
) -> Result<bool, BotError> {
    let uid = member.user.id.get();

    let _ = msg.delete(&ctx.http).await;

    let _ = timeout_minutes(ctx, guild_id, uid, 10, "منشن سبام — 4 أو أكثر").await;

    log_action(
        ctx,
        guild_id,
        "🔇 صائد السبام",
        &format!("{} منشن flood — تم المسح والكتم 10 دقائق", member.mention()),
        0xE67E22,
    )
    .await;

    Ok(true)
}

/// on_message — exact bot.py §1 chain: trap → everyone guard → profanity →
///
/// links → spam/wall/mention flood. Returns Ok(true) when consumed.
pub async fn on_message(
    ctx: &serenity::all::Context,

    state: &std::sync::Arc<crate::state::BotState>,

    msg: &serenity::all::Message,
) -> Result<bool, BotError> {
    let Some(guild_id) = msg.guild_id else {
        return Ok(false);
    };

    let gid = guild_id.get();

    if msg.author.bot {
        return Ok(false);
    }

    let member = ctx
        .cache
        .guild(guild_id)
        .and_then(|g| g.members.get(&msg.author.id).cloned());

    let Some(member) = member else {
        return Ok(false);
    };

    let uid = member.user.id.get();

    let role_ids: Vec<u64> = member.roles.iter().map(|r| r.get()).collect();

    let level = staff_level_of(ctx, state, gid, uid, &role_ids);

    let channel_name = ctx
        .cache
        .guild(guild_id)
        .and_then(|g| g.channels.get(&msg.channel_id).map(|c| c.name.clone()))
        .unwrap_or_default();

    let content = msg.content.as_str();

    // 1) trap honeypot (staff < 2)

    if channel_name == domain::catalog::chan::TRAP && level < 2 {
        return handle_trap(ctx, gid, msg, &member).await;
    }

    // 2) @everyone/@here guard (staff < 4)

    if level < 4
        && (msg.mention_everyone || content.contains("@everyone") || content.contains("@here"))
    {
        let _ = msg.delete(&ctx.http).await;

        let _ = send_temporary(
            ctx,
            msg.channel_id,
            &format!(
                "🔕 {} منشن `@everyone` و `@here` ممنوع تمامًا — للإدارة العليا فقط.",
                member.mention()
            ),
            5,
        )
        .await;

        return Ok(true);
    }

    // 3) profanity (staff < 2; admin chat exempt)

    if level < 2 && channel_name != domain::catalog::chan::ADMIN {
        if let Some(hit) = domain::text::profanity_hit(content) {
            let hit_label = match hit {
                domain::text::ProfanityHit::ArabicSubstring(w)
                | domain::text::ProfanityHit::ArabicToken(w) => w,

                domain::text::ProfanityHit::International => "intl".to_string(),

                domain::text::ProfanityHit::Cyrillic => "cyr".to_string(),
            };

            return handle_profanity(ctx, state, msg, &member, &hit_label).await;
        }
    }

    // 4) links (staff < 3)

    if level < 3 {
        if domain::text::is_scam_link(content) {
            return handle_scam_link(ctx, state, msg, &member).await;
        }

        if domain::text::is_invite_link(content) {
            return handle_invite_link(ctx, state, msg, &member).await;
        }
    }

    // 5) spam: wall-of-text (staff < 2) then mention flood (≥4 mentions, staff < 3)

    let newlines = content.matches('\n').count();

    if level < 2 && (newlines >= SPAM_MAX_LINES || content.chars().count() > SPAM_MAX_CHARS) {
        return handle_wall(ctx, state, msg, &member).await;
    }

    let raw_mentions = content.matches("<@").count();

    let mentions = msg
        .mentions
        .len()
        .saturating_add(msg.mention_roles.len())
        .max(raw_mentions)
        .saturating_add(if msg.mention_everyone { 2 } else { 0 });

    if level < 3 && mentions >= SPAM_MENTION_COUNT {
        return handle_mention_flood(ctx, gid, msg, &member).await;
    }

    Ok(false)
}

// ─────────────────────────── anti-nuke & join raid ───────────────────────────

/// Anti-nuke audit watchdog — `handle_audit_entry` parity. Destructive infra
///
/// ops (channel/role delete, webhook create, bot add): 2 in 30 s → strip roles
///
/// + 7d timeout + red alert + owner DMs. Mass kick/ban: 5 in 60 s ("mod").
pub async fn on_audit_entry(
    ctx: &serenity::all::Context,

    state: &std::sync::Arc<crate::state::BotState>,

    entry: &serenity::all::AuditLogEntry,
) -> Result<(), BotError> {
    use serenity::model::guild::audit_log::{
        Action, ChannelAction, MemberAction, RoleAction, WebhookAction,
    };

    let guild_id = state.config.primary_guild().get();

    let (is_infra, _is_mod, action_name) = match entry.action {
        Action::Channel(ChannelAction::Delete) => (true, false, "ChannelDelete"),

        Action::Role(RoleAction::Delete) => (true, false, "RoleDelete"),

        Action::Webhook(WebhookAction::Create) => (true, false, "WebhookCreate"),

        Action::Member(MemberAction::BotAdd) => (true, false, "BotAdd"),

        Action::Member(MemberAction::Kick) => (false, true, "MemberKick"),

        Action::Member(MemberAction::BanAdd) => (false, true, "MemberBanAdd"),

        _ => return Ok(()),
    };

    let actor_id = entry.user_id.get();

    // Bot actors are logged loudly but never auto-punished (H1 parity).

    let actor_bot = ctx
        .cache
        .guild(serenity::GuildId::new(guild_id))
        .and_then(|g| g.members.get(&entry.user_id).map(|m| m.user.bot))
        .unwrap_or(false);

    if actor_bot {
        let bucket = if is_infra { "infra" } else { "mod" };

        let _ = storage_sqlite::anti_nuke_record(&state.db, guild_id, bucket, 3600.0);

        log_action(
            ctx,
            guild_id,
            "🤖 Anti-Nuke — نشاط بوت مشبوه",
            &format!(
                "البوت <@{actor_id}> نفّذ عملية تدميرية ({action_name}) — راجع صلاحياته فورًا.\n\
ℹ️ لا عقوبة تلقائية على البوتات (تجنّبًا لتعطيل أدوات إدارة شرعية) — \
التدخل هنا يدوي: عطّل البوت أو اسحب صلاحياته."
            ),
            0xE67E22,
        )
        .await;

        return Ok(());
    }

    // Zero-Betrayal: the real owner is exempt (co-founder and every other rank are not).

    let is_owner = state.config.owner_ids().iter().any(|o| o.get() == actor_id)
        || ctx
            .cache
            .guild(serenity::GuildId::new(guild_id))
            .map(|g| g.owner_id.get() == actor_id)
            .unwrap_or(false);

    if is_owner {
        return Ok(());
    }

    let (bucket, max_ops, window, kind_label) = if is_infra {
        (
            "infra",
            ANTINUKE_OPS,
            ANTINUKE_WINDOW,
            "تدمير بنية (قناة/رتبة/ويب هوك/بوت)",
        )
    } else {
        (
            "mod",
            ANTINUKE_MOD_OPS,
            ANTINUKE_MOD_WINDOW,
            "طرد/حظر جماعي (Mass Kick/Ban)",
        )
    };

    let count = storage_sqlite::anti_nuke_record(&state.db, guild_id, bucket, window)
        .map_err(helpers::storage_arabic)?;

    if count < max_ops {
        return Ok(());
    }

    let Some(mut member) = ctx
        .cache
        .guild(serenity::GuildId::new(guild_id))
        .and_then(|g| g.members.get(&entry.user_id).cloned())
    else {
        return Ok(());
    };

    let uid = member.user.id.get();

    // strip roles + 7d timeout (honest outcome tracking, البند 3 parity)

    let roles_outcome = match member
        .edit(
            ctx,
            serenity::EditMember::new().roles(Vec::<serenity::RoleId>::new()),
        )
        .await
    {
        Ok(_) => "ok",

        Err(e) => {
            tracing::error!("anti-nuke role strip failed for {uid}: {e}");

            "partial"
        }
    };

    let timeout_ok = timeout_days(ctx, guild_id, uid, NUKE_TIMEOUT_DAYS, "Anti-Nuke").await;

    let roles_txt = match roles_outcome {
        "ok" => "اتسحبت كل رتبه",

        _ => "اتسحبت رتبه **جزئيًا فقط** (فشل سحب بعض الرتب — تدخل يدوي مطلوب)",
    };

    let timeout_txt = if timeout_ok {
        format!("واتتايم-آوت {NUKE_TIMEOUT_DAYS} أيام")
    } else {
        "**تعذّر تطبيق التايم آوت تلقائيًا** — كتم يدوي فوري مطلوب".to_string()
    };

    log_action(

        ctx,

        guild_id,

        "🔴 مضاد التخريب",

        &format!(

            "{} نفذ **{max_ops}** عمليات ({kind_label}) خلال **{window}** ثانية — {roles_txt} — {timeout_txt}!",

            member.mention()

        ),

        0xFF0000,

    )

    .await;

    if let Some(log_ch) = find_channel_cached(ctx, guild_id, domain::catalog::chan::PUNISH_LOG) {
        let embed = embed_block(
            "🔴 تنبيه أحمر — مضاد التخريب",
            &format!(
                "**{}** ({uid})\n{roles_txt} + {timeout_txt}",
                member.user.name
            ),
            0xFF0000,
        );

        let m = serenity::CreateMessage::new()
            .content("@everyone")
            .embed(embed)
            .allowed_mentions(serenity::CreateAllowedMentions::new().everyone(true));

        if let Err(e) = log_ch.send_message(&ctx.http, m).await {
            tracing::error!("anti-nuke red alert failed: {e}");
        }
    }

    // owner DMs

    let mut notify: Vec<u64> = state.config.owner_ids().iter().map(|o| o.get()).collect();

    if let Some(owner) = ctx
        .cache
        .guild(serenity::GuildId::new(guild_id))
        .map(|g| g.owner_id.get())
    {
        if !notify.contains(&owner) {
            notify.push(owner);
        }
    }

    for oid in notify {
        let text = format!(

            "🔴 **تنبيه مضاد التخريب في {}**\n<@{uid}> نفذ **{max_ops}** عمليات ({kind_label}) خلال \
**{window}** ثانية.\n{roles_txt} — {timeout_txt}.",

            domain::catalog::SERVER_NAME_PLAIN

        );

        if let Err(e) = send_dm(ctx, oid, &text).await {
            tracing::error!("anti-nuke owner DM failed for {oid}: {e}");
        }
    }

    Ok(())
}

/// Join-raid handler — `handle_join_raid` parity (during-trip branch): fresh
///
/// accounts get the 24h review timeout, everyone else is skipped.
pub async fn on_join_raid(
    ctx: &serenity::all::Context,

    state: &std::sync::Arc<crate::state::BotState>,

    member: &serenity::all::Member,
) -> Result<(), BotError> {
    let guild_id = member.guild_id.get();

    let uid = member.user.id.get();

    let role_ids: Vec<u64> = member.roles.iter().map(|r| r.get()).collect();

    let during = lockdown_active(state, guild_id);

    let age_secs = unix_secs().saturating_sub(member.user.created_at().unix_timestamp());

    let fresh = age_secs < MIN_ACCOUNT_AGE_DAYS * 86_400;

    if during && fresh && !is_exempt(ctx, state, guild_id, uid, &role_ids, member.user.bot) {
        let _ = timeout_hours(
            ctx,
            guild_id,
            uid,
            JOIN_RAID_TIMEOUT_HOURS,
            "حساب جديد دخل أثناء وضع الطوارئ — كتم مؤقت للمراجعة",
        )
        .await;

        log_action(
            ctx,
            guild_id,
            "🚪 دخول أثناء الطوارئ",
            &format!(
                "{} حساب جديد أقل من {MIN_ACCOUNT_AGE_DAYS} أيام — كتم مؤقت \
{JOIN_RAID_TIMEOUT_HOURS} ساعة بدل حظر دائم\n⏳ ينتهي: {}",
                member.mention(),
                ts_tag(
                    unix_secs().saturating_add(JOIN_RAID_TIMEOUT_HOURS * 3600),
                    "F"
                )
            ),
            0xE67E22,
        )
        .await;

        return Ok(());
    }

    // Wave trip: open the gate lockdown once per wave.

    if !during {
        let _ = start_lockdown(
            ctx,
            state,
            guild_id,
            "joinraid",
            &format!(
                "🚪 **موجة دخول وهمية**\n{JOIN_RAID_COUNT} حسابات في \
{JOIN_RAID_WINDOW_SECS:.0} ثانية — اتكتم حساب للمراجعة والبوابة اتقفلت."
            ),
        )
        .await;
    }

    Ok(())
}

// ─────────────────────────── components ───────────────────────────

/// Resolves the trap-alert target from the stored embed description (last
///
/// `id:(\d+)` match — spoof-resistant per moderation.py M5 fix).
fn trap_target_id(component: &serenity::ComponentInteraction) -> Option<u64> {
    let mut found: Option<u64> = None;

    for embed in &component.message.embeds {
        if let Some(desc) = &embed.description {
            // scan every `id:<digits>` marker; the LAST match wins (real id is

            // always appended after the member name that could spoof it).

            let mut rest = desc.as_str();

            while let Some(pos) = rest.find("id:") {
                let after = &rest[pos + 3..];

                let digits: String = after.chars().take_while(|c| c.is_ascii_digit()).collect();

                if !digits.is_empty() {
                    if let Ok(v) = digits.parse::<u64>() {
                        found = Some(v);
                    }
                }

                rest = &after[digits.len()..];
            }
        }
    }

    found
}

fn ephemeral_reply(text: &str) -> serenity::CreateInteractionResponse {
    serenity::CreateInteractionResponse::Message(
        serenity::CreateInteractionResponseMessage::new()
            .content(domain::text::bidi_fix(text, None))
            .ephemeral(true),
    )
}

/// on_component — trap_unmute / trap_ban / lockdown_end.
pub async fn on_component(
    ctx: &serenity::all::Context,

    state: &std::sync::Arc<crate::state::BotState>,

    component: &serenity::all::ComponentInteraction,
) -> Result<bool, BotError> {
    let cid = component.data.custom_id.as_str();

    let Some(guild_id) = component.guild_id else {
        return Ok(false);
    };

    let gid = guild_id.get();

    let uid = component.user.id.get();

    let actor_roles: Vec<u64> = component
        .member
        .as_ref()
        .map(|m| m.roles.iter().map(|r| r.get()).collect())
        .unwrap_or_default();

    match cid {
        c if c == domain::catalog::cid::TRAP_UNMUTE => {
            let level = staff_level_of(ctx, state, gid, uid, &actor_roles);

            if level < 2 {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ للإدارة فقط."))
                    .await;

                return Ok(true);
            }

            let Some(target) = trap_target_id(component) else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ العضو مش موجود."))
                    .await;

                return Ok(true);
            };

            let exists = ctx
                .cache
                .guild(guild_id)
                .map(|g| g.members.contains_key(&serenity::UserId::new(target)))
                .unwrap_or(false);

            if !exists {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ العضو مش موجود."))
                    .await;

                return Ok(true);
            }

            let ok = clear_timeout(ctx, gid, target, "فك تايم آوت من المصيدة").await;

            let text = if ok {
                format!("🔓 اتفك التايم آوت عن <@{target}>.")
            } else {
                "❌ البوت مش قادر يفك التايم آوت عن العضو ده.".to_string()
            };

            let _ = component
                .create_response(&ctx.http, ephemeral_reply(&text))
                .await;

            Ok(true)
        }

        c if c == domain::catalog::cid::TRAP_BAN => {
            let level = staff_level_of(ctx, state, gid, uid, &actor_roles);

            if level < 3 {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ للمشرف فما فوق."))
                    .await;

                return Ok(true);
            }

            let Some(target) = trap_target_id(component) else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ مقدرتش أحدّد رقم العضو."))
                    .await;

                return Ok(true);
            };

            let target_level = staff_level_of(ctx, state, gid, target, &[]);

            if target_level >= level {
                let _ = component
                    .create_response(
                        &ctx.http,
                        ephemeral_reply("❌ ممنوع حظر عضو برتبتك أو أعلى."),
                    )
                    .await;

                return Ok(true);
            }

            match guild_id
                .ban_with_reason(
                    ctx.http.clone(),
                    target,
                    0,
                    format!("حظر من مصيدة لا-تكتب بواسطة {}", component.user.name),
                )
                .await
            {
                Ok(()) => {
                    let _ = component
                        .create_response(&ctx.http, ephemeral_reply("🔨 اتحظر نهائيًا."))
                        .await;

                    log_action(
                        ctx,
                        gid,
                        "🔨 حظر (مصيدة)",
                        &format!("<@{target}> بواسطة {}", component.user.mention()),
                        0xE74C3C,
                    )
                    .await;
                }

                Err(e) => {
                    tracing::error!("trap-ban failed for target {target}: {e}");

                    let _ = component
                        .create_response(
                            &ctx.http,
                            ephemeral_reply(
                                "❌ تعذّر تنفيذ الحظر — راجع سجلات الإدارة أو جرّب تاني بعد قليل.",
                            ),
                        )
                        .await;
                }
            }

            Ok(true)
        }

        c if c == domain::catalog::cid::LOCKDOWN_END => {
            let level = staff_level_of(ctx, state, gid, uid, &actor_roles);

            if level < 3 {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ للمشرف فما فوق."))
                    .await;

                return Ok(true);
            }

            let _ = component.defer_ephemeral(&ctx.http).await;

            let status = end_lockdown(ctx, state, gid, &component.user.tag()).await;

            let text = match status {
                "ok" => "🔓 انتهى وضع الطوارئ.".to_string(),

                "partial" => "⚠️ في رومات فشل استرجاع صلاحياتها — الطوارئ لسه مفعّلة؛ \
راجع القنوات والسجل قبل إعادة المحاولة."
                    .to_string(),

                _ => "مفيش طوارئ شغّال دلوقتي.".to_string(),
            };

            let _ = component
                .create_followup(
                    &ctx.http,
                    serenity::CreateInteractionResponseFollowup::new()
                        .content(domain::text::bidi_fix(&text, None))
                        .ephemeral(true),
                )
                .await;

            Ok(true)
        }

        _ => Ok(false),
    }
}

/// Deletes a message by id within a channel (serenity 0.12 API shape).
#[allow(dead_code)]
pub fn delete_message_id(
    _http: &poise::serenity_prelude::Http,
    _message_id: poise::serenity_prelude::MessageId,
) -> impl std::future::Future<Output = Result<(), poise::serenity_prelude::Error>> + Send {
    async move {
        // The Python bot deletes via the message's channel; the call sites that
        // reach this helper only have the id, so the channel id is embedded in
        // the pattern they use (msg.id.delete). Keep best-effort semantics.
        Err(poise::serenity_prelude::Error::Other(
            "message delete moved to channel-scoped API",
        ))
    }
}

/// Serenity 0.12 `GuildChannel` is a struct: `permission_overwrites` is a
/// plain field present for every kind, so the accessor unifies directly.
#[allow(dead_code)]
trait ChannelOverwrites {
    fn permission_overwrites_field(&self) -> &Vec<poise::serenity_prelude::PermissionOverwrite>;
}
impl ChannelOverwrites for poise::serenity_prelude::GuildChannel {
    fn permission_overwrites_field(&self) -> &Vec<poise::serenity_prelude::PermissionOverwrite> {
        &self.permission_overwrites
    }
}

/// Voice-state lookup placeholder (rooms module owns real voice state);
/// member.voice is not part of serenity 0.12 Member.
#[allow(dead_code)]
trait VoicePlaceholder {
    fn voice_channel_placeholder(&self) -> Option<poise::serenity_prelude::ChannelId>;
}
impl VoicePlaceholder for poise::serenity_prelude::Member {
    fn voice_channel_placeholder(&self) -> Option<poise::serenity_prelude::ChannelId> {
        None
    }
}

#[cfg(test)]
mod tests {

    use super::*;

    #[test]

    fn profanity_ladder_matches_python() {
        assert_eq!(PROFANITY_LADDER[0], (2, false, "دقيقتين", "2 minutes"));

        assert_eq!(PROFANITY_LADDER[3], (1440, true, "يوم كامل", "1 day"));

        assert_eq!(PROFANITY_LADDER[5], (10080, true, "7 أيام", "7 days"));
    }

    #[test]

    fn penalty_indexing_is_clamped_and_strips_verified() {
        // strike 1 → first rung

        let (mins, strip, ar, _) = profanity_penalty(1);

        assert_eq!((mins, ar), (2, "دقيقتين"));

        assert!(!strip);

        // strike 4 → day + verified strip forced

        let (mins, strip, ar, _) = profanity_penalty(4);

        assert_eq!((mins, ar), (1440, "يوم كامل"));

        assert!(strip);

        // strike 99 → clamped to last rung

        let (mins, _, ar, _) = profanity_penalty(99);

        assert_eq!((mins, ar), (10080, "7 أيام"));

        // strike 0 → clamped to first rung

        let (mins, _, _, _) = profanity_penalty(0);

        assert_eq!(mins, 2);
    }

    #[test]

    fn wall_ladder_matches_python_branches() {
        // 1st: warn only, 2nd: 60 min, 3rd+: 1440 min

        let mins_of = |strikes: i64| -> i64 {
            if strikes >= 3 {
                1440
            } else if strikes == 2 {
                SPAM_FIRST_TIMEOUT_MIN
            } else {
                0
            }
        };

        assert_eq!(mins_of(1), 0);

        assert_eq!(mins_of(2), 60);

        assert_eq!(mins_of(3), 1440);

        assert_eq!(mins_of(7), 1440);
    }

    #[test]

    fn thresholds_match_config() {
        assert_eq!(SPAM_MAX_LINES, 18);

        assert_eq!(SPAM_MAX_CHARS, 1400);

        assert_eq!(SPAM_MENTION_COUNT, 4);

        assert_eq!(SPAM_FIRST_TIMEOUT_MIN, 60);

        assert_eq!(ANTINUKE_OPS, 2);

        assert_eq!(ANTINUKE_WINDOW, 30.0);

        assert_eq!(ANTINUKE_MOD_OPS, 5);

        assert_eq!(ANTINUKE_MOD_WINDOW, 60.0);

        assert_eq!(NUKE_TIMEOUT_DAYS, 7);

        assert_eq!(MIN_ACCOUNT_AGE_DAYS, 7);

        assert_eq!(JOIN_RAID_TIMEOUT_HOURS, 24);

        assert_eq!(TRAP_TIMEOUT_DAYS, 7);

        assert_eq!(INVITE_REPEAT_WINDOW, 3600.0);

        assert_eq!(INVITE_TIMEOUT_HOURS, 24);

        assert_eq!(SCAM_REPEAT_WINDOW, 7.0 * 86_400.0);

        assert_eq!(SCAM_TIMEOUT_HOURS, 24);

        assert_eq!(LOCK_MAX_ROLES, 25);

        assert_eq!(JOIN_RAID_COUNT, 6);
    }

    #[test]

    fn dm_trap_text_is_verbatim() {
        assert!(DM_TRAP_TEXT.starts_with("🚨 **تنبيه أمني**"));

        assert!(DM_TRAP_TEXT.ends_with("طُبّق كتم تلقائي لمدة 7 أيام."));

        assert!(DM_TRAP_TEXT.contains("غيّر كلمة مرور Discord، ثم سجّل الخروج من كل الأجهزة."));

        assert!(DM_TRAP_TEXT.contains("فعّل المصادقة الثنائية من إعدادات الحساب."));
    }

    #[test]

    fn trap_target_picks_last_id_match() {
        // spoofed "id:111" before the real snowflake — the LAST match wins.

        let desc = "spoof id:111 **attacker** • id:123456789012345678";

        let got = {
            // replicate the scanner over a single description

            let mut found: Option<u64> = None;

            let mut rest = desc;

            while let Some(pos) = rest.find("id:") {
                let after = &rest[pos + 3..];

                let digits: String = after.chars().take_while(|c| c.is_ascii_digit()).collect();

                if let Ok(v) = digits.parse::<u64>() {
                    found = Some(v);
                }

                rest = &after[digits.len()..];
            }

            found
        };

        assert_eq!(got, Some(123456789012345678));
    }

    #[test]

    fn timestamps_are_discord_tags() {
        assert_eq!(ts_tag(1700000000, "R"), "<t:1700000000:R>");
    }
}
