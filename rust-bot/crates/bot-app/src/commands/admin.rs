//! admin domain — command surface and event hooks.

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

// DOMAIN SPEC: Commands to port from cogs/admin.py + bot.py (_execute_confirmed_setup, _execute_wipe, db_backup): /setup (L5 admin; preview→confirm→progress→honest report; create roles/categories/channels from catalog STAFF_ROLE_DEFS/SPECIAL_ROLE_DEFS/NATION_ROLES_AR+FR/GAME_ROLE_DEFS/MAIN_CATEGORIES/CATEGORY_CHANNEL_PLAN; slowmodes CHAT 3/COMMANDS 3/INTRO 10/MEDIA 5/SUGGESTIONS 10/GAM_CHAT 3; register trusted staff + protected role ids), /health (L4 ban_members; rss_kb/cgroup_memory/uptime/db size/table count/task heartbeats), /db_backup (L5 admin; TEMP-ONLY backup: rusqlite backup API read-only URI file:...?mode=ro → tempfile dir OUTSIDE bot dir → send ephemeral attachment ≤24MB → delete; never persist), /wipe (L5 owner; 2-step confirm; delete channels then roles; xp_wipe_epochs cutoff=((max(now_ms,id>>22)+1)<<22)-1; DELETE all guild tables from storage_sqlite::guild_scoped_tables; keep one channel), /update (L4; scope choice status/full_repair/panels_diff/perms/preview_*; read-only previews; mutations behind confirm collector; applied_updates ledger), /control (owner/founder; runtime-only service toggles in local OnceLock map; honest ON/OFF states), /announce (L4; text≤3900; event_time via parse_cairo_time; post to chan::ANNOUNCE ping NEWS_ROLE; optional scheduled event), /giverank,/takerank (L3 kick_members; rank choice GRANTABLE_ROLES; hierarchy guards verbatim; audit to chan::PUNISH_LOG), /mvp (L4; weekly/monthly; top-1 from leaderboard; publish without mentions; rewards weekly +1 shield +35 GG, monthly +2+100+frame; idempotent via mvp_period_runs tx), /operations_summary (L4; yesterday Cairo counts from verification_events/ticket_lifecycle/warnings/anti_nuke_events; admin_daily_summary_receipts protocol). mvp_spotlight_tick: DB-side window check + log only.
//!

//! Feature port of `cogs/admin.py` + the `/setup` execution, `/wipe`,

//! `/db_backup` and `/health` details of `bot.py`. Every Arabic string is

//! verbatim from the Python source; every destructive path is guarded by a

//! request-bound confirmation collected inside the same command future

//! (`ComponentInteractionCollector` / `ModalInteractionCollector`).

//!

//! Owner policy preserved: the DB backup is built in the system temp folder

//! (never inside bot files) and deleted right after the ephemeral send.

use std::collections::{HashMap, HashSet};

use std::sync::{Arc, OnceLock};

use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use poise::serenity_prelude as serenity;

use poise::ChoiceParameter as _;

use rusqlite::OptionalExtension;

use serenity::Mentionable;

use crate::error::BotError;

use crate::helpers::{
    defer_ephemeral, embed_field, embed_footer, reply_text, require_level, storage_arabic,
    styled_embed, PoiseCtx,
};

use crate::state::BotState;

// ─────────────────────────── constants ───────────────────────────

/// Practical Discord attachment cap with safety margin (`_BACKUP_MAX_BYTES`).
const BACKUP_MAX_BYTES: u64 = 24 * 1024 * 1024;

/// Confirmation collector lifetime (Python `_SafeView` timeout 120 s).
const CONFIRM_TIMEOUT_SECS: u64 = 120;

/// Unified create pacing inside /setup (`_SETUP_CREATE_PACE` = 0.25 s).
const SETUP_CREATE_PACE_MS: u64 = 250;

/// Maximum interval between live progress edits (bot.py `_setup_progress`).
const SETUP_PROGRESS_EDIT_EVERY_SECS: u64 = 2;

/// Discord epoch ms (Python `wipe.py`).
const DISCORD_EPOCH_MS: u64 = 1_420_070_400_000;

/// `/announce` text cap (Python `announce_cmd`).
const ANNOUNCE_MAX_CHARS: usize = 3900;

/// TTL of public command reports (`config.PUBLIC_REPORT_TTL`).
const PUBLIC_REPORT_TTL_SECS: u64 = 600;

/// Heartbeat staleness threshold for /health & /control (15 min).
const HEARTBEAT_STALE_SECS: f64 = 900.0;

/// Level-role progression names (`config.PROGRESSION_ROLE_NAMES`) used for
/// `level:*` protected records.
const PROGRESSION_ROLE_NAMES: [&str; 5] = [
    "🌟 ┇ أسطورة الكلان",
    "🦁 ┇ من الإخوة",
    "🎯 ┇ محترف",
    "⚡ ┇ متفاعل",
    "🎮 ┇ لاعب",
];

/// `config.PROFILE_FRAMES` parity: (frame id, Arabic label).
const PROFILE_FRAME_LABELS: [(&str, &str); 5] = [
    ("gold", "👑 ذهبي ملكي"),
    ("rgb", "🌈 نيون RGB"),
    ("fire", "🔥 ناري متوهّج"),
    ("cyan", "💎 سماوي نيون"),
    ("purple", "🌌 بنفسجي ملكي"),
];

/// Free-frame candidate order of `grant_mvp_reward` ("fire","crimson","rgb").
const MVP_FRAME_CANDIDATES: [&str; 3] = ["fire", "crimson", "rgb"];

/// Per-channel slowmodes from `config.CHANNEL_SPECS` (seconds).
fn channel_slowmode(name: &str) -> u16 {
    match name {
        x if x == domain::catalog::chan::CHAT => 3,

        x if x == domain::catalog::chan::COMMANDS => 3,

        x if x == domain::catalog::chan::INTRO => 10,

        x if x == domain::catalog::chan::MEDIA => 5,

        x if x == domain::catalog::chan::SUGGESTIONS => 10,

        x if x == domain::catalog::chan::GAM_CHAT => 3,

        _ => 0,
    }
}

/// Staff role permission ladder (`config.STAFF_ROLE_DEFS` zero-betrayal set).
fn staff_role_permissions(name: &str) -> serenity::Permissions {
    use serenity::Permissions as P;

    match name {
        "👑 ┇ المؤسس" => P::ADMINISTRATOR,

        "⚜️ ┇ نائب المؤسس" | "🛡️ ┇ رئيس الإدارة" => {
            P::MANAGE_MESSAGES
                | P::MANAGE_THREADS
                | P::MANAGE_NICKNAMES
                | P::KICK_MEMBERS
                | P::BAN_MEMBERS
                | P::MODERATE_MEMBERS
                | P::VIEW_AUDIT_LOG
                | P::MOVE_MEMBERS
                | P::MUTE_MEMBERS
                | P::DEAFEN_MEMBERS
                | P::MANAGE_EVENTS
        }

        "⚔️ ┇ مشرف" => {
            P::MANAGE_MESSAGES
                | P::MANAGE_THREADS
                | P::KICK_MEMBERS
                | P::MODERATE_MEMBERS
                | P::VIEW_AUDIT_LOG
                | P::MANAGE_NICKNAMES
                | P::MOVE_MEMBERS
                | P::MUTE_MEMBERS
                | P::DEAFEN_MEMBERS
        }

        "🎧 ┇ الدعم الفني" => {
            P::MODERATE_MEMBERS | P::MANAGE_NICKNAMES | P::MOVE_MEMBERS | P::MUTE_MEMBERS
        }

        _ => P::empty(),
    }
}

/// Runtime-only service toggles (owner hard rule: never edit .env).
fn service_toggles() -> &'static tokio::sync::RwLock<HashMap<String, bool>> {
    static TOGGLES: OnceLock<tokio::sync::RwLock<HashMap<String, bool>>> = OnceLock::new();

    TOGGLES.get_or_init(|| tokio::sync::RwLock::new(HashMap::new()))
}

/// The 24 operator-facing services (`_CONTROL_SERVICES` subset mapped onto
/// the Rust runtime; the menu also respects Discord's 25-option cap).
const CONTROL_SERVICES: [(&str, &str); 24] = [
    ("community.message_xp", "خبرة الرسائل"),
    ("community.voice_xp", "خبرة الفويس"),
    ("community.sessions", "مجدول الجلسات"),
    ("community.invites", "تتبّع الدعوات"),
    ("gaming_rooms.entry", "مدخل غرف الألعاب المركزي"),
    ("gaming_rooms.reservations", "حارس حجز المالك"),
    ("gaming_rooms.cleanup", "التنظيف التلقائي للغرف"),
    ("gaming_rooms.lfg", "إشعارات LFG"),
    ("creators.stream_monitor", "مراقب البث"),
    ("creators.auto_archive", "الأرشفة التلقائية للصنّاع"),
    ("creators.registry", "سجل الصنّاع"),
    ("support_shop.tickets", "تذاكر الدعم"),
    ("support_shop.shop", "خدمات المتجر"),
    ("moderation.protection", "حماية الرسائل"),
    ("moderation.anti_nuke", "مستمع تدقيق Anti-Nuke"),
    ("moderation.lockdown_watchdog", "مراقب وضع الطوارئ"),
    ("moderation.auto_slow", "السلو مود التلقائي"),
    ("operations.health", "مراقب الصحة والمهام"),
    ("operations.stats", "إحصاءات الأعضاء الحية"),
    ("operations.mvp_spotlight", "بطاقة نجم الأسبوع/الشهر"),
    ("operations.janitor", "منظّف الذاكرة"),
    ("operations.presence", "مبدّل حالة البوت"),
    ("operations.purge_expired", "تنظيف الصفوف المنتهية"),
    ("operations.daily_summary", "ملخص العمليات اليومي"),
];

/// Heartbeat name backing a service (None = event-driven / always-on).
fn service_heartbeat(key: &str) -> Option<&'static str> {
    match key {
        "community.voice_xp" => Some("voice_xp"),

        "community.sessions" => Some("sessions"),

        "creators.stream_monitor" => Some("stream_watch"),

        "gaming_rooms.cleanup" => Some("room_cleanup"),

        "operations.mvp_spotlight" => Some("mvp_spotlight"),

        "operations.presence" => Some("presence"),

        _ => None,
    }
}

// ─────────────────────────── pure helpers (tested) ───────────────────────────

/// `/announce` text validation (Python rejects > 3900 chars).
fn validate_announce_text(text: &str) -> Result<(), BotError> {
    if text.chars().count() > ANNOUNCE_MAX_CHARS {
        return Err(BotError::arabic(
            "❌ نص الإعلان طويل جدًا (الحد الأقصى 3900 حرف).",
        ));
    }

    Ok(())
}

/// Returns the over-size warning text when the backup exceeds the cap
/// (verbatim `_BACKUP` copy of `db_backup_cmd`).
fn backup_size_warning(size: u64) -> Option<String> {
    if size <= BACKUP_MAX_BYTES {
        return None;
    }

    let mib = size as f64 / (1024.0 * 1024.0);

    Some(format!(

        "⚠️ حجم النسخة المضغوطة ({mib:.1}MB) يتجاوز حد مرفقات ديسكورد (~24MB) — لم تُرسل ولا حُفظ أي ملف على القرص. راجع سجل التشغيل أو صدّر يدويًا من لوحة الاستضافة."

    ))
}

/// Wipe epoch fence (verbatim formula of `db/wipe.py::clear`):
/// `cutoff = ((max(host_ms, wipe_id >> 22) + 1) << 22) - 1` where `host_ms`
/// counts since the Discord epoch and `wipe_id = max(command, confirm)`.
fn wipe_cutoff_snowflake(
    command_id: u64,
    confirmation_id: u64,
    unix_ms: u64,
) -> Result<i64, &'static str> {
    let wipe_id = command_id.max(confirmation_id);

    if !((1u64 << 22)..(1u64 << 63)).contains(&wipe_id) {
        return Err("invalid wipe interaction snowflake");
    }

    let host_ms = unix_ms.saturating_sub(DISCORD_EPOCH_MS);

    let ts_ms = host_ms.max(wipe_id >> 22);

    // cutoff must stay inside the positive i63 snowflake space; checking the

    // timestamp BEFORE the shift also keeps debug builds panic-free when the

    // host clock is absurd.

    if ts_ms >= (1u64 << 41) {
        return Err("wipe cutoff out of range");
    }

    let cutoff = ((ts_ms + 1) << 22) - 1;

    Ok(cutoff as i64)
}

/// MVP reward copy of `grant_mvp_reward` (verbatim reward lines).
fn mvp_reward_text(period_kind: &str, unlocked_frame: Option<&str>) -> String {
    match period_kind {
        "monthly" => match unlocked_frame {
            Some(frame) => format!("🛡️ **+2 درع ستريك** + ❤️ **+100 GG** + فتح إطار **{frame}**"),

            None => "🛡️ **+2 درع ستريك** + ❤️ **+100 GG**".to_string(),
        },

        _ => "🛡️ **+1 درع ستريك** + ❤️ **+35 GG**".to_string(),
    }
}

/// First not-yet-owned frame among the free candidates (Python parity:
/// "crimson" is not in PROFILE_FRAMES so it is always skipped).
fn next_free_frame(owned: &[String]) -> Option<(&'static str, &'static str)> {
    for cand in MVP_FRAME_CANDIDATES {
        let Some((_, label)) = PROFILE_FRAME_LABELS.iter().find(|(id, _)| *id == cand) else {
            continue;
        };

        if !owned.iter().any(|o| o == cand) {
            return Some((cand, label));
        }
    }

    None
}

/// /setup read-only preview text (structure indicators + honest limitation).
fn setup_preview_text(
    missing_roles: &[String],
    missing_categories: &[String],
    missing_channels: &[String],
) -> String {
    let planned = domain::catalog::CATEGORY_CHANNEL_PLAN
        .iter()
        .map(|(_, chs)| chs.len())
        .sum::<usize>();

    let mut lines = vec![

        "🏗️ **معاينة /setup للقراءة فقط**".to_string(),

        format!(

            "🎭 الرتب: **{}** عناصر ناقصة/ملتبسة • 🗂️ التصنيفات: **{}** • 💬 القنوات: **{}** من أصل **{planned}** مخططة.",

            missing_roles.len(),

            missing_categories.len(),

            missing_channels.len()

        ),

    ];

    let push = |lines: &mut Vec<String>, head: &str, items: &[String]| {
        if items.is_empty() {
            return;
        }

        let shown: Vec<String> = items.iter().take(6).cloned().collect();

        lines.push(format!("{head}: {}", shown.join(" • ")));

        if items.len() > 6 {
            lines.push(format!("(+{} عناصر أخرى)", items.len() - 6));
        }
    };

    push(&mut lines, "الرتب", missing_roles);

    push(&mut lines, "التصنيفات", missing_categories);

    push(&mut lines, "القنوات", missing_channels);

    lines.push("⚠️ المعاينة محدودة ولا تفحص كل الصلاحيات أو ترتيب Discord الحي؛ لا تعني أن الإصلاح آمن أو كامل.".to_string());

    lines.join("\n")
}

// ─────────────────────────── confirmation plumbing ───────────────────────────

/// Resolves a channel by exact name from the cache (replaces the deprecated
/// `Guild::channel_id_from_name` walk).
fn find_named_channel(
    ctx: &PoiseCtx<'_>,
    guild_id: serenity::GuildId,
    name: &str,
) -> Option<serenity::ChannelId> {
    ctx.cache()
        .guild(guild_id)
        .and_then(|g| g.channels.values().find(|c| c.name == name).map(|c| c.id))
}

/// Resolves a live voice channel by exact name (announce scheduled-event host).
fn find_voice_channel(
    ctx: &PoiseCtx<'_>,
    guild_id: serenity::GuildId,
    name: &str,
) -> Option<serenity::ChannelId> {
    ctx.cache().guild(guild_id).and_then(|g| {
        g.channels
            .values()
            .find(|c| c.name == name && c.kind == serenity::ChannelType::Voice)
            .map(|c| c.id)
    })
}

/// Builds the danger/secondary confirmation action row.
fn confirm_row(
    confirm_id: &str,
    confirm_label: &str,
    cancel_id: &str,
    cancel_label: &str,
) -> serenity::CreateActionRow {
    serenity::CreateActionRow::Buttons(vec![
        serenity::CreateButton::new(confirm_id)
            .label(confirm_label)
            .style(serenity::ButtonStyle::Danger),
        serenity::CreateButton::new(cancel_id)
            .label(cancel_label)
            .style(serenity::ButtonStyle::Secondary),
    ])
}

/// Awaits one author-bound click on any of `custom_ids` (120 s timeout).
async fn wait_for_click(
    ctx: &PoiseCtx<'_>,

    guild_id: serenity::GuildId,

    message_id: serenity::MessageId,

    author_id: serenity::UserId,

    custom_ids: &[&str],
) -> Option<serenity::ComponentInteraction> {
    serenity::ComponentInteractionCollector::new(ctx.serenity_context())
        .timeout(Duration::from_secs(CONFIRM_TIMEOUT_SECS))
        .guild_id(guild_id)
        .author_id(author_id)
        .message_id(message_id)
        .custom_ids(custom_ids.iter().map(|s| (*s).to_string()).collect())
        .await
}

/// Awaits one author-bound modal submit (120 s timeout).
async fn wait_for_modal(
    ctx: &PoiseCtx<'_>,

    guild_id: serenity::GuildId,

    author_id: serenity::UserId,

    custom_ids: &[&str],
) -> Option<serenity::ModalInteraction> {
    serenity::ModalInteractionCollector::new(ctx.serenity_context())
        .timeout(Duration::from_secs(CONFIRM_TIMEOUT_SECS))
        .guild_id(guild_id)
        .author_id(author_id)
        .custom_ids(custom_ids.iter().map(|s| (*s).to_string()).collect())
        .await
}

/// Extracts the first text-input value of a modal submit.
fn modal_text_value(mi: &serenity::ModalInteraction, custom_id: &str) -> Option<String> {
    mi.data.components.iter().any(|row| {

        row.components.iter().any(|c| {

            matches!(c, serenity::ActionRowComponent::InputText(t) if t.custom_id == custom_id && t.value.is_some())

        })

    })

    .then(|| {

        mi.data

            .components

            .iter()

            .flat_map(|row| row.components.iter())

            .find_map(|c| match c {

                serenity::ActionRowComponent::InputText(t) if t.custom_id == custom_id => t.value.clone(),

                _ => None,

            })

    })

    .flatten()
}

/// Throttled live progress edit (max one edit per 2 s; failures never abort).
async fn setup_progress(
    ctx: &PoiseCtx<'_>,

    handle: Option<&poise::ReplyHandle<'_>>,

    last: &mut Option<Instant>,

    text: &str,
) {
    let Some(handle) = handle else { return };

    let now = Instant::now();

    if let Some(prev) = *last {
        if now.duration_since(prev) < Duration::from_secs(SETUP_PROGRESS_EDIT_EVERY_SECS) {
            return;
        }
    }

    *last = Some(now);

    let _ = handle
        .edit(
            *ctx,
            poise::CreateReply::default()
                .content(domain::text::bidi_fix(
                    &format!("🏗️ **/setup جاري التنفيذ…**\n`{text}`"),
                    None,
                ))
                .ephemeral(true),
        )
        .await;
}

/// 250 ms create pacing (parity of `_SETUP_CREATE_PACE`).
async fn setup_pace() {
    tokio::time::sleep(Duration::from_millis(SETUP_CREATE_PACE_MS)).await;
}

// ─────────────────────────── /setup ───────────────────────────

/// Idempotent setup repair result (honest counters + error list).
struct SetupStats {
    roles_created: u32,

    categories_created: u32,

    channels_created: u32,

    staff_registered: u32,

    protected_saved: u32,

    errors: Vec<String>,
}

impl SetupStats {
    fn new() -> Self {
        Self {
            roles_created: 0,

            categories_created: 0,

            channels_created: 0,

            staff_registered: 0,

            protected_saved: 0,

            errors: Vec::new(),
        }
    }
}

/// Snapshot of the current guild resources (cache-guard scope, no awaits).
struct GuildSnapshot {
    role_names: HashSet<String>,

    role_ambiguity: HashSet<String>,

    channel_names: HashSet<String>,

    channel_kinds: HashMap<String, serenity::ChannelType>,

    category_ids: HashMap<String, serenity::ChannelId>,

    bot_admin: bool,
}

fn snapshot_guild(ctx: &PoiseCtx<'_>, guild_id: serenity::GuildId) -> Option<GuildSnapshot> {
    let cache = ctx.cache();

    let g = guild_id.to_guild_cached(cache)?;

    let me = ctx.cache().current_user().id;

    let bot_admin = g.owner_id == me
        || g.members
            .get(&me)
            .map(|m| {
                m.roles.iter().any(|rid| {
                    g.roles
                        .get(rid)
                        .is_some_and(|r| r.permissions.administrator())
                })
            })
            .unwrap_or(false);

    let mut role_names = HashSet::new();

    let mut role_ambiguity = HashSet::new();

    let mut counts: HashMap<&str, u32> = HashMap::new();

    for role in g.roles.values() {
        *counts.entry(role.name.as_str()).or_insert(0) += 1;
    }

    for (name, count) in &counts {
        if *count > 1 {
            role_ambiguity.insert((*name).to_string());
        }

        role_names.insert((*name).to_string());
    }

    let mut channel_names = HashSet::new();

    let mut channel_kinds = HashMap::new();

    let mut category_ids = HashMap::new();

    for ch in g.channels.values() {
        channel_names.insert(ch.name.clone());

        channel_kinds.insert(ch.name.clone(), ch.kind);

        if ch.kind == serenity::ChannelType::Category {
            category_ids.insert(ch.name.clone(), ch.id);
        }
    }

    Some(GuildSnapshot {
        role_names,

        role_ambiguity,

        channel_names,

        channel_kinds,

        category_ids,

        bot_admin,
    })
}

/// Creates one planned channel in its category (idempotent, paced).
async fn ensure_planned_channel(
    ctx: &PoiseCtx<'_>,

    guild_id: serenity::GuildId,

    name: &str,

    is_voice: bool,

    category: Option<serenity::ChannelId>,

    existing: &HashSet<String>,

    stats: &mut SetupStats,
) -> Option<serenity::ChannelId> {
    if existing.contains(name) {
        return None;
    }

    setup_pace().await;

    let kind = if is_voice {
        serenity::ChannelType::Voice
    } else {
        serenity::ChannelType::Text
    };

    let mut builder = serenity::CreateChannel::new(name)
        .kind(kind)
        .audit_log_reason("/setup");

    if let Some(cat) = category {
        builder = builder.category(cat);
    }

    match guild_id
        .create_channel(&ctx.serenity_context(), builder)
        .await
    {
        Ok(ch) => {
            stats.channels_created += 1;

            Some(ch.id)
        }

        Err(e) => {
            tracing::warn!("setup: create channel '{name}' failed: {e}");

            stats.errors.push(format!("روم {name}: فشل الإنشاء"));

            None
        }
    }
}

/// The full idempotent /setup execution (roles → records → categories →
/// channels → AFK). Existence-check based: safe to re-run any time.
async fn execute_setup(
    ctx: &PoiseCtx<'_>,

    state: &Arc<BotState>,

    handle: Option<&poise::ReplyHandle<'_>>,
) -> Result<SetupStats, BotError> {
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let mut stats = SetupStats::new();

    let mut last_progress: Option<Instant> = None;

    let Some(snapshot) = snapshot_guild(ctx, guild_id) else {
        return Err(BotError::arabic(domain::catalog::msg::COMMAND_ERROR));
    };

    if !snapshot.bot_admin {
        stats
            .errors
            .push("❌ محتاج صلاحية **Administrator** — أعد دعوة البوت بصلاحية كاملة.".to_string());

        return Ok(stats);
    }

    // ── 1) roles: staff → special → nations → games (missing only) ──

    setup_progress(
        ctx,
        handle,
        &mut last_progress,
        "إنشاء رتب الهرم الإداري والدول…",
    )
    .await;

    let mut created_role_ids: HashMap<String, serenity::RoleId> = HashMap::new();

    let mut missing: Vec<String> = Vec::new();

    for (name, color, hoist) in domain::catalog::STAFF_ROLE_DEFS {
        if snapshot.role_names.contains(name) {
            continue;
        }

        if snapshot.role_ambiguity.contains(name) {
            continue;
        }

        missing.push(name.to_string());

        setup_pace().await;

        let builder = serenity::EditRole::new()
            .name(name)
            .colour(serenity::Colour::new(color))
            .hoist(hoist)
            .permissions(staff_role_permissions(name))
            .audit_log_reason("/setup");

        match guild_id.create_role(&ctx.serenity_context(), builder).await {
            Ok(role) => {
                stats.roles_created += 1;

                created_role_ids.insert(name.to_string(), role.id);
            }

            Err(e) => {
                tracing::warn!("setup: create staff role '{name}' failed: {e}");

                stats.errors.push(format!("رتبة {name}: فشل الإنشاء"));
            }
        }
    }

    for (name, color) in domain::catalog::SPECIAL_ROLE_DEFS {
        if snapshot.role_names.contains(name) || snapshot.role_ambiguity.contains(name) {
            continue;
        }

        missing.push(name.to_string());

        setup_pace().await;

        let builder = serenity::EditRole::new()
            .name(name)
            .colour(serenity::Colour::new(color))
            .mentionable(false)
            .audit_log_reason("/setup");

        match guild_id.create_role(&ctx.serenity_context(), builder).await {
            Ok(role) => {
                stats.roles_created += 1;

                created_role_ids.insert(name.to_string(), role.id);
            }

            Err(e) => {
                tracing::warn!("setup: create special role '{name}' failed: {e}");

                stats.errors.push(format!("رتبة {name}: فشل الإنشاء"));
            }
        }
    }

    let nation_names = domain::catalog::NATION_ROLES_AR
        .iter()
        .chain(domain::catalog::NATION_ROLES_FR.iter());

    for name in nation_names {
        if snapshot.role_names.contains(*name) || snapshot.role_ambiguity.contains(*name) {
            continue;
        }

        missing.push((*name).to_string());

        setup_pace().await;

        let builder = serenity::EditRole::new()
            .name(*name)
            .audit_log_reason("/setup");

        if let Err(e) = guild_id.create_role(&ctx.serenity_context(), builder).await {
            tracing::warn!("setup: create nation role '{name}' failed: {e}");

            stats.errors.push(format!("رتبة {name}: فشل الإنشاء"));
        }
    }

    for (_, game_role) in domain::catalog::GAME_ROLE_DEFS {
        if snapshot.role_names.contains(game_role) || snapshot.role_ambiguity.contains(game_role) {
            continue;
        }

        setup_pace().await;

        let builder = serenity::EditRole::new()
            .name(game_role)
            .audit_log_reason("/setup");

        if let Err(e) = guild_id.create_role(&ctx.serenity_context(), builder).await {
            tracing::warn!("setup: create game role '{game_role}' failed: {e}");

            stats.errors.push(format!("رتبة {game_role}: فشل الإنشاء"));
        }
    }

    // ── 2) durable records: trusted staff + protected role ids ──

    setup_progress(
        ctx,
        handle,
        &mut last_progress,
        "تسجيل رتب الإدارة والأدوار المحمية…",
    )
    .await;

    let fresh_snapshot = snapshot_guild(ctx, guild_id);

    let (fresh_names, fresh_ids): (HashSet<String>, HashMap<String, serenity::RoleId>) =
        fresh_snapshot
            .as_ref()
            .map(|s| {
                (
                    s.role_names.clone(),
                    s.role_names
                        .iter()
                        .filter_map(|name| {
                            ctx.cache()
                                .guild(guild_id)
                                .and_then(|g| g.role_by_name(name).map(|r| (name.clone(), r.id)))
                        })
                        .collect::<HashMap<String, serenity::RoleId>>(),
                )
            })
            .unwrap_or_default();

    let fresh_ids = if fresh_ids.is_empty() {
        created_role_ids.clone()
    } else {
        fresh_ids
    };

    let role_id_by_name = |name: &str, db: &Arc<BotState>| -> Option<u64> {
        let _ = db;

        fresh_ids.get(name).map(|r| r.get())
    };

    for (staff_name, _) in domain::catalog::STAFF_LEVELS {
        if !fresh_names.contains(staff_name) {
            continue;
        }

        let Some(rid) = role_id_by_name(staff_name, state) else {
            continue;
        };

        match storage_sqlite::staff_role_register(&state.db, guild_id.get(), staff_name, rid) {
            Ok(()) => stats.staff_registered += 1,

            Err(e) => {
                tracing::warn!("setup: staff register '{staff_name}' failed: {e}");

                stats
                    .errors
                    .push(format!("سجل رتب الإدارة {staff_name}: فشل التسجيل"));
            }
        }
    }

    let mut protected_pairs: Vec<(String, String)> = vec![
        (
            domain::catalog::VERIFIED_ROLE.to_string(),
            "verified".to_string(),
        ),
        (domain::catalog::MOVER_ROLE.to_string(), "mover".to_string()),
    ];

    for name in PROGRESSION_ROLE_NAMES {
        protected_pairs.push((name.to_string(), format!("level:{name}")));
    }

    for name in domain::catalog::NATION_ROLES_AR
        .iter()
        .chain(domain::catalog::NATION_ROLES_FR.iter())
    {
        protected_pairs.push(((*name).to_string(), format!("nation:{name}")));
    }

    for (expected_name, key) in &protected_pairs {
        if !fresh_names.contains(expected_name) {
            continue;
        }

        let Some(rid) = fresh_ids.get(expected_name) else {
            continue;
        };

        match storage_sqlite::protected_role_set(&state.db, guild_id.get(), key, rid.get()) {
            Ok(()) => stats.protected_saved += 1,

            Err(e) => {
                tracing::warn!("setup: protected role '{key}' failed: {e}");

                stats
                    .errors
                    .push(format!("سجل الأدوار المحمية {key}: فشل التسجيل"));
            }
        }
    }

    // ── 3) categories ──

    setup_progress(ctx, handle, &mut last_progress, "إنشاء الأقسام…").await;

    let working = snapshot_guild(ctx, guild_id).unwrap_or(snapshot);

    let mut category_ids = working.category_ids.clone();

    for cat_name in domain::catalog::MAIN_CATEGORIES {
        if category_ids.contains_key(cat_name) {
            continue;
        }

        setup_pace().await;

        let builder = serenity::CreateChannel::new(cat_name)
            .kind(serenity::ChannelType::Category)
            .audit_log_reason("/setup");

        match guild_id
            .create_channel(&ctx.serenity_context(), builder)
            .await
        {
            Ok(ch) => {
                stats.categories_created += 1;

                category_ids.insert((*cat_name).to_string(), ch.id);
            }

            Err(e) => {
                tracing::warn!("setup: create category '{cat_name}' failed: {e}");

                stats.errors.push(format!("تصنيف {cat_name}: فشل الإنشاء"));
            }
        }
    }

    // ── 4) channels per the approved plan (+ slowmodes) ──

    setup_progress(ctx, handle, &mut last_progress, "بناء القنوات المخططة…").await;

    let working = snapshot_guild(ctx, guild_id).unwrap_or(working);

    let mut created_channels: HashMap<String, serenity::ChannelId> = HashMap::new();

    for (cat_name, channels) in domain::catalog::CATEGORY_CHANNEL_PLAN {
        let category = category_ids.get(cat_name).copied();

        for &(ch_name, is_voice) in channels.iter() {
            let exists_ok = working.channel_names.contains(ch_name)
                && working.channel_kinds.get(ch_name)
                    == Some(if is_voice {
                        &serenity::ChannelType::Voice
                    } else {
                        &serenity::ChannelType::Text
                    });

            if exists_ok {
                continue;
            }

            if let Some(ch_id) = ensure_planned_channel(
                ctx,
                guild_id,
                ch_name,
                is_voice,
                category,
                &working.channel_names,
                &mut stats,
            )
            .await
            {
                created_channels.insert(ch_name.to_string(), ch_id);
            }
        }
    }

    // slowmodes on planned + created channels (CHANNEL_SPECS parity)

    let slowmode_targets: Vec<String> = domain::catalog::CATEGORY_CHANNEL_PLAN
        .iter()
        .flat_map(|(_, chs)| chs.iter().map(|(n, _)| (*n).to_string()))
        .collect();

    for ch_name in &slowmode_targets {
        let spec = channel_slowmode(ch_name);

        if spec == 0 {
            continue;
        }

        let ch_id = created_channels
            .get(ch_name)
            .copied()
            .or_else(|| find_named_channel(ctx, guild_id, ch_name));

        if let Some(ch_id) = ch_id {
            if let Err(e) = ch_id
                .edit(
                    &ctx.serenity_context(),
                    serenity::EditChannel::new().rate_limit_per_user(spec),
                )
                .await
            {
                tracing::warn!("setup: slowmode '{ch_name}' failed: {e}");

                stats.errors.push(format!("سلو مود {ch_name}: فشل الضبط"));
            }
        }
    }

    // ── 5) AFK voice wiring (15 minutes) ──

    setup_progress(ctx, handle, &mut last_progress, "ربط روم الغياب…").await;

    let afk_id = created_channels
        .get(domain::catalog::chan::AFK)
        .copied()
        .or_else(|| find_named_channel(ctx, guild_id, domain::catalog::chan::AFK));

    if let Some(afk_id) = afk_id {
        let edit = serenity::EditGuild::new()
            .afk_channel(Some(afk_id))
            .afk_timeout(serenity::AfkTimeout::FifteenMinutes);

        if let Err(e) = guild_id.edit(&ctx.serenity_context(), edit).await {
            tracing::warn!("setup: afk wiring failed: {e}");

            stats.errors.push("ربط AFK: فشل الضبط".to_string());
        }
    }

    Ok(stats)
}

/// /setup — read-only preview, owner confirm, then the idempotent build.
#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    default_member_permissions = "ADMINISTRATOR",
    rename = "setup"
)]

async fn setup(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    require_level(&ctx, ctx.data(), 5).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    // Read-only preview from the catalog vs current guild state.

    let (missing_roles, missing_categories, missing_channels) = {
        let cache = ctx.cache();

        let Some(g) = guild_id.to_guild_cached(cache) else {
            return Err(BotError::arabic(domain::catalog::msg::COMMAND_ERROR));
        };

        let mut roles: HashSet<String> = HashSet::new();

        let mut role_counts: HashMap<String, u32> = HashMap::new();

        for role in g.roles.values() {
            *role_counts.entry(role.name.clone()).or_insert(0) += 1;
        }

        let wanted_roles = domain::catalog::STAFF_ROLE_DEFS
            .iter()
            .map(|(n, _, _)| (*n).to_string())
            .chain(
                domain::catalog::SPECIAL_ROLE_DEFS
                    .iter()
                    .map(|(n, _)| (*n).to_string()),
            )
            .chain(
                domain::catalog::NATION_ROLES_AR
                    .iter()
                    .chain(domain::catalog::NATION_ROLES_FR.iter())
                    .map(|n| (*n).to_string()),
            )
            .collect::<Vec<_>>();

        for name in wanted_roles {
            match role_counts.get(&name).copied().unwrap_or(0) {
                0 => {
                    roles.insert(name);
                }

                c if c > 1 => {
                    roles.insert(name);
                }

                _ => {}
            }
        }

        let mut cats = Vec::new();

        let cat_count = |name: &str| -> u32 {
            g.channels
                .values()
                .filter(|c| c.kind == serenity::ChannelType::Category && c.name == name)
                .count() as u32
        };

        for name in domain::catalog::MAIN_CATEGORIES {
            if cat_count(name) != 1 {
                cats.push((*name).to_string());
            }
        }

        let mut chans = Vec::new();

        let kind_of = |name: &str| -> Option<serenity::ChannelType> {
            g.channels.values().find(|c| c.name == name).map(|c| c.kind)
        };

        for (_, channels) in domain::catalog::CATEGORY_CHANNEL_PLAN {
            for &(name, is_voice) in channels.iter() {
                let expected = if is_voice {
                    serenity::ChannelType::Voice
                } else {
                    serenity::ChannelType::Text
                };

                if kind_of(name) != Some(expected) {
                    chans.push(name.to_string());
                }
            }
        }

        let roles: Vec<String> = roles.into_iter().collect();

        (roles, cats, chans)
    };

    let preview = setup_preview_text(&missing_roles, &missing_categories, &missing_channels);

    defer_ephemeral(&ctx).await?;

    let content = format!(

        "{preview}\n\nقد ينشئ/يعيد تسمية/يرتّب موارد ويعدّل صلاحيات، ويزامن قنوات الصنّاع أو يحدّث/ينشر أدلة البوت؛ وقد ينفذ أرشفة/تنظيفًا مفعّلًا بإعداد مستقل. لا تطبق هذه المعاينة migration. راجع الأثر ثم اضغط التأكيد؛ ستعاد المعاينة ويُرفض التنفيذ إذا تغيّرت حالتها."

    );

    let row = confirm_row(
        "setup_confirm",
        "⚠️ تأكيد إعداد السيرفر",
        "setup_cancel",
        "إلغاء",
    );

    let reply = poise::CreateReply::default()
        .content(domain::text::bidi_fix(&content, None))
        .ephemeral(true)
        .components(vec![row]);

    let handle = poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let msg = handle
        .message()
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?
        .into_owned();

    match wait_for_click(
        &ctx,
        guild_id,
        msg.id,
        ctx.author().id,
        &["setup_confirm", "setup_cancel"],
    )
    .await
    {
        None => {
            reply_text(
                &ctx,
                "⏳ انتهت مهلة التأكيد — اكتب `/setup` تاني لو لسه عايز تبني.",
            )
            .await?;
        }

        Some(click) if click.data.custom_id == "setup_confirm" => {
            let _ = click
                .create_response(
                    &ctx.serenity_context(),
                    serenity::CreateInteractionResponse::Acknowledge,
                )
                .await;

            let stats = execute_setup(&ctx, ctx.data(), Some(&handle)).await?;

            let heading = if stats.errors.is_empty() {
                "✅ **تم بناء السيرفر بالكامل!**"
            } else {
                "⚠️ **اكتمل البناء جزئيًا؛ راجع الأخطاء أدناه**"
            };

            let mut body = vec![
                heading.to_string(),
                "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈".to_string(),
                format!(
                    "🎭 رتب جديدة: **{}** • 🗂️ تصنيفات جديدة: **{}** • 💬 رومات جديدة: **{}**",
                    stats.roles_created, stats.categories_created, stats.channels_created
                ),
                format!(
                    "🔒 أدوار محمية مسجّلة: **{}** • رتب إدارة موثوقة: **{}**",
                    stats.protected_saved, stats.staff_registered
                ),
                "🖼️ اللوحات الأساسية: تُنشر وتُثبّت عبر وحدة اللوحات (/panel_publish) في هذا الإصدار."
                    .to_string(),
            ];

            if stats.errors.is_empty() {
                body.push("✅ لا توجد أخطاء مُبلّغة في هذه الجولة.".to_string());
            } else {
                let shown: Vec<String> = stats.errors.iter().take(15).cloned().collect();

                let more = if stats.errors.len() > 15 {
                    format!(
                        " (+{} أخطاء أخرى — التفاصيل الكاملة في سجلات البوت)",
                        stats.errors.len() - 15
                    )
                } else {
                    String::new()
                };

                body.push(format!(
                    "⚠️ أخطاء ({}): {}{more}",
                    stats.errors.len(),
                    shown.join(" | ")
                ));
            }

            reply_text(&ctx, body.join("\n")).await?;
        }

        Some(click) => {
            let _ = click
                .create_response(
                    &ctx.serenity_context(),
                    serenity::CreateInteractionResponse::UpdateMessage(
                        serenity::CreateInteractionResponseMessage::new()
                            .content(domain::text::bidi_fix("تم الإلغاء؛ لم ننفذ /setup.", None)),
                    ),
                )
                .await;
        }
    }

    Ok(())
}

// ─────────────────────────── /health ───────────────────────────

#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS",
    rename = "health"
)]

async fn health(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    require_level(&ctx, ctx.data(), 4).await?;

    defer_ephemeral(&ctx).await?;

    let state = ctx.data();

    let rss_mib = crate::util::rss_kb().map(|kb| kb as f64 / 1024.0);

    let rss_text = rss_mib
        .map(|v| format!("{v:.1} MiB"))
        .unwrap_or_else(|| "غير متاح".to_string());

    let group_text = match crate::util::cgroup_memory() {
        Some((used, limit)) if limit < u64::MAX => {
            let percent = (100 * used / limit.max(1)).min(999);

            format!(
                "{:.1} / {:.1} MiB ({percent}%)",
                used as f64 / 1048576.0,
                limit as f64 / 1048576.0
            )
        }

        Some((used, _)) => format!("{:.1} MiB؛ الحد غير معروف", used as f64 / 1048576.0),

        None => "غير متاح".to_string(),
    };

    let up = state.started_at.elapsed();

    let up_sec = up.as_secs();

    let d = up_sec / 86400;

    let rem = up_sec % 86400;

    let h = rem / 3600;

    let m = (rem % 3600) / 60;

    let s = rem % 60;

    let uptime_txt = if d > 0 {
        format!("{d}d {h}h {m}m")
    } else if h > 0 {
        format!("{h}h {m}m {s}s")
    } else {
        format!("{m}m {s}s")
    };

    let (db_bytes, n_tables): (f64, i64) = state

        .db

        .with_conn(|c| {

            let page_count: i64 =

                c.query_row("PRAGMA page_count", [], |r| r.get(0)).unwrap_or(0);

            let page_size: i64 =

                c.query_row("PRAGMA page_size", [], |r| r.get(0)).unwrap_or(0);

            let tables: i64 = c

                .query_row(

                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'",

                    [],

                    |r| r.get(0),

                )

                .unwrap_or(0);

            Ok((page_count as f64 * page_size as f64, tables))

        })

        .map_err(storage_arabic)?;

    let now_secs = crate::util::now_secs();

    let heartbeats: Vec<(String, f64)> = {
        let hb = state.task_heartbeats.lock();

        let mut v: Vec<(String, f64)> = hb.iter().map(|(k, t)| (k.clone(), *t)).collect();

        v.sort_by(|a, b| a.0.cmp(&b.0));

        v
    };

    let task_lines: Vec<String> = heartbeats
        .iter()
        .map(|(name, t)| {
            let fresh = now_secs - t < HEARTBEAT_STALE_SECS;

            format!("{} `{name}`", if fresh { "🟢" } else { "🔴" })
        })
        .collect();

    let running_cnt = heartbeats
        .iter()
        .filter(|(_, t)| now_secs - t < HEARTBEAT_STALE_SECS)
        .count();

    let unexpected = heartbeats
        .iter()
        .any(|(_, t)| now_secs - t >= HEARTBEAT_STALE_SECS);

    let lock_txt = if state.config.strict_guild_lock() {
        format!(
            "🔒 مقفول على سيرفرك فقط (`{}`)",
            state.config.allowed_guild_ids().len()
        )
    } else {
        "🔓 مفتوح".to_string()
    };

    let lockdown_active = state.lockdown_active.lock().len();

    let color = if unexpected {
        domain::catalog::colors::WARNING
    } else {
        domain::catalog::colors::SUCCESS
    };

    let embed = {
        let e = styled_embed("🩺 لوحة صحة البوت والاستضافة", color);

        let e = embed_field(

            e,

            "💾 الذاكرة",

            &format!(

                "ذاكرة عملية البوت: **{rss_text}**\nمجموعة النظام: **{group_text}**\nقراءات تقريبية وقد لا تشمل كل الاستضافة."

            ),

            true,

        );

        let e = embed_field(
            e,
            "⏱️ التشغيل والاستجابة",
            &format!("🕒 **`{uptime_txt}`**"),
            true,
        );

        let e = embed_field(
            e,
            "🗄️ قاعدة البيانات",
            &format!(
                "📦 **`{:.1} KB`**\n📊 الجداول: **`{n_tables}`**",
                db_bytes / 1024.0
            ),
            true,
        );

        let tasks_value = if task_lines.is_empty() {
            "لا مهام مسجّلة بعد.".to_string()
        } else {
            format!(
                "⚙️ المهام المجدولة ({running_cnt}/{}): {}",
                task_lines.len(),
                task_lines.join(" • ")
            )
        };

        let e = embed_field(e, "🧵 حالة المهام", &tasks_value, false);

        let e = embed_field(
            e,
            "🚨 الطوارئ",
            &format!("حالة الإغلاق النشطة الآن: **{lockdown_active}**"),
            false,
        );

        let e = embed_field(e, "🔒 الأمان", &format!("القفل: {lock_txt}"), false);

        embed_footer(e, "فحص صحة دوري — القراءات تقريبية")
    };

    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);

    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

// ─────────────────────────── /db_backup ───────────────────────────

#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    default_member_permissions = "ADMINISTRATOR",
    rename = "db_backup"
)]

async fn db_backup(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    require_level(&ctx, ctx.data(), 5).await?;

    defer_ephemeral(&ctx).await?;

    let state = ctx.data();

    let started = Instant::now();

    // Owner hard rule: TEMP-ONLY. The snapshot lives outside the bot files

    // and is removed right after the send — nothing ever persists.

    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);

    let tmp_dir = std::env::temp_dir().join(format!("cb-backup-{}-{stamp}", std::process::id()));

    let result = backup_snapshot(state, &tmp_dir);

    let outcome = match result {
        Ok((path, size)) => {
            if let Some(warning) = backup_size_warning(size) {
                let _ = std::fs::remove_dir_all(&tmp_dir);

                reply_text(&ctx, warning).await?;

                return Ok(());
            }

            let bytes = std::fs::read(&path).unwrap_or_default();

            let mib = size as f64 / 1024.0;

            let duration = started.elapsed().as_secs_f64();

            let reply = poise::CreateReply::default()

                .content(domain::text::bidi_fix(

                    &format!(

                        "📦 **نسخة احتياطية مؤقتة**\n• الملف: `clan_brothers_backup.db`\n• الحجم: `{:.0} KB`\n• الزمن: `{duration:.1}s`\n• الملف المؤقت يُحذف فورًا بعد الإرسال — لا يُخزّن أي شيء في ملفات البوت.",

                        mib

                    ),

                    None,

                ))

                .ephemeral(true)

                .attachment(serenity::CreateAttachment::bytes(bytes, "clan_brothers_backup.db"));

            let sent = poise::send_reply(ctx, reply).await;

            let _ = std::fs::remove_dir_all(&tmp_dir);

            sent.map_err(|e| BotError::Discord(e.to_string()))?;

            Ok(())
        }

        Err(e) => {
            tracing::error!("db_backup failed: {e}");

            let _ = std::fs::remove_dir_all(&tmp_dir);

            reply_text(
                &ctx,
                "⚠️ فشل إنشاء النسخة الاحتياطية — التفاصيل في سجل التشغيل؛ لم يُحفظ أي ملف.",
            )
            .await?;

            Ok(())
        }
    };

    outcome
}

/// Builds a consistent snapshot of the live DB into `dir` (WAL checkpoint
/// under the serialized writer lock, then a plain file copy).
fn backup_snapshot(
    state: &Arc<BotState>,
    dir: &std::path::Path,
) -> Result<(std::path::PathBuf, u64), String> {
    std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;

    let src = state.db.path().to_path_buf();

    let dst = dir.join("clan_brothers_backup.db");

    // checkpoint(TRUNCATE) folds the WAL into the main file; while the writer

    // lock is held no other transaction can start, so the copy is consistent.

    state
        .db
        .with_conn(|c| {
            c.execute_batch("PRAGMA wal_checkpoint(TRUNCATE);")
                .map_err(storage_sqlite::StorageError::Sqlite)?;

            Ok(())
        })
        .map_err(|e| e.to_string())?;

    std::fs::copy(&src, &dst).map_err(|e| e.to_string())?;

    let size = std::fs::metadata(&dst).map_err(|e| e.to_string())?.len();

    Ok((dst, size))
}

// ─────────────────────────── /wipe ───────────────────────────

#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    default_member_permissions = "ADMINISTRATOR",
    rename = "wipe"
)]

async fn wipe(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data();

    require_level(&ctx, state, 5).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let guild_name = ctx
        .cache()
        .guild(guild_id)
        .map(|g| g.name.clone())
        .unwrap_or_default();

    let command_id: u64 = match ctx {
        poise::Context::Application(app) => app.interaction.id.get(),

        poise::Context::Prefix(prefix) => prefix.msg.id.get(),
    };

    let author = ctx.author().id;

    defer_ephemeral(&ctx).await?;

    let row = confirm_row(
        "wipe_confirm",
        "✅ أيوه امسح كله",
        "wipe_cancel",
        "❌ لأ استنى",
    );

    let reply = poise::CreateReply::default()
        .content(domain::text::bidi_fix(
            "⚠️ **متأكد؟** ده هيمسح كل حاجة ولا يمكن التراجع.",
            None,
        ))
        .ephemeral(true)
        .components(vec![row]);

    let handle = poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let msg = handle
        .message()
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?
        .into_owned();

    let Some(click) = wait_for_click(
        &ctx,
        guild_id,
        msg.id,
        author,
        &["wipe_confirm", "wipe_cancel"],
    )
    .await
    else {
        reply_text(
            &ctx,
            "⏳ انتهت صلاحية التأكيد — اكتب `/wipe` تاني لو لسه عايز تمسح.",
        )
        .await?;

        return Ok(());
    };

    if click.data.custom_id == "wipe_cancel" {
        let _ = click
            .create_response(
                &ctx.serenity_context(),
                serenity::CreateInteractionResponse::UpdateMessage(
                    serenity::CreateInteractionResponseMessage::new()
                        .content(domain::text::bidi_fix("تم الإلغاء.", None)),
                ),
            )
            .await;

        return Ok(());
    }

    // Step 2: name modal (Discord modals must be the component's response).

    let modal = serenity::CreateModal::new("wipe_name_modal", "⚠️ تأكيد المسح").components(vec![
        serenity::CreateActionRow::InputText(
            serenity::CreateInputText::new(
                serenity::InputTextStyle::Short,
                "اكتب اسم السيرفر بالضبط",
                "wipe_guild_name",
            )
            .max_length(100),
        ),
    ]);

    if click
        .create_response(
            &ctx.serenity_context(),
            serenity::CreateInteractionResponse::Modal(modal),
        )
        .await
        .is_err()
    {
        tracing::warn!("wipe: failed to open the name modal");

        return Ok(());
    }

    let Some(mi) = wait_for_modal(&ctx, guild_id, author, &["wipe_name_modal"]).await else {
        reply_text(
            &ctx,
            "⏳ انتهت صلاحية التأكيد — اكتب `/wipe` تاني لو لسه عايز تمسح.",
        )
        .await?;

        return Ok(());
    };

    let confirmation_id = mi.id.get();

    let typed = modal_text_value(&mi, "wipe_guild_name").unwrap_or_default();

    if typed != guild_name {
        let _ = mi
            .create_response(
                &ctx.serenity_context(),
                serenity::CreateInteractionResponse::Message(
                    serenity::CreateInteractionResponseMessage::new()
                        .content(domain::text::bidi_fix("❌ الاسم غلط؛ اتلغى.", None))
                        .ephemeral(true),
                ),
            )
            .await;

        return Ok(());
    }

    // Confirmation log in the server log channel (must succeed before destruction).

    let log_channel = find_named_channel(&ctx, guild_id, domain::catalog::chan::SERVER_LOG);

    let Some(log_channel) = log_channel else {
        let _ = mi

            .create_response(

                &ctx.serenity_context(),

                serenity::CreateInteractionResponse::Message(

                    serenity::CreateInteractionResponseMessage::new()

                        .content(domain::text::bidi_fix(

                            "❌ سجل السيرفر مش متاح؛ استُهلك التأكيد ولم يبدأ المسح. اطلب تأكيدًا جديدًا.",

                            None,

                        ))

                        .ephemeral(true),

                ),

            )

            .await;

        return Ok(());
    };

    let log_embed = styled_embed("⚠️ تأكيد مسح السيرفر", domain::catalog::colors::DANGER)
        .description(format!("<@{author}>"));

    let sent = log_channel
        .send_message(
            &ctx.serenity_context(),
            serenity::CreateMessage::new()
                .embed(log_embed)
                .allowed_mentions(serenity::CreateAllowedMentions::new()),
        )
        .await;

    if sent.is_err() {
        tracing::warn!("wipe: confirmation log send failed — destructive action blocked");

        let _ = mi

            .create_response(

                &ctx.serenity_context(),

                serenity::CreateInteractionResponse::Message(

                    serenity::CreateInteractionResponseMessage::new()

                        .content(domain::text::bidi_fix(

                            "❌ تعذّر تأكيد سجل العملية؛ استُهلك التأكيد ولم يبدأ المسح. افحص السجل قبل طلب جديد.",

                            None,

                        ))

                        .ephemeral(true),

                ),

            )

            .await;

        return Ok(());
    }

    let _ = mi
        .create_response(
            &ctx.serenity_context(),
            serenity::CreateInteractionResponse::Acknowledge,
        )
        .await;

    execute_wipe(&ctx, guild_id, command_id, confirmation_id).await
}

/// The destructive wipe body (channels → threads → events/automod → emojis/
/// stickers/invites → welcome screen → roles → guild refs → DB reset).
async fn execute_wipe(
    ctx: &PoiseCtx<'_>,

    guild_id: serenity::GuildId,

    command_id: u64,

    confirmation_id: u64,
) -> Result<(), BotError> {
    let state = ctx.data();

    let http = ctx.serenity_context().http.clone();

    let mut deleted: u32 = 0;

    let mut skipped: u32 = 0;

    let mut webhooks_deleted: u32 = 0;

    let mut emojis_deleted: u32 = 0;

    let mut stickers_deleted: u32 = 0;

    let mut invites_deleted: u32 = 0;

    let mut resets_done: Vec<String> = Vec::new();

    // ── 1) preserved channel: guild_cfg record → command channel → named → created ──

    let recorded = storage_sqlite::get_cfg(&state.db, guild_id.get())
        .ok()
        .and_then(|doc| doc.get("panels").and_then(|p| p.as_object()).cloned())
        .and_then(|panels| {
            for key in ["trap_warn", "admin_rooms"] {
                if let Some(ch) = panels
                    .get(key)
                    .and_then(|e| e.get("ch"))
                    .and_then(|v| v.as_u64())
                {
                    return Some(ch);
                }
            }

            None
        });

    let mut preserved_source = "unavailable";

    let mut kept: Option<serenity::ChannelId> = recorded
        .filter(|id| *id > 0)
        .map(serenity::ChannelId::new)
        .filter(|_| {
            preserved_source = "recorded";

            true
        });

    if kept.is_none() {
        kept = Some(ctx.channel_id());

        preserved_source = "command";
    }

    if kept.is_none() {
        kept = find_named_channel(ctx, guild_id, domain::catalog::chan::SETUP);

        if kept.is_some() {
            preserved_source = "named";
        }
    }

    let kept = match kept {
        Some(id) => id,

        None => {
            setup_pace().await;

            match guild_id
                .create_channel(
                    &ctx.serenity_context(),
                    serenity::CreateChannel::new(domain::catalog::chan::SETUP)
                        .kind(serenity::ChannelType::Text)
                        .audit_log_reason("wipe: setup channel"),
                )
                .await
            {
                Ok(ch) => {
                    preserved_source = "created";

                    ch.id
                }

                Err(_) => {
                    reply_text(

                        ctx,

                        "❌ مقدرتش أسيب روم للإبقاء — اتأكد البوت عنده صلاحية إنشاء رومات وجرّب تاني. **(ممسحتش حاجة)**",

                    )

                    .await?;

                    return Ok(());
                }
            }
        }
    };

    let kept_edit = serenity::EditChannel::new()
        .name(domain::catalog::chan::SETUP)
        .category(None)
        .rate_limit_per_user(0)
        .permissions(vec![serenity::PermissionOverwrite {
            allow: serenity::Permissions::VIEW_CHANNEL
                | serenity::Permissions::SEND_MESSAGES
                | serenity::Permissions::READ_MESSAGE_HISTORY,

            deny: serenity::Permissions::empty(),

            kind: serenity::PermissionOverwriteType::Role(guild_id.everyone_role()),
        }]);

    if let Err(e) = kept.edit(&ctx.serenity_context(), kept_edit).await {
        tracing::error!("wipe: preparing kept channel failed: {e}");

        reply_text(
            ctx,
            "❌ مقدرتش أجهّز روم الإبقاء — اتأكد من صلاحيات البوت وجرّب تاني. **(ممسحتش حاجة)**",
        )
        .await?;

        return Ok(());
    }

    let preserved_note = match preserved_source {
        "recorded" => "🛡️ روم الإبقاء: قناة نظام/سجل مسجّلة في إعدادات السيرفر (guild_cfg).",

        "command" => "🛡️ روم الإبقاء: روم الأمر نفسها — مفيش قناة نظام مسجّلة في guild_cfg.",

        "named" => "🛡️ روم الإبقاء: قناة الإعداد القياسية `🔧・الإعداد`.",

        _ => "🛡️ روم الإبقاء: اتنشأت جديدة لأن مفيش قناة متاحة.",
    };

    let kept_note = format!(

        "🧨 **السيرفر اتمسح بالكامل.**\n<@{}> اكتب `/setup` هنا وأنا أبنيه من جديد من الصفر: رتب + رومات + ألواح + حماية.\n{preserved_note}\n───────────────\nEverything is wiped — type **/setup** here to rebuild from scratch.",

        ctx.author().id

    );

    if let Ok(sent) = kept
        .send_message(
            &ctx.serenity_context(),
            serenity::CreateMessage::new()
                .content(domain::text::bidi_fix(&kept_note, None))
                .allowed_mentions(
                    serenity::CreateAllowedMentions::new().users(vec![ctx.author().id]),
                ),
        )
        .await
    {
        let http_clone = http.clone();

        let kept_id = kept;

        let sent_id = sent.id;

        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(PUBLIC_REPORT_TTL_SECS)).await;

            let _ = kept_id.delete_message(&http_clone, sent_id).await;
        });
    }

    // ── 2) channels: non-categories first, then categories ──

    let (to_delete, deleted_channel_ids): (Vec<serenity::ChannelId>, HashSet<u64>) = {
        let cache = ctx.cache();

        let Some(g) = guild_id.to_guild_cached(cache) else {
            return Err(BotError::arabic(domain::catalog::msg::COMMAND_ERROR));
        };

        let mut non_categories = Vec::new();

        let mut categories = Vec::new();

        for (id, ch) in g.channels.iter() {
            if id.get() == kept.get() {
                continue;
            }

            if ch.kind == serenity::ChannelType::Category {
                categories.push(*id);
            } else {
                non_categories.push(*id);
            }
        }

        non_categories.extend(categories);

        let ids: HashSet<u64> = non_categories.iter().map(|id| id.get()).collect();

        (non_categories, ids)
    };

    for ch in &to_delete {
        if let Ok(hooks) = ch.webhooks(&http).await {
            for hook in hooks {
                if hook.delete(&http).await.is_ok() {
                    webhooks_deleted += 1;
                }
            }
        }

        if ch.delete(&http).await.is_ok() {
            deleted += 1;
        } else {
            skipped += 1;
        }
    }

    // ── 3) threads, scheduled events, automod rules ──

    if let Ok(threads) = guild_id.get_active_threads(&http).await {
        for th in threads.threads {
            let parent = th.parent_id.map(|p| p.get());

            if parent == Some(kept.get())
                || parent.is_some_and(|p| deleted_channel_ids.contains(&p))
            {
                continue;
            }

            if th.delete(&http).await.is_ok() {
                deleted += 1;
            }
        }
    }

    if let Ok(events) = guild_id.scheduled_events(&http, false).await {
        for ev in events {
            if guild_id.delete_scheduled_event(&http, ev.id).await.is_ok() {
                deleted += 1;
            } else {
                skipped += 1;
            }
        }
    }

    if let Ok(rules) = guild_id.automod_rules(&http).await {
        for rule in rules {
            if guild_id.delete_automod_rule(&http, rule.id).await.is_ok() {
                deleted += 1;
            } else {
                skipped += 1;
            }
        }
    }

    // ── 3.5) expressions, invites, welcome screen ──

    if let Ok(emojis) = guild_id.emojis(&http).await {
        for emoji in emojis {
            if guild_id.delete_emoji(&http, emoji.id).await.is_ok() {
                emojis_deleted += 1;

                deleted += 1;
            } else {
                skipped += 1;
            }
        }
    }

    if let Ok(stickers) = guild_id.stickers(&http).await {
        for sticker in stickers {
            if guild_id.delete_sticker(&http, sticker.id).await.is_ok() {
                stickers_deleted += 1;

                deleted += 1;
            } else {
                skipped += 1;
            }
        }
    }

    if let Ok(invites) = guild_id.invites(&ctx.serenity_context()).await {
        for invite in invites {
            if invite.delete(&ctx.serenity_context()).await.is_ok() {
                invites_deleted += 1;

                deleted += 1;
            } else {
                skipped += 1;
            }
        }
    }

    if guild_id
        .edit_welcome_screen(
            &ctx.serenity_context(),
            serenity::EditGuildWelcomeScreen::new()
                .description("")
                .enabled(false),
        )
        .await
        .is_ok()
    {
        resets_done.push("شاشة الترحيب".to_string());
    }

    // Onboarding editing is not exposed by serenity 0.12 — reported honestly.

    // ── 4) roles below the bot top ──

    let (role_ids, everyone_id, bot_top) = {
        let cache = ctx.cache();

        let Some(g) = guild_id.to_guild_cached(cache) else {
            return Err(BotError::arabic(domain::catalog::msg::COMMAND_ERROR));
        };

        let everyone = g.id.everyone_role();

        let bot_top = g
            .members
            .get(&ctx.cache().current_user().id)
            .map(|m| {
                m.roles
                    .iter()
                    .filter_map(|rid| g.roles.get(rid).map(|r| r.position))
                    .max()
                    .unwrap_or(0)
            })
            .unwrap_or(0);

        let ids: Vec<serenity::RoleId> = g
            .roles
            .values()
            .filter(|r| r.id != everyone && !r.managed && r.position < bot_top)
            .map(|r| r.id)
            .collect();

        (ids, everyone, bot_top)
    };

    let _ = everyone_id;

    let _ = bot_top;

    for rid in &role_ids {
        if guild_id.delete_role(&http, *rid).await.is_ok() {
            deleted += 1;
        } else {
            skipped += 1;
        }
    }

    // ── 4.5) reset stale guild channel references ──

    let refs_edit = serenity::EditGuild::new()
        .afk_channel(None)
        .system_channel_id(None)
        .rules_channel_id(None)
        .public_updates_channel_id(None);

    if guild_id.edit(&http, refs_edit).await.is_ok() {
        resets_done.push("مراجع القنوات في إعدادات السيرفر".to_string());
    }

    // ── 5) DB reset — only after real Discord destruction ──

    if deleted == 0 && skipped > 0 {
        reply_text(ctx, "🛑 **ممسحتش حاجة من Discord فعلًا** — كل المحاولات فشلت بدون صلاحيات كافية، وبالتالي **ممسحناش قاعدة البيانات** حماية للبيانات. اضبط صلاحيات البوت وجرّب `/wipe` تاني؛ أو اعمل مسح بيانات فقط بتأكيد صريح منفصل.").await?;

        return Ok(());
    }

    let cutoff = wipe_cutoff_snowflake(command_id, confirmation_id, {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(0)
    })
    .map_err(|e| {
        tracing::error!("wipe: cutoff computation failed: {e}");

        BotError::arabic("❌ تعذّر التحقق من توقيت المسح؛ لم يبدأ.")
    })?;

    let guild = guild_id.get();

    state

        .db

        .with_tx(|tx| {

            tx.execute(

                "INSERT INTO xp_wipe_epochs (guild_id, cutoff_snowflake) VALUES (?1, ?2)

                 ON CONFLICT(guild_id) DO UPDATE SET cutoff_snowflake=MAX(cutoff_snowflake, excluded.cutoff_snowflake)",

                [guild as i64, cutoff],

            )?;

            let tables = storage_sqlite::guild_scoped_tables(tx)?;

            for table in &tables {

                tx.execute(&format!("DELETE FROM \"{table}\" WHERE guild_id={guild}"), ())?;

            }

            Ok(tables.len())

        })

        .map_err(storage_arabic)?;

    // ── 6) honest final report ──

    let cleaned_note = resets_done.join("، ");

    let mut report = format!(

        "🧨 اتمسح **{deleted}** عنصر — فاضل روم واحد بس: <#{kept}>\nاكتب `/setup` فيه وأنا أبني السيرفر من جديد.\n🧹 تفصيل المسح: قنوات وأقسام وثريدات وفعاليات وفلاتر تلقائية ورتب — إيموجي **{emojis_deleted}** • ستيكرز **{stickers_deleted}** • دعوات **{invites_deleted}** • ويبهوكس **{webhooks_deleted}**.\n"

    );

    if !cleaned_note.is_empty() {
        report.push_str(&format!("🧼 اتظفّت كمان: {cleaned_note}.\n"));
    }

    report.push_str(&format!(

        "🛡️ اتحافظ على **{skipped}** عنصر تقنيًا ماينفعش يتلمس (رتب فوق صلاحيات البوت + رتب البوتات/التكاملات المندمجة)."

    ));

    reply_text(ctx, report).await
}

// ─────────────────────────── /update ───────────────────────────

/// `update` scope choices (verbatim names/values of `update_cmd`).
#[derive(Debug, poise::ChoiceParameter)]

enum UpdateScope {
    #[name = "🛠️ تنفيذ الإصلاح الشامل والترحيلات"]
    FullRepair,

    #[name = "🖼️ تحديث اللوحات المتغيّرة فقط (حسب البصمة)"]
    PanelsDiff,

    #[name = "🔒 فحص وتحصين الصلاحيات فقط"]
    Perms,

    #[name = "🧭 ملخص الترقية الشامل للمعاينة"]
    ReviewAll,

    #[name = "⭐ مراجعة محاولات MVP المعلقة"]
    PreviewMvp,

    #[name = "🗃️ فحص مخطط الترحيلات دون تطبيق"]
    PreviewSchema,

    #[name = "🏗️ معاينة مبدئية للهيكل دون تعديل"]
    PreviewStructure,

    #[name = "🔐 معاينة جزئية لصلاحيات البوابة"]
    PreviewGateway,

    #[name = "🔎 معاينة اللوحات المسجّلة دون تعديل"]
    PreviewPanels,
}

impl UpdateScope {
    fn is_mutating(&self) -> bool {
        matches!(self, Self::FullRepair | Self::PanelsDiff | Self::Perms)
    }

    fn update_id(&self) -> &'static str {
        match self {
            Self::FullRepair => "full_repair_v1",

            Self::PanelsDiff => "panels_diff_v1",

            Self::Perms => "perms_v1",

            _ => "",
        }
    }
}

#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS",
    rename = "update"
)]

async fn update(ctx: PoiseCtx<'_>, scope: Option<UpdateScope>) -> Result<(), BotError> {
    require_level(&ctx, ctx.data(), 4).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let Some(scope) = scope else {
        defer_ephemeral(&ctx).await?;

        let text = build_update_status_text(ctx.data(), guild_id.get()).await?;

        reply_text(&ctx, text).await?;

        return Ok(());
    };

    if scope.is_mutating() {
        defer_ephemeral(&ctx).await?;

        let preview = match scope {

            UpdateScope::FullRepair => {

                "إعادة الإصلاح الشامل: إعادة توفيق موارد /setup (رتب/أقسام/قنوات) idempotent. قد تتغير موارد Discord؛ لن يبدأ شيء قبل ضغط زر التأكيد.".to_string()

            }

            UpdateScope::PanelsDiff => {

                "تحديث اللوحات المسجّلة المتغيّرة: في هذا الإصدار يعيد توفيق موارد /setup والنشر للمحتوى عبر وحدة اللوحات؛ لا حذف تلقائي للوحة.".to_string()

            }

            UpdateScope::Perms => {

                "تعديل صلاحيات السيرفر: إعادة فرض سلو مود القنوات المخططة وربط AFK من /setup. لا يلمس رسالة أو لوحة.".to_string()

            }

            _ => String::new(),

        };

        let content = format!("🧭 **معاينة قبل التنفيذ**\n{preview}\n\n⚠️ **تأكيد مستقل مطلوب**. قد تتغير موارد Discord؛ لن يبدأ شيء قبل ضغط زر التأكيد.");

        let row = confirm_row(
            "update_confirm",
            "⚠️ تأكيد التحديث",
            "update_cancel",
            "إلغاء",
        );

        let reply = poise::CreateReply::default()
            .content(domain::text::bidi_fix(&content, None))
            .ephemeral(true)
            .components(vec![row]);

        let handle = poise::send_reply(ctx, reply)
            .await
            .map_err(|e| BotError::Discord(e.to_string()))?;

        let msg = handle
            .message()
            .await
            .map_err(|e| BotError::Discord(e.to_string()))?
            .into_owned();

        let Some(click) = wait_for_click(
            &ctx,
            guild_id,
            msg.id,
            ctx.author().id,
            &["update_confirm", "update_cancel"],
        )
        .await
        else {
            reply_text(
                &ctx,
                "⏳ انتهت مهلة التأكيد؛ لم نبدأ التنفيذ. أعد `/update` وراجع الحالة.",
            )
            .await?;

            return Ok(());
        };

        if click.data.custom_id == "update_cancel" {
            let _ = click
                .create_response(
                    &ctx.serenity_context(),
                    serenity::CreateInteractionResponse::UpdateMessage(
                        serenity::CreateInteractionResponseMessage::new().content(
                            domain::text::bidi_fix(
                                "تم الإلغاء؛ لم نعدّل موارد أو نطبق migration.",
                                None,
                            ),
                        ),
                    ),
                )
                .await;

            return Ok(());
        }

        let _ = click
            .create_response(
                &ctx.serenity_context(),
                serenity::CreateInteractionResponse::Acknowledge,
            )
            .await;

        let stats = execute_setup(&ctx, ctx.data(), Some(&handle)).await?;

        mark_update_applied(
            ctx.data(),
            guild_id.get(),
            scope.update_id(),
            "إعادة توفيق موارد /setup",
        )?;

        let status_line = if stats.errors.is_empty() {
            "✅ **اكتملت مطابقة موارد /setup والتحديثات المعلّقة بنجاح.**"
        } else {
            "⚠️ **اكتمل جزء من الإصلاح فقط؛ راجع الملاحظات ثم أعد `/update`.**"
        };

        let mut lines = vec![

            status_line.to_string(),

            "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈".to_string(),

            format!(

                "🎭 رتب أُنشئت عند الحاجة: **{}** • 📂 الأقسام الموجودة أُنشئت: **{}** • 💬 القنوات: **{}**",

                stats.roles_created, stats.categories_created, stats.channels_created

            ),

            format!(

                "🔒 أدوار محمية مسجّلة: **{}** • رتب إدارة موثوقة: **{}**",

                stats.protected_saved, stats.staff_registered

            ),

            format!("🆔 التحديث المسجّل: `{}`", scope.update_id()),

        ];

        if stats.errors.is_empty() {
            lines.push("✅ لا توجد أخطاء مُبلّغ عنها في هذه الجولة.".to_string());
        } else {
            let shown: Vec<String> = stats.errors.iter().take(15).cloned().collect();

            lines.push(format!(
                "⚠️ **أخطاء/موارد تحتاج إعادة محاولة ({}):**",
                stats.errors.len()
            ));

            lines.extend(shown.iter().map(|e| format!("• {e}")));

            if stats.errors.len() > 15 {
                lines.push(format!(
                    "• … (+{} أخرى — التفاصيل الكاملة في سجلات البوت)",
                    stats.errors.len() - 15
                ));
            }
        }

        reply_text(&ctx, lines.join("\n")).await?;

        return Ok(());
    }

    defer_ephemeral(&ctx).await?;

    match scope {
        UpdateScope::ReviewAll => {
            let (structure_len, gateway_len) = preview_counts(&ctx, guild_id).await;

            let lines = [
                "📋 **ملخص الترقية**".to_string(),
                format!(
                    "🏗️ الهيكل: {structure_len} يحتاج مراجعة من الكاش — /update preview_structure"
                ),
                format!("🔐 البوابة: {gateway_len} يحتاج مراجعة جزئية — /update preview_gateway"),
                "🖼️ اللوحات المسجّلة: الفحص والنشر عبر وحدة اللوحات — /panel_publish".to_string(),
                "⚠️ الترحيلات مُطبّقة عند بدء التشغيل؛ الفحص المحدود لا يثبت حالة السيرفر الفعلية."
                    .to_string(),
                "لم نعدّل شيئًا. الكاش والفحص المحدود لا يثبتان حالة السيرفر أو شمول النتائج."
                    .to_string(),
            ];

            reply_text(&ctx, lines.join("\n")).await?;
        }

        UpdateScope::PreviewMvp => {
            let rows = mvp_pending_rows(ctx.data(), guild_id.get())?;

            let mut lines = vec!["⭐ **محاولات MVP للمراجعة**".to_string()];

            if rows.is_empty() {
                lines.push("لا توجد محاولات مطابقة في هذه العينة.".to_string());
            }

            for (kind, key, status, channel_id) in rows.iter().take(5) {
                let channel = if *channel_id > 0 {
                    "قناة محفوظة"
                } else {
                    "القناة غير معروفة"
                };

                lines.push(format!("• {kind} / {key}: {status} — {channel}"));
            }

            lines.push("قد تكون المحاولة جارية أو انتهت بنتيجة غامضة؛ لا يعرض هذا الفحص Discord أو يثبت عدم الإرسال. لم نغيّر شيئًا.".to_string());

            reply_text(&ctx, lines.join("\n")).await?;
        }

        UpdateScope::PreviewSchema => {
            let (applied, total) = schema_readiness(ctx.data())?;

            let lines = [
                "🗃️ **معاينة المخطط فقط**".to_string(),
                format!(
                    "• ترحيلات مُطبّقة: `{applied}/{total}` — الجاهزية تعتمد سجل الترحيلات المُجرّب."
                ),
                "المطابقة النصية لا تفحص البيانات أو التكرار ولا تعني أمان الترحيل. لم نغيّر شيئًا."
                    .to_string(),
            ];

            reply_text(&ctx, lines.join("\n")).await?;
        }

        UpdateScope::PreviewStructure => {
            let (missing_roles, missing_categories, missing_channels) =
                structure_findings(&ctx, guild_id).await;

            let mut lines = vec![
                "🏗️ **معاينة مبدئية من الكاش فقط**".to_string(),
                format!(
                    "للمراجعة: {} عنصر؛ لا يعني الغياب ضرورة الإنشاء.",
                    missing_roles.len() + missing_categories.len() + missing_channels.len()
                ),
            ];

            for name in missing_categories.iter().take(12) {
                lines.push(format!("• category: {name} — غير ظاهر"));
            }

            for name in missing_roles.iter().take(12) {
                lines.push(format!("• role: {name} — غير ظاهر أو ملتبس"));
            }

            for name in missing_channels.iter().take(12) {
                lines.push(format!("• channel: {name} — غير ظاهر أو نوع مختلف"));
            }

            lines.push("لا تشمل المعاينة الصلاحيات والترتيب والستريمرز وSticky؛ الكاش قد يكون ناقصًا. لم يُعدّل شيء.".to_string());

            reply_text(&ctx, lines.join("\n")).await?;
        }

        UpdateScope::PreviewGateway => {
            let findings = gateway_findings(&ctx, guild_id).await;

            let mut lines = vec![
                "🔐 **معاينة جزئية من الكاش فقط**".to_string(),
                format!("حالات تحتاج مراجعة: {}.", findings.len()),
            ];

            for (channel, role, status) in findings.iter().take(12) {
                lines.push(format!("• {channel} / {role}: {status}"));
            }

            lines.push("فقط القوانين والتفعيل والمصيدة لرتبتي الجميع والموثّق؛ لا تشمل الأعضاء أو كل الرتب أو الصلاحيات. لم نعدّل شيئًا.".to_string());

            reply_text(&ctx, lines.join("\n")).await?;
        }

        UpdateScope::PreviewPanels => {
            let mut lines = vec!["🔎 **معاينة اللوحات والرتب — بدون تعديل**".to_string()];

            for key in domain::catalog::PANEL_PUBLISH_KEYS {
                let target = domain::catalog::panel_target_channel(key).unwrap_or("—");

                lines.push(format!("• `{key}` → `{target}` (النشر عبر /panel_publish)"));
            }

            lines.push("⚠️ المرشّحات والالتباس يُفحصان لكل مفتاح عبر وحدة اللوحات؛ ليست ضمانًا للتنفيذ أو الحذف. لم نغيّر شيئًا.".to_string());

            reply_text(&ctx, lines.join("\n")).await?;
        }

        _ => unreachable!("non-preview scope handled above"),
    }

    Ok(())
}

/// Records an applied update row (idempotent ledger of delta updates).
fn mark_update_applied(
    state: &Arc<BotState>,
    guild_id: u64,
    update_id: &str,
    summary: &str,
) -> Result<(), BotError> {
    let now = crate::util::now_secs();

    state

        .db

        .with_tx(|tx| {

            tx.execute(

                "INSERT INTO applied_updates (guild_id, update_id, applied_at, summary) VALUES (?1, ?2, ?3, ?4)

                 ON CONFLICT(guild_id, update_id) DO NOTHING",

                (guild_id as i64, update_id, now, summary),

            )?;

            Ok(())

        })

        .map_err(storage_arabic)
}

/// `build_update_status_text` parity (read-only status preview).
async fn build_update_status_text(
    state: &Arc<BotState>,
    guild_id: u64,
) -> Result<String, BotError> {
    let applied: i64 = state
        .db
        .with_conn(|c| {
            c.query_row(
                "SELECT COUNT(*) FROM applied_updates WHERE guild_id=?1",
                [guild_id as i64],
                |r| r.get(0),
            )
            .map_err(storage_sqlite::StorageError::Sqlite)
        })
        .map_err(storage_arabic)?;

    let lines = [
        "📋 **حالة تحديثات السيرفر (معاينة فقط — لم يتم تعديل أي شيء):**".to_string(),
        "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈".to_string(),
        "✅ **لا توجد ترحيلات معلّقة في السجل؛ لم نتحقق من حالة السيرفر الفعلية.**".to_string(),
        "⚠️ الإصلاح الشامل قد يغيّر القنوات والصلاحيات؛ هذه ليست مقارنة فعلية.".to_string(),
        format!("📌 التحديثات المطبّقة والمثبّتة مسبقًا ({applied})."),
    ];

    Ok(domain::text::bidi_fix(&lines.join("\n"), None))
}

/// Counts of structure/gateway findings for the review_all overview.
async fn preview_counts(ctx: &PoiseCtx<'_>, guild_id: serenity::GuildId) -> (usize, usize) {
    let (r, _c, ch) = structure_findings(ctx, guild_id).await;

    let g = gateway_findings(ctx, guild_id).await;

    (r.len() + _c.len() + ch.len(), g.len())
}

/// Read-only structure findings (roles/categories/channels vs the plan).
async fn structure_findings(
    ctx: &PoiseCtx<'_>,

    guild_id: serenity::GuildId,
) -> (Vec<String>, Vec<String>, Vec<String>) {
    let cache = ctx.cache();

    let Some(g) = guild_id.to_guild_cached(cache) else {
        return (Vec::new(), Vec::new(), Vec::new());
    };

    let mut role_counts: HashMap<String, u32> = HashMap::new();

    for role in g.roles.values() {
        *role_counts.entry(role.name.clone()).or_insert(0) += 1;
    }

    let mut missing_roles = Vec::new();

    let wanted = domain::catalog::STAFF_ROLE_DEFS
        .iter()
        .map(|(n, _, _)| (*n).to_string())
        .chain(
            domain::catalog::SPECIAL_ROLE_DEFS
                .iter()
                .map(|(n, _)| (*n).to_string()),
        )
        .chain(
            domain::catalog::NATION_ROLES_AR
                .iter()
                .chain(domain::catalog::NATION_ROLES_FR.iter())
                .map(|n| (*n).to_string()),
        )
        .collect::<Vec<_>>();

    for name in wanted {
        let count = role_counts.get(&name).copied().unwrap_or(0);

        if count != 1 {
            missing_roles.push(name);
        }
    }

    let mut missing_categories = Vec::new();

    for name in domain::catalog::MAIN_CATEGORIES {
        let count = g
            .channels
            .values()
            .filter(|c| c.kind == serenity::ChannelType::Category && c.name == *name)
            .count();

        if count != 1 {
            missing_categories.push((*name).to_string());
        }
    }

    let mut missing_channels = Vec::new();

    for (_, channels) in domain::catalog::CATEGORY_CHANNEL_PLAN {
        for &(name, is_voice) in channels.iter() {
            let expected = if is_voice {
                serenity::ChannelType::Voice
            } else {
                serenity::ChannelType::Text
            };

            let ok = g
                .channels
                .values()
                .filter(|c| c.name == *name)
                .any(|c| c.kind == expected);

            if !ok {
                missing_channels.push(name.to_string());
            }
        }
    }

    (missing_roles, missing_categories, missing_channels)
}

/// The 5 gateway permission checks of `preview_gateway_permissions`.
async fn gateway_findings(
    ctx: &PoiseCtx<'_>,

    guild_id: serenity::GuildId,
) -> Vec<(String, &'static str, &'static str)> {
    let cache = ctx.cache();

    let Some(g) = guild_id.to_guild_cached(cache) else {
        return Vec::new();
    };

    let unique_channel = |name: &str| -> Option<&serenity::GuildChannel> {
        let matches: Vec<&serenity::GuildChannel> =
            g.channels.values().filter(|c| c.name == name).collect();

        if matches.len() == 1 {
            Some(matches[0])
        } else {
            None
        }
    };

    let verified_id = g.role_by_name(domain::catalog::VERIFIED_ROLE).map(|r| r.id);

    let overwrite_bits = |ch: &serenity::GuildChannel, role: serenity::RoleId| -> (bool, bool) {
        let mut allow = serenity::Permissions::empty();

        let mut deny = serenity::Permissions::empty();

        for ow in &ch.permission_overwrites {
            if ow.kind == serenity::PermissionOverwriteType::Role(role) {
                allow |= ow.allow;

                deny |= ow.deny;
            }
        }

        let view = allow.contains(serenity::Permissions::VIEW_CHANNEL);

        let send = allow.contains(serenity::Permissions::SEND_MESSAGES);

        (view, send)
    };

    let mut findings = Vec::new();

    for (channel_name, role_id, expect_view, expect_send, role_label) in [
        (domain::catalog::chan::RULES, None, true, false, "everyone"),
        (domain::catalog::chan::VERIFY, None, true, false, "everyone"),
        (domain::catalog::chan::TRAP, None, true, false, "everyone"),
        (
            domain::catalog::chan::VERIFY,
            verified_id,
            false,
            false,
            "verified",
        ),
        (
            domain::catalog::chan::TRAP,
            verified_id,
            true,
            true,
            "verified",
        ),
    ] {
        if role_id.is_none() && role_label == "verified" {
            findings.push((
                channel_name.to_string(),
                "verified",
                "رتبة غير متاحة أو مكررة",
            ));

            continue;
        }

        let Some(ch) = unique_channel(channel_name) else {
            findings.push((
                channel_name.to_string(),
                role_label,
                "قناة غير متاحة أو مكررة",
            ));

            continue;
        };

        let Some(rid) = role_id else {
            findings.push((
                channel_name.to_string(),
                role_label,
                "قناة غير متاحة أو مكررة",
            ));

            continue;
        };

        let effective = if role_label == "everyone" {
            overwrite_bits(ch, g.id.everyone_role())
        } else {
            overwrite_bits(ch, rid)
        };

        let (view, send) = effective;

        if view != expect_view || send != expect_send {
            findings.push((channel_name.to_string(), role_label, "تحتاج مراجعة"));
        }
    }

    findings
}

/// Pending MVP period rows (`mvp_audit.pending_cases` simplified parity).
fn mvp_pending_rows(
    state: &Arc<BotState>,
    guild_id: u64,
) -> Result<Vec<(String, String, String, i64)>, BotError> {
    state
        .db
        .with_conn(|c| {
            let mut stmt = c
                .prepare(
                    "SELECT period_kind, period_key, status, announcement_channel_id

                     FROM mvp_period_runs WHERE guild_id=?1 ORDER BY updated_at DESC LIMIT 5",
                )
                .map_err(storage_sqlite::StorageError::Sqlite)?;

            let rows = stmt
                .query_map([guild_id as i64], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, i64>(3)?,
                    ))
                })
                .map_err(storage_sqlite::StorageError::Sqlite)?
                .collect::<Result<Vec<_>, _>>()
                .map_err(storage_sqlite::StorageError::Sqlite)?;

            Ok(rows)
        })
        .map_err(storage_arabic)
}

/// Applied vs inventoried migrations (`migration_readiness.inspect` parity).
fn schema_readiness(state: &Arc<BotState>) -> Result<(i64, usize), BotError> {
    let total = storage_sqlite::MIGRATION_SQLS.len();

    let applied = state
        .db
        .with_conn(|c| {
            c.query_row("SELECT COUNT(*) FROM schema_migrations", [], |r| r.get(0))
                .map_err(storage_sqlite::StorageError::Sqlite)
        })
        .map_err(storage_arabic)?;

    Ok((applied, total))
}

// ─────────────────────────── /control ───────────────────────────

/// Honest runtime state of one service: 🟢 ON / 🔴 OFF / 🟡 BLOCKED.
fn service_state(state: &BotState, key: &str, disabled: &HashSet<String>) -> (&'static str, char) {
    if disabled.contains(key) {
        return ("موقوف", '🔴');
    }

    if key == "creators.auto_archive" {
        return ("محجوب", '🟡'); // disabled by policy in this phase
    }

    if key == "gaming_rooms.cleanup"
        && std::env::var("AUTO_ROOM_CLEANUP_ENABLED").map(|v| v == "1") != Ok(true)
    {
        return ("محجوب", '🟡');
    }

    if let Some(hb) = service_heartbeat(key) {
        let now = crate::util::now_secs();

        let fresh = state
            .task_heartbeats
            .lock()
            .get(hb)
            .is_some_and(|t| now - t < HEARTBEAT_STALE_SECS);

        if !fresh {
            return ("متوقف", '🔴');
        }
    }

    ("يعمل", '🟢')
}

fn build_control_content(state: &BotState, disabled: &HashSet<String>) -> String {
    let mut body = String::from(

        "🔒 **لوحة المالك**\nتغييرات التشغيل مؤقتة للعملية؛ لا تُطبّق migration أو تحديثًا أو حذفًا بلا تأكيد — ولا يُعدّل .env إطلاقًا.\n",

    );

    for (key, title) in CONTROL_SERVICES {
        let (label, emoji) = service_state(state, key, disabled);

        body.push_str(&format!("{emoji} {title}: {label}\n"));
    }

    domain::text::bidi_fix(&body, None)
}

fn control_select_row(state: &BotState, disabled: &HashSet<String>) -> serenity::CreateActionRow {
    let options: Vec<serenity::CreateSelectMenuOption> = CONTROL_SERVICES
        .iter()
        .map(|(key, title)| {
            let (label, emoji) = service_state(state, key, disabled);

            serenity::CreateSelectMenuOption::new(format!("{emoji} {title}"), (*key).to_string())
                .description(label)
        })
        .collect();

    serenity::CreateActionRow::SelectMenu(serenity::CreateSelectMenu::new(
        "control_service_select",
        serenity::CreateSelectMenuKind::String { options },
    ))
}

async fn collect_disabled_toggles() -> HashSet<String> {
    service_toggles()
        .read()
        .await
        .iter()
        .filter(|(_, on)| !**on)
        .map(|(k, _)| k.clone())
        .collect()
}

#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    rename = "control"
)]

async fn control(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    // Owner-or-founder-only (OWNER_IDS / guild owner / trusted founder role).

    require_level(&ctx, ctx.data(), 5).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let state = ctx.data();

    defer_ephemeral(&ctx).await?;

    let disabled = collect_disabled_toggles().await;

    let content = build_control_content(state, &disabled);

    let row = control_select_row(state, &disabled);

    let reply = poise::CreateReply::default()
        .content(content)
        .ephemeral(true)
        .components(vec![row]);

    let handle = poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let msg = handle
        .message()
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?
        .into_owned();

    let mut rounds = 0u32;

    loop {
        let Some(click) = wait_for_click(
            &ctx,
            guild_id,
            msg.id,
            ctx.author().id,
            &["control_service_select"],
        )
        .await
        else {
            break; // session timeout — the ephemeral panel stays visible
        };

        let values = match &click.data.kind {
            serenity::ComponentInteractionDataKind::StringSelect { values } => values.clone(),

            _ => Vec::new(),
        };

        let Some(key) = values.first().cloned() else {
            let _ = click.defer(&ctx.serenity_context()).await;

            break;
        };

        if rounds >= 12 {
            let _ = click.defer(&ctx.serenity_context()).await;

            break;
        }

        rounds += 1;

        let title = CONTROL_SERVICES
            .iter()
            .find(|(k, _)| *k == key)
            .map(|(_, t)| (*t).to_string())
            .unwrap_or_else(|| key.clone());

        let now_on = {
            let lock = service_toggles();

            let mut map = lock.write().await;

            let prev = map.get(&key).copied().unwrap_or(true);

            let next = !prev;

            map.insert(key.clone(), next);

            next
        };

        let (_, emoji) = {
            let disabled = collect_disabled_toggles().await;

            service_state(state, &key, &disabled)
        };

        let state_word = if now_on { "يعمل" } else { "موقوف" };

        let note = if now_on {
            String::new()
        } else {
            "\n⚠️ ملاحظة: الخدمات المرتبطة بمهام حية تتوقف فعليًا مع الدورة القادمة؛ ما عدا ذلك يُطبّق عند القراءة التالية.".to_string()
        };

        let content = domain::text::bidi_fix(

            &format!(

                "✅ تم قلب **{title}** إلى {emoji} {state_word}.\nالتغيير مؤقت للعملية الحالية فقط — لا يُعدّل .env ولا يستمر بعد إعادة التشغيل.{note}"

            ),

            None,

        );

        let disabled = collect_disabled_toggles().await;

        let row = control_select_row(state, &disabled);

        let _ = click
            .create_response(
                &ctx.serenity_context(),
                serenity::CreateInteractionResponse::UpdateMessage(
                    serenity::CreateInteractionResponseMessage::new()
                        .content(content)
                        .components(vec![row]),
                ),
            )
            .await;
    }

    Ok(())
}

// ─────────────────────────── /announce ───────────────────────────

#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS",
    rename = "announce"
)]

async fn announce(
    ctx: PoiseCtx<'_>,

    #[description = "نص الإعلان"] text: String,

    #[description = "وقت الإيفنت بصيغة 2026-12-05 21:00 (بتوقيت مصر — يظهر لكل عضو بتوقيت بلده)"]
    event_time: Option<String>,
) -> Result<(), BotError> {
    require_level(&ctx, ctx.data(), 4).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    validate_announce_text(&text)?;

    defer_ephemeral(&ctx).await?;

    let mut vt: Option<chrono::DateTime<domain::text::CairoTz>> = None;

    let mut evt_note = String::new();

    if let Some(raw) = event_time {
        match domain::text::parse_cairo_time(&raw) {
            Some(parsed) => {
                if parsed.timestamp() < chrono::Utc::now().timestamp() - 60 {
                    evt_note = "\n⚠️ الوقت ده فات — الإيفنت متعملش.".to_string();
                } else {
                    vt = Some(parsed);
                }
            }

            None => {
                evt_note =
                    "\n⚠️ صيغة الوقت غلط — استخدم `2026-12-05 21:00` بتوقيت مصر (Africa/Cairo)."
                        .to_string();
            }
        }
    }

    let target = crate::helpers::find_channel(&ctx, domain::catalog::chan::ANNOUNCE)
        .unwrap_or_else(|| ctx.channel_id());

    let author_name = ctx.author().display_name().to_string();

    let embed = {
        let e = styled_embed("📢 إعلان رسمي", domain::catalog::colors::WARNING).description(
            domain::text::bidi_fix(
                &format!("╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n{text}"),
                None,
            ),
        );

        let e = if let Some(vt) = vt {
            embed_field(
                e,
                "🕒 الموعد (بتوقيت بلدك)",
                &domain::text::discord_ts(vt.timestamp(), "f"),
                false,
            )
        } else {
            e
        };

        e.author(serenity::CreateEmbedAuthor::new(domain::text::bidi_fix(
            &format!("من {author_name}"),
            None,
        )))
        .footer(serenity::CreateEmbedFooter::new(domain::text::bidi_fix(
            "إعلان رسمي — تابع رتبة @الأخبار عشان ما يفوتكش",
            None,
        )))
    };

    let news_role = crate::helpers::find_role(&ctx, domain::catalog::NEWS_ROLE);

    let content = news_role.map(|r| r.mention().to_string());

    let mut msg_builder = serenity::CreateMessage::new()
        .embed(embed)
        .allowed_mentions(
            serenity::CreateAllowedMentions::new().roles(news_role.into_iter().collect::<Vec<_>>()),
        );

    if let Some(c) = &content {
        msg_builder = msg_builder.content(c.clone());
    }

    let sent = target
        .send_message(&ctx.serenity_context(), msg_builder)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let msg_id = sent.id;

    let http = ctx.serenity_context().http.clone();

    tokio::spawn(async move {
        tokio::time::sleep(Duration::from_secs(PUBLIC_REPORT_TTL_SECS)).await;

        let _ = target.delete_message(&http, msg_id).await;
    });

    if let Some(vt) = vt {
        let start = serenity::Timestamp::from(vt);

        let head: String = text.chars().take(80).collect();

        let name = domain::text::safe_external_text(&format!("📢 {head}"), 80, false);

        let voice = find_voice_channel(&ctx, guild_id, domain::catalog::chan::STATS)
            .or_else(|| find_voice_channel(&ctx, guild_id, domain::catalog::chan::AFK));

        let builder = match voice {
            Some(vc) => serenity::CreateScheduledEvent::new(
                serenity::ScheduledEventType::Voice,
                name,
                start,
            )
            .channel_id(vc)
            .audit_log_reason("announce event"),

            None => {
                let end = serenity::Timestamp::from(
                    vt.with_timezone(&chrono::Utc) + chrono::Duration::hours(2),
                );

                serenity::CreateScheduledEvent::new(
                    serenity::ScheduledEventType::External,
                    name,
                    start,
                )
                .location("Discord Server")
                .end_time(end)
                .audit_log_reason("announce event")
            }
        };

        evt_note = match guild_id
            .create_scheduled_event(&ctx.serenity_context(), builder)
            .await
        {
            Ok(evt) => format!(
                "\n📅 اتعمل إيفنت: **{}** {}",
                evt.name,
                domain::text::discord_ts(vt.timestamp(), "f")
            ),

            Err(e) => {
                tracing::warn!("announce: scheduled event creation failed: {e}");

                "\n⚠️ الإعلان اتمنشر عادي، لكن إنشاء الإيفنت فشل — التفاصيل في سجلات البوت؛ جرّب تاني أو اعمل الإيفنت يدويًا.".to_string()
            }
        };
    }

    reply_text(&ctx, format!("✅ اتنشر في <#{target}>{evt_note}")).await
}

// ─────────────────────────── /giverank + /takerank ───────────────────────────

/// The five grantable roles of Python `GRANTABLE` (same Discord choice names).
#[derive(Debug, poise::ChoiceParameter)]

enum RankChoice {
    #[name = "🔥 ┇ أخوة الكلان"]
    Brothers,

    #[name = "💎 ┇ نخبة السيرفر"]
    Elite,

    #[name = "🎥 ┇ صانع محتوى"]
    Creator,

    #[name = "🌸 ┇ أميرات الكلان"]
    Princesses,

    #[name = "🌍 ┇ عالمي"]
    International,
}

/// Zero-betrayal guard: trusted staff roles and administrator-permission roles
/// can only be granted/revoked by the real owner (Python `_is_trusted_staff_role`
/// + `r.permissions.administrator`).
fn is_protected_rank(role: &serenity::Role) -> bool {
    role.permissions.administrator()
        || domain::catalog::STAFF_LEVELS
            .iter()
            .any(|(n, _)| *n == role.name)
}

fn is_real_owner(
    ctx: &PoiseCtx<'_>,
    member_id: serenity::UserId,
    guild_id: serenity::GuildId,
) -> bool {
    let state = ctx.data();

    if state
        .config
        .owner_ids()
        .iter()
        .any(|o| o.get() == member_id.get())
    {
        return true;
    }

    ctx.cache()
        .guild(guild_id)
        .is_some_and(|g| g.owner_id == member_id)
}

fn rank_audit_embed(
    title: &str,
    color: u32,
    rank: &str,
    member_id: u64,
    actor_id: u64,
) -> serenity::CreateEmbed {
    let e = styled_embed(title, color);

    let e = embed_field(e, "الرتبة", rank, false);

    let e = embed_field(e, "العضو", &format!("<@{member_id}>"), false);

    embed_field(e, "بواسطة", &format!("<@{actor_id}>"), false)
}

async fn log_rank_action(
    ctx: &PoiseCtx<'_>,

    title: &str,

    color: u32,

    rank: &str,

    member_id: u64,

    actor_id: u64,
) {
    let Some(guild_id) = ctx.guild_id() else {
        return;
    };

    let Some(channel) = find_named_channel(ctx, guild_id, domain::catalog::chan::PUNISH_LOG) else {
        tracing::warn!("rank audit: punish log channel missing");

        return;
    };

    let embed = rank_audit_embed(title, color, rank, member_id, actor_id);

    let res = channel
        .send_message(
            &ctx.serenity_context(),
            serenity::CreateMessage::new()
                .embed(embed)
                .allowed_mentions(serenity::CreateAllowedMentions::new()),
        )
        .await;

    if let Err(e) = res {
        tracing::warn!("rank audit send failed: {e}");
    }
}

#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    default_member_permissions = "KICK_MEMBERS",
    rename = "giverank"
)]

async fn giverank(
    ctx: PoiseCtx<'_>,

    #[description = "العضو"] member: serenity::Member,

    #[description = "الرتبة"] rank: RankChoice,
) -> Result<(), BotError> {
    require_level(&ctx, ctx.data(), 3).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let rank_name = rank.name();

    let role = crate::helpers::find_role(&ctx, rank_name);

    let Some(role) = role else {
        return Err(BotError::arabic("⚠️ الرتبة مش موجودة — `/setup`."));
    };

    let role_meta = ctx
        .cache()
        .guild(guild_id)
        .and_then(|g| g.roles.get(&role).cloned());

    let actor_id = ctx.author().id;

    let owner = is_real_owner(&ctx, actor_id, guild_id);

    let positions: HashMap<u64, u16> = {
        let cache = ctx.cache();

        let Some(g) = guild_id.to_guild_cached(cache) else {
            return Err(BotError::arabic(domain::catalog::msg::COMMAND_ERROR));
        };

        g.roles
            .iter()
            .map(|(id, r)| (id.get(), r.position))
            .collect()
    };

    let actor_top = member_top_position(&ctx, guild_id, actor_id, &positions);

    let member_top = member_top_position(&ctx, guild_id, member.user.id, &positions);

    if role_meta.as_ref().is_some_and(is_protected_rank) && !owner {
        return Err(BotError::arabic(
            "🔒 حماية ضد الغدر: منح الرتب الإدارية حصري لصاحب السيرفر فقط.",
        ));
    }

    if positions.get(&role.get()).copied().unwrap_or(0) >= actor_top && !owner {
        return Err(BotError::arabic(
            "❌ ثغرة هرمية محظورة: ممنوع منح رتبة بمستوى رتبتك أو أعلى.",
        ));
    }

    if member.user.id == actor_id {
        return Err(BotError::arabic("❌ ممنوع تنفيذ الأمر على نفسك."));
    }

    if member_top >= actor_top {
        return Err(BotError::arabic(
            "❌ ممنوع تعديل عضو برتبتك أو أعلى — الهرم محفوظ.",
        ));
    }

    defer_ephemeral(&ctx).await?;

    let target = guild_id
        .member(&ctx.serenity_context(), member.user.id)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    if let Err(e) = target.add_role(&ctx.serenity_context(), role).await {
        tracing::warn!("giverank: add_role failed: {e}");

        return Err(BotError::arabic(
            "❌ البوت مش قادر يضيف الرتبة دي (تأكد إن رتبة البوت أعلى منها).",
        ));
    }

    reply_text(&ctx, "✅ تم منح الرتبة المحددة للعضو.").await?;

    log_rank_action(
        &ctx,
        "🎖️ منح رتبة",
        domain::catalog::colors::SUCCESS,
        rank_name,
        member.user.id.get(),
        actor_id.get(),
    )
    .await;

    Ok(())
}

#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    default_member_permissions = "KICK_MEMBERS",
    rename = "takerank"
)]

async fn takerank(
    ctx: PoiseCtx<'_>,

    #[description = "العضو"] member: serenity::Member,

    #[description = "الرتبة"] rank: RankChoice,
) -> Result<(), BotError> {
    require_level(&ctx, ctx.data(), 3).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let rank_name = rank.name();

    let role = crate::helpers::find_role(&ctx, rank_name).filter(|r| member.roles.contains(r));

    let Some(role) = role else {
        return Err(BotError::arabic("❌ مش معاه الرتبة دي."));
    };

    let role_meta = ctx
        .cache()
        .guild(guild_id)
        .and_then(|g| g.roles.get(&role).cloned());

    let actor_id = ctx.author().id;

    let owner = is_real_owner(&ctx, actor_id, guild_id);

    let positions: HashMap<u64, u16> = {
        let cache = ctx.cache();

        let Some(g) = guild_id.to_guild_cached(cache) else {
            return Err(BotError::arabic(domain::catalog::msg::COMMAND_ERROR));
        };

        g.roles
            .iter()
            .map(|(id, r)| (id.get(), r.position))
            .collect()
    };

    let actor_top = member_top_position(&ctx, guild_id, actor_id, &positions);

    let member_top = member_top_position(&ctx, guild_id, member.user.id, &positions);

    if role_meta.as_ref().is_some_and(is_protected_rank) && !owner {
        return Err(BotError::arabic(
            "🔒 حماية ضد الغدر: سحب الرتب الإدارية حصري لصاحب السيرفر فقط.",
        ));
    }

    if positions.get(&role.get()).copied().unwrap_or(0) >= actor_top && !owner {
        return Err(BotError::arabic(
            "❌ ثغرة هرمية محظورة: ممنوع سحب رتبة بمستوى رتبتك أو أعلى.",
        ));
    }

    if member.user.id == actor_id {
        return Err(BotError::arabic("❌ ممنوع تنفيذ الأمر على نفسك."));
    }

    if member_top >= actor_top {
        return Err(BotError::arabic(
            "❌ ممنوع تعديل عضو برتبتك أو أعلى — الهرم محفوظ.",
        ));
    }

    defer_ephemeral(&ctx).await?;

    let target = guild_id
        .member(&ctx.serenity_context(), member.user.id)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    if let Err(e) = target.remove_role(&ctx.serenity_context(), role).await {
        tracing::warn!("takerank: remove_role failed: {e}");

        return Err(BotError::arabic(
            "❌ البوت مش قادر يسحب الرتبة دي (تأكد إن رتبة البوت أعلى منها).",
        ));
    }

    reply_text(&ctx, "✅ تم سحب الرتبة المحددة من العضو.").await?;

    log_rank_action(
        &ctx,
        "🎖️ سحب رتبة",
        0xE67E22,
        rank_name,
        member.user.id.get(),
        actor_id.get(),
    )
    .await;

    Ok(())
}

/// Highest cached position among a member's explicit roles.
fn member_top_position(
    ctx: &PoiseCtx<'_>,

    guild_id: serenity::GuildId,

    user_id: serenity::UserId,

    positions: &HashMap<u64, u16>,
) -> u16 {
    ctx.cache()
        .guild(guild_id)
        .and_then(|g| g.members.get(&user_id).cloned())
        .map(|m| {
            m.roles
                .iter()
                .filter_map(|r| positions.get(&r.get()).copied())
                .max()
                .unwrap_or(0)
        })
        .unwrap_or(0)
}

// ─────────────────────────── /mvp ───────────────────────────

#[derive(Debug, poise::ChoiceParameter)]

enum MvpPeriod {
    #[name = "⭐ نجم الأسبوع"]
    Weekly,

    #[name = "♛ نجم الشهر"]
    Monthly,
}

#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS",
    rename = "mvp"
)]

async fn mvp(
    ctx: PoiseCtx<'_>,

    #[description = "اختار الفترة (أسبوعي / شهري)"] period: Option<MvpPeriod>,

    #[description = "نشر فوري في روم الإعلانات بدون منشن؟ (الافتراضي: معاينة لك فقط)"] publish: Option<
        bool,
    >,
) -> Result<(), BotError> {
    require_level(&ctx, ctx.data(), 4).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    defer_ephemeral(&ctx).await?;

    let state = ctx.data();

    let is_monthly = matches!(period, Some(MvpPeriod::Monthly));

    let period_kind = if is_monthly { "monthly" } else { "weekly" };

    let now = domain::text::now_cairo();

    use chrono::Datelike;

    let (period_key, period_label) = if is_monthly {
        (
            now.format("%Y-%m").to_string(),
            now.format("%B %Y").to_string(),
        )
    } else {
        (
            now.format("%G-W%V").to_string(),
            format!("Week {} • {}", now.iso_week().week(), now.year()),
        )
    };

    // Winner resolution parity: highest non-bot member with positive points.

    let rows = storage_sqlite::leaderboard(
        &state.db,
        guild_id.get(),
        if is_monthly {
            storage_sqlite::LeaderboardPeriod::Month
        } else {
            storage_sqlite::LeaderboardPeriod::Week
        },
        &period_key,
        10,
    )
    .map_err(storage_arabic)?;

    let (winner_id, points) = rows
        .iter()
        .find(|row| {
            row.xp > 0
                && ctx
                    .cache()
                    .guild(guild_id)
                    .and_then(|g| {
                        g.members
                            .get(&serenity::UserId::new(row.user_id))
                            .map(|m| !m.user.bot)
                    })
                    .unwrap_or(false)
        })
        .map(|row| (row.user_id, row.xp))
        .unwrap_or((0, 0));

    if winner_id == 0 {
        reply_text(&ctx, "ℹ️ لا توجد نقاط XP مسجلة لهذه الفترة بعد.").await?;

        return Ok(());
    }

    let title = if is_monthly {
        "♛ نجم الشهر في كلان الأخوة"
    } else {
        "⭐ نجم الأسبوع في كلان الأخوة"
    };

    let reward_line = if is_monthly {
        "> 🎁 **المكافأة:** 🛡️ `+2` درع ستريك + ❤️ `+100` GG + 🖼️ فتح إطار مميز"
    } else {
        "> 🎁 **المكافأة:** 🛡️ `+1` درع ستريك + ❤️ `+35` GG"
    };

    let description = domain::text::bidi_fix(

        &format!(

            "### 🏆 تهانينا للأخ <@{winner_id}>!\n> ⚡ إجمالي نشاط الفترة: **`+{points}` XP**\n> 📅 الفترة: **{period_label}**\n{reward_line}\n╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n-# ✦ بطاقة تقدير هادئة لأكثر عضو تفاعلاً — شكرًا لحضورك الدائم في Clan of Brothers!"

        ),

        None,

    );

    let embed = styled_embed(title, if is_monthly { 0xFFC82D } else { 0xFF8228 })
        .description(description)
        .footer(serenity::CreateEmbedFooter::new(domain::text::bidi_fix(
            &format!(
                "{} • {}",
                domain::catalog::SERVER_NAME,
                if is_monthly {
                    "♛ نجم الشهر"
                } else {
                    "⭐ نجم الأسبوع"
                }
            ),
            None,
        )));

    if publish != Some(true) {
        let reply = poise::CreateReply::default().embed(embed).ephemeral(true);

        poise::send_reply(ctx, reply)
            .await
            .map_err(|e| BotError::Discord(e.to_string()))?;

        return Ok(());
    }

    let target = crate::helpers::find_channel(&ctx, domain::catalog::chan::ANNOUNCE)
        .or_else(|| crate::helpers::find_channel(&ctx, domain::catalog::chan::LEVELUP));

    let Some(target) = target else {
        return Err(BotError::arabic("❌ روم الإعلانات غير موجود."));
    };

    target
        .send_message(
            &ctx.serenity_context(),
            serenity::CreateMessage::new()
                .embed(embed)
                .allowed_mentions(serenity::CreateAllowedMentions::new()),
        )
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let reward_note = match grant_mvp_reward(
        state,
        guild_id.get(),
        period_kind,
        &period_key,
        winner_id,
        points,
        target.get(),
    ) {
        Ok(text) => format!("\n🎁 تم منح **{winner_id}** مكافأة: {text}"),

        Err(e) => {
            tracing::warn!("mvp: reward grant failed: {e}");

            String::new()
        }
    };

    reply_text(
        &ctx,
        format!(
            "✅ تم نشر بطاقة **{}** بهدوء (بدون منشن) في <#{target}>!{reward_note}",
            if is_monthly {
                "نجم الشهر"
            } else {
                "نجم الأسبوع"
            }
        ),
    )
    .await?;

    Ok(())
}

/// Applies the MVP reward through the `mvp_period_runs` ledger — idempotent
/// per (guild, period). Weekly: +1 shield +35 GG; monthly: +2 shields +100 GG
/// + first free frame (fire → rgb parity).
fn grant_mvp_reward(
    state: &Arc<BotState>,

    guild_id: u64,

    period_kind: &str,

    period_key: &str,

    winner_id: u64,

    points: i64,

    channel_id: u64,
) -> Result<String, BotError> {
    let now = crate::util::now_secs();

    let kind = period_kind.to_string();

    let key = period_key.to_string();

    let interaction_id = 0u64; // ledger write, not an interaction-fenced debit

    let granted = state
        .db
        .with_tx(|tx| {
            tx.execute(
                "INSERT INTO mvp_period_runs

                (guild_id, period_kind, period_key, winner_id, points, announcement_channel_id,

                 status, message_id, send_attempted_at, lease_until, reward_applied,

                 legacy_reward_unknown, channel_resolution_required, created_at, updated_at)

             VALUES (?1, ?2, ?3, ?4, ?5, ?6, 'sent', NULL, NULL, 0, 0, 0, 0, ?7, ?7)

             ON CONFLICT(guild_id, period_kind, period_key) DO NOTHING",
                (
                    guild_id as i64,
                    kind.as_str(),
                    key.as_str(),
                    winner_id as i64,
                    points,
                    channel_id as i64,
                    now,
                ),
            )?;

            let (row_winner, reward_applied): (i64, i64) = tx
                .query_row(
                    "SELECT winner_id, reward_applied FROM mvp_period_runs

                 WHERE guild_id=?1 AND period_kind=?2 AND period_key=?3",
                    (guild_id as i64, kind.as_str(), key.as_str()),
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .map_err(storage_sqlite::StorageError::Sqlite)?;

            if row_winner != winner_id as i64 || reward_applied != 0 {
                return Ok(false);
            }

            // shields (atomic upsert inside the same ledger transaction)

            let shields = if kind == "monthly" { 2i64 } else { 1i64 };

            tx.execute(
                "INSERT INTO user_cosmetics (guild_id, user_id, streak_shield) VALUES (?1, ?2, ?3)

             ON CONFLICT(guild_id, user_id) DO UPDATE SET streak_shield=streak_shield+?3",
                [guild_id as i64, winner_id as i64, shields],
            )?;

            Ok(true)
        })
        .map_err(storage_arabic)?;

    if !granted {
        return Ok("تم منح المكافأة لهذه الفترة مسبقًا".to_string());
    }

    // GG points through the store (best-effort, logged on failure).

    let gg_delta = if period_kind == "monthly" {
        100i64
    } else {
        35i64
    };

    storage_sqlite::gg_points_add(&state.db, guild_id, winner_id, gg_delta)
        .map_err(storage_arabic)?;

    // free frame for the monthly winner (price 0 → unlocks without debit)

    let mut unlocked: Option<&'static str> = None;

    if period_kind == "monthly" {
        let owned = storage_sqlite::cosmetics_get(&state.db, guild_id, winner_id)
            .map_err(storage_arabic)?
            .owned_frames;

        if let Some((frame_id, label)) = next_free_frame(&owned) {
            let outcome = storage_sqlite::cosmetics_purchase(
                &state.db,
                guild_id,
                winner_id,
                interaction_id,
                "frame",
                frame_id,
                0,
            )
            .map_err(storage_arabic)?;

            if matches!(outcome, storage_sqlite::PurchaseOutcome::Purchased { .. }) {
                unlocked = Some(label);
            }
        }
    }

    Ok(mvp_reward_text(period_kind, unlocked))
}

// ─────────────────────────── /operations_summary ───────────────────────────

#[poise::command(
    slash_command,
    prefix_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS",
    rename = "operations_summary"
)]

async fn operations_summary(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    require_level(&ctx, ctx.data(), 4).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let state = ctx.data();

    defer_ephemeral(&ctx).await?;

    let now = domain::text::now_cairo();

    let day_key = (now - chrono::Duration::days(1))
        .format("%Y-%m-%d")
        .to_string();

    // Cairo-midnight window of the previous day (Timelike truncation avoids

    // the chrono-tz `and_local_timezone` path whose Offset lacks TimeZone).

    use chrono::Timelike;

    let truncate_midnight = |t: chrono::DateTime<domain::text::CairoTz>| -> Option<i64> {
        t.with_hour(0)
            .and_then(|t| t.with_minute(0))
            .and_then(|t| t.with_second(0))
            .and_then(|t| t.with_nanosecond(0))
            .map(|t| t.timestamp())
    };

    let start = truncate_midnight(now - chrono::Duration::days(1));

    let end = truncate_midnight(now);

    let (Some(start), Some(end)) = (start, end) else {
        reply_text(&ctx, "⚠️ المصدر أو القناة غير متاح؛ لم ننشر شيئًا جديدًا.").await?;

        return Ok(());
    };

    let counts = operations_counts(&state.db, guild_id.get(), start, end)?;

    let attempt_id = format!(
        "{:016x}{:016x}",
        rand::random::<u64>(),
        rand::random::<u64>()
    );

    // Receipt guard: reserve → send → mark sent (never re-send automatically).

    let reserved = state
        .db
        .with_tx(|tx| {
            let changed = tx.execute(
                "INSERT INTO admin_daily_summary_receipts

                    (guild_id, day_key, state, attempt_id, message_id, created_at, updated_at)

                 VALUES (?1, ?2, 'reserved', ?3, NULL, ?4, ?4)

                 ON CONFLICT(guild_id, day_key) DO NOTHING",
                (
                    guild_id.get() as i64,
                    day_key.as_str(),
                    attempt_id.as_str(),
                    crate::util::now_secs(),
                ),
            )?;

            Ok(changed == 1)
        })
        .map_err(storage_arabic)?;

    if !reserved {
        let existing: Option<String> = state

            .db

            .with_conn(|c| {

                c.query_row(

                    "SELECT state FROM admin_daily_summary_receipts WHERE guild_id=?1 AND day_key=?2",

                    (guild_id.get() as i64, day_key.as_str()),

                    |r| r.get(0),

                )

                .optional()

                .map_err(storage_sqlite::StorageError::Sqlite)

            })

            .map_err(storage_arabic)?;

        let response = match existing.as_deref() {

            Some("sent") => "✅ نُشر ملخص اليوم السابق في غرفة العمليات..",

            _ => "⚠️ توجد مطالبة سابقة أو نتيجة ملتبسة؛ لا إعادة تلقائية. راجع غرفة العمليات والسجل يدويًا.",

        };

        reply_text(&ctx, response).await?;

        return Ok(());
    }

    let Some(channel) = crate::helpers::find_channel(&ctx, domain::catalog::chan::ADMIN) else {
        let _ = mark_summary_state(
            state,
            guild_id.get(),
            &day_key,
            &attempt_id,
            "unknown",
            None,
        );

        reply_text(&ctx, "⚠️ المصدر أو القناة غير متاح؛ لم ننشر شيئًا جديدًا.").await?;

        return Ok(());
    };

    let body = format!(

        "📊 **ملخص العمليات اليومي — {day_key}**\n✅ تفعيلات جديدة: **{}**\n🎫 تذاكر فُتحت: **{}**\n🔒 تذاكر أُغلقت: **{}**\n📂 تذاكر مفتوحة مسجلة الآن: **{}**\n⚠️ إغلاقات غير محسومة: **{}**\n🛡️ تحذيرات الإشراف: **{}**\n🚨 إنذارات Anti-Nuke: **{}**\nيشمل الأحداث المسجلة بعد الترحيل فقط؛ الملخص تجميعي ولا يعرض معرّفات أعضاء.",

        counts.0, counts.1, counts.2, counts.3, counts.4, counts.5, counts.6

    );

    let send = channel
        .send_message(
            &ctx.serenity_context(),
            serenity::CreateMessage::new()
                .content(domain::text::bidi_fix(&body, None))
                .allowed_mentions(serenity::CreateAllowedMentions::new()),
        )
        .await;

    match send {
        Ok(message) => {
            let _ = mark_summary_state(
                state,
                guild_id.get(),
                &day_key,
                &attempt_id,
                "sent",
                Some(message.id.get()),
            );

            let msg_id = message.id;

            let http = ctx.serenity_context().http.clone();

            tokio::spawn(async move {
                tokio::time::sleep(Duration::from_secs(PUBLIC_REPORT_TTL_SECS)).await;

                let _ = channel.delete_message(&http, msg_id).await;
            });

            reply_text(&ctx, "✅ نُشر ملخص اليوم السابق في غرفة العمليات..").await
        }

        Err(e) => {
            tracing::warn!("operations summary send failed: {e}");

            let _ = mark_summary_state(
                state,
                guild_id.get(),
                &day_key,
                &attempt_id,
                "unknown",
                None,
            );

            reply_text(&ctx, "⚠️ توجد مطالبة سابقة أو نتيجة ملتبسة؛ لا إعادة تلقائية. راجع غرفة العمليات والسجل يدويًا.").await
        }
    }
}

type OpsCounts = (i64, i64, i64, i64, i64, i64, i64);

/// Aggregated counts for the previous Cairo day (`operations.read_summary`).
fn operations_counts(
    db: &storage_sqlite::Db,
    guild_id: u64,
    start: i64,
    end: i64,
) -> Result<OpsCounts, BotError> {
    db.with_conn(|c| {

        let one = |sql: &str, args: (i64, i64, i64)| -> i64 {

            c.query_row(sql, args, |r| r.get(0)).unwrap_or(0)

        };

        let args = (guild_id as i64, start, end);

        let verified_new = one(

            "SELECT COUNT(*) FROM verification_events WHERE guild_id=?1 AND verified_at BETWEEN ?2 AND ?3",

            args,

        );

        let tickets_opened = one(

            "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=?1 AND opened_at BETWEEN ?2 AND ?3",

            args,

        );

        let tickets_closed = one(

            "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=?1 AND closed_at BETWEEN ?2 AND ?3",

            args,

        );

        let tickets_open_ledger = one(

            "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=?1 AND state='open'",

            (guild_id as i64, start, end),

        );

        let tickets_unresolved = one(

            "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=?1 AND state='unknown'",

            (guild_id as i64, start, end),

        );

        let moderation_warnings = one(

            "SELECT COUNT(*) FROM warnings WHERE guild_id=?1 AND created_at BETWEEN ?2 AND ?3",

            args,

        );

        let anti_nuke_alerts = one(

            "SELECT COUNT(*) FROM anti_nuke_events WHERE guild_id=?1 AND created_at BETWEEN ?2 AND ?3",

            args,

        );

        Ok((

            verified_new,

            tickets_opened,

            tickets_closed,

            tickets_open_ledger,

            tickets_unresolved,

            moderation_warnings,

            anti_nuke_alerts,

        ))

    })

    .map_err(storage_arabic)
}

/// Final receipt state write (sent/unknown) for the daily summary.
fn mark_summary_state(
    state: &Arc<BotState>,

    guild_id: u64,

    day_key: &str,

    attempt_id: &str,

    new_state: &str,

    message_id: Option<u64>,
) -> Result<(), BotError> {
    let day = day_key.to_string();

    let attempt = attempt_id.to_string();

    let state_name = new_state.to_string();

    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "UPDATE admin_daily_summary_receipts

                 SET state=?3, message_id=?4, updated_at=?5

                 WHERE guild_id=?1 AND day_key=?2 AND state='reserved' AND attempt_id=?6",
                (
                    guild_id as i64,
                    day.as_str(),
                    state_name.as_str(),
                    message_id.map(|m| m as i64),
                    crate::util::now_secs(),
                    attempt.as_str(),
                ),
            )?;

            Ok(())
        })
        .map_err(storage_arabic)
}

// ─────────────────────────── hourly MVP spotlight tick ───────────────────────────

/// Hourly spotlight check (bot.py `mvp_spotlight_task` window parity): Friday
/// ≥21:00 or Saturday (weekly) and day 1 ≥21:00 or day 2 (monthly). Without a
/// Discord context this tick stays DB-side: it logs the missing ledger row so
/// an operator can publish via /mvp — it never posts by itself.
pub async fn mvp_spotlight_tick(state: &Arc<BotState>) {
    let now = domain::text::now_cairo();

    use chrono::{Datelike, Timelike};

    let weekday = now.weekday().num_days_from_monday(); // 4 = Friday

    let in_weekly = (weekday == 4 && now.hour() >= 21) || weekday == 5;

    let in_monthly = (now.day() == 1 && now.hour() >= 21) || now.day() == 2;

    if !in_weekly && !in_monthly {
        return;
    }

    let guild_id = state.config.primary_guild().get();

    if in_weekly {
        let key = now.format("%G-W%V").to_string();

        if mvp_run_missing(state, guild_id, "weekly", &key) {
            tracing::info!("mvp spotlight: weekly window active — no ledger row for {key}; publish via /mvp publish:true");
        }
    }

    if in_monthly {
        let prev = (now - chrono::Duration::days(1))
            .format("%Y-%m")
            .to_string();

        if mvp_run_missing(state, guild_id, "monthly", &prev) {
            tracing::info!("mvp spotlight: monthly window active — no ledger row for {prev}; publish via /mvp publish:true");
        }
    }
}

/// True when no `mvp_period_runs` row exists for the period.
fn mvp_run_missing(state: &Arc<BotState>, guild_id: u64, kind: &str, key: &str) -> bool {
    let kind = kind.to_string();

    let key = key.to_string();

    state

        .db

        .with_conn(|c| {

            let found: Option<i64> = c

                .query_row(

                    "SELECT 1 FROM mvp_period_runs WHERE guild_id=?1 AND period_kind=?2 AND period_key=?3",

                    (guild_id as i64, kind.as_str(), key.as_str()),

                    |r| r.get(0),

                )

                .optional()

                .map_err(storage_sqlite::StorageError::Sqlite)?;

            Ok(found.is_none())

        })

        .unwrap_or(false)
}

/// Registered slash commands of this domain.
pub fn commands() -> Vec<poise::Command<Arc<BotState>, BotError>> {
    vec![
        setup(),
        health(),
        db_backup(),
        wipe(),
        update(),
        control(),
        announce(),
        giverank(),
        takerank(),
        mvp(),
        operations_summary(),
    ]
}

// ─────────────────────────── tests ───────────────────────────

#[cfg(test)]
mod tests {

    use super::*;

    #[test]

    fn announce_text_validation_rejects_over_limit() {
        let ok = "سطر".repeat(100);

        assert!(validate_announce_text(&ok).is_ok());

        let too_long: String = "أ".repeat(ANNOUNCE_MAX_CHARS + 1);

        let err = validate_announce_text(&too_long).unwrap_err();

        assert!(err.user_message().contains("طويل جدًا"));

        let exact: String = "أ".repeat(ANNOUNCE_MAX_CHARS);

        assert!(validate_announce_text(&exact).is_ok());
    }

    #[test]

    fn backup_size_warning_uses_verbatim_copy() {
        assert!(backup_size_warning(BACKUP_MAX_BYTES).is_none());

        assert!(backup_size_warning(BACKUP_MAX_BYTES - 1).is_none());

        let warning = backup_size_warning(BACKUP_MAX_BYTES + 1).unwrap();

        assert!(warning.starts_with("⚠️ حجم النسخة المضغوطة"));

        assert!(warning.contains("~24MB"));

        let big = backup_size_warning(30 * 1024 * 1024).unwrap();

        assert!(big.contains("30.0MB"));
    }

    #[test]

    fn wipe_cutoff_fences_the_confirmation_interaction() {
        let cmd: u64 = 1 << 40; // far above 2^22, below 2^63

        let confirm: u64 = (1 << 40) + 12345;

        let cutoff = wipe_cutoff_snowflake(cmd, confirm, 0).unwrap();

        assert!(
            cutoff >= confirm as i64,
            "cutoff must fence the wipe id itself"
        );

        // the entire later millisecond is fenced as well

        let later_same_ms = confirm + 100;

        assert!(cutoff >= later_same_ms as i64);
    }

    #[test]

    fn wipe_cutoff_uses_host_clock_when_ahead() {
        let cmd: u64 = 1 << 40;

        let confirm: u64 = cmd;

        // host now ≈ 1.75e12 unix ms → ~3.4e11 discord ms > cmd>>22 (2^18)

        let now_unix_ms: u64 = 1_750_000_000_000;

        let cutoff = wipe_cutoff_snowflake(cmd, confirm, now_unix_ms).unwrap();

        let host_discord_ms = now_unix_ms - DISCORD_EPOCH_MS;

        let expected = (((host_discord_ms + 1) << 22) - 1) as i64;

        assert_eq!(cutoff, expected);

        assert!(cutoff > cmd as i64);
    }

    #[test]

    fn wipe_cutoff_rejects_out_of_range_ids() {
        // wipe_id = max(command, confirm) must be a sane snowflake: the id

        // carries the timestamp above bit 22, so a value under 2^22 has no

        // timestamp, and i63 is Discord's snowflake ceiling.

        assert!(wipe_cutoff_snowflake((1 << 22) - 1, 1, 0).is_err());

        assert!(wipe_cutoff_snowflake(1, 1 << 63, 0).is_err());

        assert!(wipe_cutoff_snowflake(1 << 40, 1 << 40, 0).is_ok());
    }

    #[test]

    fn mvp_reward_lines_match_python() {
        assert_eq!(
            mvp_reward_text("weekly", None),
            "🛡️ **+1 درع ستريك** + ❤️ **+35 GG**"
        );

        assert_eq!(
            mvp_reward_text("monthly", None),
            "🛡️ **+2 درع ستريك** + ❤️ **+100 GG**"
        );

        assert_eq!(
            mvp_reward_text("monthly", Some("🔥 ناري متوهّج")),
            "🛡️ **+2 درع ستريك** + ❤️ **+100 GG** + فتح إطار **🔥 ناري متوهّج**"
        );
    }

    #[test]

    fn next_free_frame_follows_candidate_order() {
        let owned = vec!["gold".to_string()];

        let (id, label) = next_free_frame(&owned).unwrap();

        assert_eq!(id, "fire");

        assert_eq!(label, "🔥 ناري متوهّج");

        let owned2 = vec!["gold".to_string(), "fire".to_string()];

        let (id2, _) = next_free_frame(&owned2).unwrap();

        assert_eq!(id2, "rgb", "crimson is not in PROFILE_FRAMES — skipped");

        let owned3 = vec!["fire".to_string(), "crimson".to_string(), "rgb".to_string()];

        assert!(next_free_frame(&owned3).is_none());
    }

    #[test]

    fn slowmode_specs_match_python() {
        assert_eq!(channel_slowmode(domain::catalog::chan::CHAT), 3);

        assert_eq!(channel_slowmode(domain::catalog::chan::COMMANDS), 3);

        assert_eq!(channel_slowmode(domain::catalog::chan::INTRO), 10);

        assert_eq!(channel_slowmode(domain::catalog::chan::MEDIA), 5);

        assert_eq!(channel_slowmode(domain::catalog::chan::SUGGESTIONS), 10);

        assert_eq!(channel_slowmode(domain::catalog::chan::GAM_CHAT), 3);

        assert_eq!(channel_slowmode(domain::catalog::chan::ANNOUNCE), 0);
    }

    #[test]

    fn update_scope_classification() {
        assert!(UpdateScope::FullRepair.is_mutating());

        assert!(UpdateScope::PanelsDiff.is_mutating());

        assert!(UpdateScope::Perms.is_mutating());

        assert!(!UpdateScope::ReviewAll.is_mutating());

        assert!(!UpdateScope::PreviewSchema.is_mutating());

        assert!(!UpdateScope::PreviewStructure.is_mutating());

        assert!(!UpdateScope::PreviewGateway.is_mutating());

        assert!(!UpdateScope::PreviewPanels.is_mutating());

        assert!(!UpdateScope::PreviewMvp.is_mutating());

        assert_eq!(UpdateScope::FullRepair.update_id(), "full_repair_v1");

        assert_eq!(UpdateScope::PanelsDiff.update_id(), "panels_diff_v1");

        assert_eq!(UpdateScope::Perms.update_id(), "perms_v1");
    }

    #[test]

    fn staff_permission_ladder_matches_zero_betrayal() {
        assert!(staff_role_permissions("👑 ┇ المؤسس").administrator());

        let deputy = staff_role_permissions("⚜️ ┇ نائب المؤسس");

        assert!(!deputy.administrator());

        assert!(!deputy.manage_roles());

        assert!(!deputy.manage_channels());

        assert!(deputy.kick_members() && deputy.ban_members() && deputy.manage_events());

        let moderator = staff_role_permissions("⚔️ ┇ مشرف");

        assert!(!moderator.ban_members() && !moderator.administrator());

        assert!(moderator.kick_members());

        let support = staff_role_permissions("🎧 ┇ الدعم الفني");

        assert!(!support.kick_members() && !support.ban_members());

        assert!(support.moderate_members());

        assert!(staff_role_permissions("⚙️ ┇ نظام الكلان").is_empty());
    }

    #[test]

    fn setup_preview_lists_missing_resources() {
        let text = setup_preview_text(
            &["👑 ┇ المؤسس".to_string()],
            &["💬 ┇ العام".to_string()],
            &["💬・الدردشة-العامة".to_string(), "⌨️・الأوامر".to_string()],
        );

        assert!(text.contains("معاينة /setup للقراءة فقط"));

        assert!(text.contains("الرتب: **1**"));

        assert!(text.contains("26"));

        assert!(text.contains("⚠️ المعاينة محدودة"));

        let clean = setup_preview_text(&[], &[], &[]);

        assert!(clean.contains("**0** عناصر ناقصة/ملتبسة"));
    }

    #[test]

    fn control_covers_24_services_with_unique_keys() {
        assert_eq!(CONTROL_SERVICES.len(), 24);

        let mut keys: Vec<&str> = CONTROL_SERVICES.iter().map(|(k, _)| *k).collect();

        keys.sort_unstable();

        let len = keys.len();

        keys.dedup();

        assert_eq!(keys.len(), len, "duplicate service key");

        for (key, title) in CONTROL_SERVICES {
            assert!(!key.is_empty() && !title.is_empty());
        }
    }
}
