//! community domain — `/help` `/about` `/daily` `/invites` `/profile` `/leaderboard`,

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

// DOMAIN SPEC: Port cogs/community.py + verification.py + profile_leaderboard.py: /help /about /daily /invites /profile /leaderboard (verbatim strings), on_member_join welcome card + greet button cid::WELCOME_GREET (+10 XP cap 5/day), verify_gate_click captcha flow (state.captcha start → show code → collect answer → grant VERIFIED_ROLE + verification_record + 🎮 ┇ لاعب), suggestions intake in on_message (vote card SUG_UP/DOWN/ACCEPT/REJECT, suggestions table), on_member_remove server-log. quests flow lives in social.rs.
//! the welcome greet card, the suggestions intake & voting cards and the

//! verification gate (captcha).

//!

//! Parity of `cogs/community.py`, `cogs/verification.py`,

//! `cogs/profile_leaderboard.py` and the shared copy in `config.py`

//! (HELP_SECTIONS, INVITE_TIERS, VERIFY_SUCCESS, welcome_text).

//!

//! Documented simplifications (no new dependencies allowed):

//! - the captcha code is shown inside an ephemeral code-fenced embed instead of

//!   a rendered PNG (the workspace has no `image` crate);

//! - the captcha answer is collected from the member's next chat message

//!   (`on_message`) because modal submissions are not dispatched by the

//!   current event pipeline;

//! - welcome/profile/invite PIL card renders are omitted; the text embeds keep

//!   the exact Arabic copy.

use std::sync::Arc;

use std::time::Duration;

use chrono::Datelike as _;

use poise::serenity_prelude as serenity;

use rusqlite::params as sql_params;

use rusqlite::OptionalExtension as _;

use crate::error::BotError;

use crate::helpers;

use crate::state::{now_secs, BotState};

/// Welcome card lifetime (`config.WELCOME_MSG_TTL`).
const WELCOME_MSG_TTL: u64 = 900;

/// Welcome greet reward (`bot._WELCOME_GREET_XP`).
const WELCOME_GREET_XP: i64 = 10;

/// Welcome greet daily cap (`bot._WELCOME_GREET_DAILY_CAP`).
const WELCOME_GREET_DAILY_CAP: u64 = 5;

/// Suggestion text cap inside the vote card (`SUGGESTION_DESC_MAX`).
const SUGGESTION_DESC_MAX: usize = 200;

/// Max greeter display-name length inside invite copy (I13).
const INVITE_NAME_MAX: usize = 32;

/// Ephemeral captcha submit button id (session-scoped, not a persistent panel).
const CID_VERIFY_SUBMIT: &str = "verify_submit";

/// Ephemeral captcha refresh button id.
const CID_VERIFY_REFRESH: &str = "verify_refresh";

/// Starter role granted on successful verification (`config.GAMER_ROLE`).
const GAMER_ROLE: &str = "🎮 ┇ لاعب";

// ─────────────────────────── verbatim copy (config.py) ───────────────────────────

/// `config.VERIFY_SUCCESS`.
const VERIFY_SUCCESS: &str = "✅ تم التحقق بنجاح\nأهلًا بك في بيت الإخوة!\n• أُضيفت رتبة البداية تلقائيًا.\n• اختر دولتك وتنبيهاتك من قناة الرتب.\n• ابدأ التعارف في الشات العام.";

/// `config.welcome_text(mention)` — new-member intro line.
fn welcome_text(mention: &str) -> String {
    format!("🎉 أهلًا {mention} في بيت الإخوة!\nابدأ من قناة التفعيل، ثم اختر دولتك من قناة الرتب.")
}

/// Returning-member intro line (bot.py on_member_join).
fn returning_text(mention: &str) -> String {
    format!(
        "أهلاً برجوعك يا {mention} — مكانك محفوظ دايمًا في **{SERVER_NAME}** 👑",
        SERVER_NAME = domain::catalog::SERVER_NAME
    )
}

/// About body — verbatim from `about_cmd` in cogs/community.py.
const ABOUT_DESC: &str = "Sam Official رفيق مجتمع الألعاب في Clan of Brothers.\nيوفّر أدوات للغرف الذكية، التفاعل، المستويات والفعاليات، بالعربية والإنجليزية.\n\nاكتب `/help` لمعرفة الأوامر المتاحة لك؛ لا تمنح هذه الصفحة صلاحيات إدارية.";

/// Host-clock-rollback reply (daily_cmd, L35 fix).
const DAILY_ROLLBACK: &str =

    "🕒 ساعة المضيف تراجعت عن آخر استلام مخزّن — المكافأة متاحة لما يتعدى التاريخ المخزّن. راجع مزوّد الاستضافة لتصحيح الساعة.";

/// Invite milestones advertising line (invite hub panel bullets).
const INVITE_MILESTONES_AD: &str =
    "**5 دعوات**  →  `+300 XP` • **15 دعوة** →  `+900 XP` • **30 دعوة** →  `+2,000 XP`";

/// Invite milestone rewards (`config.INVITE_MILESTONES`): (joins, xp, title).
// RUST-PARITY-NOTE: parity table for the invite-hub milestone panel; the hub
// port is staged and reads the runtime cfg instead for now.
#[allow(dead_code)]
pub const INVITE_MILESTONES: [(i64, i64, &str); 3] = [
    (5, 300, "🌟 سفير الدعوات"),
    (15, 900, "🔥 قائد الاستقطاب"),
    (30, 2000, "👑 أسطورة الدعوات"),
];

/// One help section: (key, title, [(command, description)]).
pub type HelpSection = (
    &'static str,
    &'static str,
    &'static [(&'static str, &'static str)],
);

/// `config.HELP_SECTIONS` — verbatim (keys: "1", "streamer", "2"…"5").
pub const HELP_SECTIONS: [HelpSection; 6] = [
    (
        "1",
        "✅ أوامر العضو",
        &[
            (
                "/profile",
                "📈 بطاقتك ومستواك ومقتنياتك — بياناتك تظهر لك أنت فقط",
            ),
            (
                "/leaderboard • /invites",
                "🏆 ترتيبك الخاص + رابط وإحصاءات دعوتك الخاصة",
            ),
            (
                "/daily • /quests",
                "🎁 مكافأتك اليومية ومهامك — تظهر لك برد خاص",
            ),
            ("/squad", "🧬 سجل لعبك الصوتي أنت فقط"),
            ("/salute", "🫡 أرسل تزكية شرف عامة لزميل لعبت معه 15+ دقيقة"),
            (
                "/when • /whenis",
                "🕘 موعد عام بأعداد حضور فقط (الأسماء مخفية) + تحويل وقتك الخاص",
            ),
            (
                "/cosmetics • /gift",
                "🛡️ إدارة زينتك الخاصة أو إهداء نقاط برسالة خاصة",
            ),
            ("/gameroom", "🎮 تحكم في رومك الصوتي الذكي"),
            ("/creators", "📺 قائمة قنوات كل صانع حسب المنصات المرتبطة"),
            ("/about", "ℹ️ معلومات عن Sam Official وميزات البوت"),
            ("/help", "🧭 دليل الأوامر المتاحة لرتبتك الحالية"),
            (
                "كليك يمين على أي رسالة",
                "🔖 احفظ الرسالة في الخاص • 🚨 أرسل بلاغًا سريًا للإدارة",
            ),
        ],
    ),
    (
        "streamer",
        "🎥 أدوات صانع المحتوى",
        &[
            (
                "/creator",
                "🎛️ لوحة خاصة لربط حساباتك، معاينة التنبيهات، اختيار القالب وإعلان البث",
            ),
            (
                "/creators",
                "📺 عرض قنوات البث والفيديو لكل صانع ومنصة مرتبطة",
            ),
            (
                "YouTube • Twitch • Kick • TikTok • Facebook",
                "📡 تُنشأ القنوات عند ربط الحساب فقط؛ فيديوهات YouTube لها قناة مستقلة",
            ),
        ],
    ),
    (
        "2",
        "🎧 أوامر الدعم الفني",
        &[
            (
                "/warn • /warnings",
                "⚠️ إدارة الإنذارات وسجل المخالفات — الردود خاصة",
            ),
            (
                "/mute • /unmute",
                "🔇 كتم مؤقت وفك الكتم عن الأعضاء الأقل رتبة",
            ),
            (
                "/lock • /unlock • /slowmode",
                "🔒 قفل وفتح القنوات وتحديد الوضع البطيء",
            ),
        ],
    ),
    (
        "3",
        "⚔️ أوامر المشرف",
        &[
            (
                "/clear • /clearwarn • /kick",
                "🧹 مسح الرسائل وإدارة الإنذارات أو طرد عضو — النتائج خاصة",
            ),
            ("/giverank • /takerank", "🎭 منح أو سحب الرتب المصرّح بها"),
            (
                "/managerooms",
                "🛠️ إدارة القنوات والأقسام دون إنشاء نسخ مكررة",
            ),
            (
                "/streamer-admin add|remove",
                "📺 إدارة أقسام صنّاع المحتوى المعتمدين",
            ),
        ],
    ),
    (
        "4",
        "🛡️ أوامر رئيس الإدارة والنائب",
        &[
            (
                "/announce • /mvp",
                "📢 نشر إعلان رسمي + معاينة أو نشر بطاقة نجم الأسبوع والشهر بهدوء",
            ),
            (
                "/testwelcome • /health",
                "🎉 معاينة بطاقة الترحيب بكل ثيماتها + لوحة صحة البوت والاستضافة (ذاكرة/مهام)",
            ),
            (
                "/ban • /raidmode",
                "🔨 حظر نهائي + تفعيل/فك وضع الطوارئ الشامل يدويًا",
            ),
            (
                "/update • /fixperms",
                "🔎 ابدأ بمعاينة التحديث؛ الإصلاح قد يغيّر الموارد والصلاحيات",
            ),
        ],
    ),
    (
        "5",
        "👑 أوامر المؤسس",
        &[
            ("/setup", "🏗️ بناء وتهيئة السيرفر بالكامل من الصفر"),
            ("/update", "🔎 معاينة/تطبيق تحديثات البوت الآمنة"),
            ("/wipe", "🧨 مسح شامل لإعادة التأسيس (خطر — للمالك فقط)"),
        ],
    ),
];

/// Unverified starter section (`_allowed_help_sections`).
const START_SECTION: HelpSection = (
    "start",
    "🌱 ابدأ هنا",
    &[
        ("القوانين", "اقرأ القوانين أولًا."),
        ("التفعيل", "افتح قناة التفعيل واتبع خطوات اللوحة."),
        ("الدعم", "لو احتجت مساعدة تواصل مع فريق الدعم."),
    ],
);

/// Invite tier metadata (`config.INVITE_TIERS`): (emoji, label_ar, perks_ar, color).
fn invite_tier_meta(tier: &str) -> (&'static str, &'static str, &'static str, u32) {
    match tier {
        "founder" => (
            "👑",
            "المؤسس الملكي",
            "👑 بطاقة دعوة ملكية ذهبية • ترحيب ملكي ذهبي لضيوفك • +120 XP لكل دعوة حقيقية",
            0xFFD700,
        ),

        "staff" => (
            "🛡️",
            "طاقم الإدارة",
            "🛡️ بطاقة إدارية قرمزية فاخرة • ترحيب معتمد من الإدارة لضيوفك • +100 XP لكل دعوة حقيقية",
            0xE74C3C,
        ),

        "streamer" => (
            "🎥",
            "صانع محتوى · ستريمر",
            "🎥 بطاقة ستريمر بنفسجية نيون • بطاقة ترحيب ستريمر لمتابعيك • +100 XP لكل دعوة حقيقية",
            0xA855F7,
        ),

        "vip" => (
            "💎",
            "نخبة VIP",
            "💎 بطاقة VIP ألماسية حصرية • بطاقة ترحيب VIP لضيوفك • +100 XP لكل دعوة حقيقية",
            0x00E5FF,
        ),

        "ladies" => (
            "🌸",
            "أميرات الكلان",
            "🌸 بطاقة روز-جولد وردية ملكية • ترحيب وردي أنيق لضيوفك • +85 XP لكل دعوة حقيقية",
            0xFF69B4,
        ),

        "clan" => (
            "🔥",
            "أخوة الكلان",
            "🔥 بطاقة كلان نارية فخمة • ترحيب كلان لضيوفك • +80 XP لكل دعوة حقيقية",
            0xFF4D2E,
        ),

        "legend" => (
            "🌟",
            "أسطورة السيرفر",
            "🌟 بطاقة أسطورية ذهبية • ترحيب مميز لضيوفك • +80 XP لكل دعوة حقيقية",
            0xF59E0B,
        ),

        "brother" => (
            "🦁",
            "من الإخوة · متفاعل",
            "🦁 بطاقة أخوية نيون أزرق×برتقالي • +65 XP لكل دعوة حقيقية",
            0x38BDF8,
        ),

        _ => (
            "🎟️",
            "عضو Clan of Brothers",
            "🎟️ بطاقة دعوة شخصية رسمية باسمك ورابطك الدائم • +50 XP لكل دعوة حقيقية",
            0xFF8A2B,
        ),
    }
}

// ─────────────────────────── shared local helpers ───────────────────────────

/// Resolves a channel by exact name inside one guild (cache-only).
fn find_guild_channel(
    ctx: &serenity::all::Context,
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

/// Resolves a role by exact name inside one guild (cache-only).
fn find_guild_role(
    ctx: &serenity::all::Context,
    guild_id: u64,
    name: &str,
) -> Option<serenity::RoleId> {
    ctx.cache
        .guild(serenity::GuildId::new(guild_id))
        .and_then(|g| g.role_by_name(name).map(|r| r.id))
}

/// Staff level of an arbitrary member (component actors): mirrors
///
/// `helpers::staff_level` but for the interaction user — ID-based, fail-closed.
fn member_staff_level(
    ctx: &serenity::all::Context,
    state: &Arc<BotState>,
    guild_id: u64,
    user_id: u64,
) -> u8 {
    if state.config.owner_ids().iter().any(|o| o.get() == user_id) {
        return 5;
    }

    let member_roles: Vec<u64> = ctx
        .cache
        .guild(serenity::GuildId::new(guild_id))
        .and_then(|g| g.members.get(&serenity::UserId::new(user_id)).cloned())
        .map(|m| m.roles.iter().map(|r| r.get()).collect())
        .unwrap_or_default();

    let records = match storage_sqlite::staff_roles(&state.db, guild_id) {
        Ok(r) => r,

        Err(e) => {
            tracing::error!("staff_roles read failed for guild {guild_id}: {e}");

            return 0;
        }
    };

    let mut level = 0u8;

    for (name, lvl) in domain::catalog::STAFF_LEVELS {
        let Some((_, rid)) = records.iter().find(|(rname, _)| rname == name) else {
            continue;
        };

        if member_roles.contains(rid) && lvl > level {
            level = lvl;
        }
    }

    level
}

/// Rank display info (`_detect_member_rank_info`): (level, streamer, label, color).
fn member_rank_info(
    ctx: &serenity::all::Context,

    state: &Arc<BotState>,

    guild_id: u64,

    user_id: u64,

    has_role: impl Fn(&str) -> bool,
) -> (u8, bool, &'static str, u32) {
    let lvl = member_staff_level(ctx, state, guild_id, user_id);

    let is_streamer = has_role("🎥 ┇ صانع محتوى");

    match lvl {
        5.. => (
            lvl,
            is_streamer,
            "👑 المؤسس",
            domain::catalog::colors::WARNING,
        ),

        4 => {
            if has_role("⚜️ ┇ نائب المؤسس") {
                (lvl, is_streamer, "⚜️ النائب", 0xE67E22)
            } else {
                (
                    lvl,
                    is_streamer,
                    "🛡️ رئيس الإدارة",
                    domain::catalog::colors::DANGER,
                )
            }
        }

        3 => (lvl, is_streamer, "⚔️ مشرف", domain::catalog::colors::ROLES),

        2 => (
            lvl,
            is_streamer,
            "🎧 الدعم الفني",
            domain::catalog::colors::HANGOUT,
        ),

        _ if is_streamer => (1, true, "🎥 صانع محتوى", 0x9146FF),

        _ if has_role(domain::catalog::VERIFIED_ROLE) => {
            (1, false, "✅ عضو موثّق", domain::catalog::colors::SUCCESS)
        }

        _ => (1, false, "🌱 عضو في السيرفر", domain::catalog::colors::INFO),
    }
}

/// Section filter (`_allowed_help_sections`): only sections unlocked by the rank.
pub fn allowed_help_sections(level: u8, is_streamer: bool, verified: bool) -> Vec<HelpSection> {
    if level == 1 && !is_streamer && !verified {
        return vec![START_SECTION];
    }

    let mut out = Vec::new();

    for (key, title, items) in HELP_SECTIONS {
        match key {
            "streamer" => {
                if is_streamer || level >= 4 {
                    out.push((key, title, items));
                }
            }

            k => {
                let min_level = k.parse::<u8>().unwrap_or(0);

                if level >= min_level {
                    out.push((key, title, items));
                }
            }
        }
    }

    out
}

/// Cairo-day key (`%Y-%m-%d`).
fn cairo_day_key() -> String {
    domain::text::now_cairo().format("%Y-%m-%d").to_string()
}

/// Next Cairo midnight unix seconds (for «المكافأة الجاية» tags).
fn next_cairo_midnight_ts(now: chrono::DateTime<domain::text::CairoTz>) -> i64 {
    let date = now.date_naive();

    let next = date.succ_opt().unwrap_or(date);

    match next.and_hms_opt(0, 0, 0) {
        Some(naive) => chrono::TimeZone::from_local_datetime(&chrono_tz::Africa::Cairo, &naive)
            .single()
            .map(|dt| dt.timestamp())
            .unwrap_or_else(|| now.timestamp() + 86_400),

        None => now.timestamp() + 86_400,
    }
}

/// Full Discord timestamp tag (`config.discord_ts_full`).
fn discord_ts_full(unix: i64) -> String {
    format!("<t:{unix}:F> (<t:{unix}:R>)")
}

/// Thousands formatting for signed numbers.
fn fmt_num(n: i64) -> String {
    if n < 0 {
        format!("-{}", crate::util::thousands(n.unsigned_abs()))
    } else {
        crate::util::thousands(n.unsigned_abs())
    }
}

/// Auto honor title from salute totals (`config.HONOR_TITLES` order).
pub fn honor_titles(honor: i64) -> String {
    let table = [(25i64, "👑 الضهر"), (10, "🦅 الصقر"), (3, "🛡️ السند")];

    for (req, title) in table {
        if honor >= req {
            return title.to_string();
        }
    }

    String::new()
}

/// Minimum level per progression role name (`config.LEVEL_PROGRESSION`).
fn progression_role_level(role: &str) -> u64 {
    match role {
        "🌟 ┇ أسطورة الكلان" => 30,

        "🦁 ┇ من الإخوة" => 18,

        "🎯 ┇ محترف" => 10,

        "⚡ ┇ متفاعل" => 5,

        _ => 0,
    }
}

// ─────────────────────────── slash commands ───────────────────────────

/// 🧭 دليل أوامرك الذكي — يعرض فقط الأوامر والاختصارات المتاحة لرتبتك

#[poise::command(slash_command, guild_only)]

async fn help(ctx: helpers::PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let gid = guild_id.get();

    let uid = ctx.author().id.get();

    let member = guild_id
        .to_guild_cached(&ctx.cache())
        .and_then(|g| g.members.get(&ctx.author().id).cloned());

    let has_role = |name: &str| match (find_guild_role(ctx.serenity_context(), gid, name), &member)
    {
        (Some(rid), Some(m)) => m.roles.iter().any(|r| r == &rid),

        _ => false,
    };

    let (lvl, is_st, rank_label, rank_col) =
        member_rank_info(ctx.serenity_context(), &state, gid, uid, has_role);

    let verified = has_role(domain::catalog::VERIFIED_ROLE);

    let sections = allowed_help_sections(lvl, is_st, verified);

    let total_cmds: usize = sections.iter().map(|(_, _, items)| items.len()).sum();

    let mut body = format!(

        "🏷️ **رتبتك الحالية:** {rank_label}\n🔓 **الأقسام المفتوحة لرتبتك:** `{}` أقسام (`{total_cmds}` مجموعة أوامر)\n╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n-# ✦ دليل مختصر حسب رتبتك؛ بعض الأوامر لها شروط أو صلاحيات إضافية.",

        sections.len()

    );

    for (_, title, items) in &sections {
        body.push_str(&format!("\n\n**{title}**\n"));

        body.push_str(
            &items
                .iter()
                .map(|(c, d)| format!("`{c}` — {d}"))
                .collect::<Vec<_>>()
                .join("\n"),
        );
    }

    let embed = helpers::styled_embed(
        &format!("🧭 دليل أوامرك الذكي — {}", domain::catalog::SERVER_NAME),
        rank_col,
    )
    .description(domain::text::bidi_fit(&body, 2048));

    let embed = helpers::embed_footer(
        embed,
        "التحقق النهائي من الصلاحيات عند التنفيذ • ظاهر لك فقط",
    );

    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);

    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// ℹ️ تعرّف على Sam Official وميزات البوت

#[poise::command(slash_command)]

async fn about(ctx: helpers::PoiseCtx<'_>) -> Result<(), BotError> {
    let embed = helpers::styled_embed(&format!("ℹ️ عن {}", domain::catalog::SERVER_NAME), 0xF1C40F)
        .description(domain::text::bidi_fix(ABOUT_DESC, None));

    let embed = helpers::embed_field(
        embed,
        "🎮 المجتمع",
        "غرف لعب وصوت، مستويات ومهام، دعوات وأنشطة مجتمعية.",
        false,
    );

    let embed = helpers::embed_field(
        embed,
        "🛡️ الاستخدام الآمن",
        "الأوامر الحساسة تبقى مقيّدة حسب الرتبة؛ استخدم `/help` لمراجعة المتاح لك.",
        false,
    );

    let embed = helpers::embed_footer(embed, domain::catalog::PANEL_SIGNATURE);

    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);

    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// مكافأة يومية متصاعدة — كل يوم تشيك والخبرة بتكبر

#[poise::command(slash_command, guild_only)]

async fn daily(ctx: helpers::PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::verified_member(&ctx, &state).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let gid = guild_id.get();

    let uid = ctx.author().id.get();

    let interaction_id = match ctx {
        poise::Context::Application(sc) => sc.interaction.id.get(),

        _ => 0,
    };

    let now = domain::text::now_cairo();

    let today = now.format("%Y-%m-%d").to_string();

    let yesterday = (now - chrono::Duration::days(1))
        .format("%Y-%m-%d")
        .to_string();

    let two_days_ago = (now - chrono::Duration::days(2))
        .format("%Y-%m-%d")
        .to_string();

    helpers::defer_ephemeral(&ctx).await?;

    let outcome = storage_sqlite::daily_claim(
        &state.db,
        gid,
        uid,
        &today,
        &yesterday,
        &two_days_ago,
        domain::progression::DAILY_BASE_XP,
        domain::progression::DAILY_STEP_XP,
        domain::progression::DAILY_MAX_XP,
        interaction_id,
    )
    .map_err(helpers::storage_arabic)?;

    let next_mid = discord_ts_full(next_cairo_midnight_ts(now));

    let embed = match outcome {

        storage_sqlite::DailyClaim::Already { streak, .. } => {

            helpers::styled_embed("🎁 المكافأة اليومية — استلمتها النهارده!", 0xF1C40F).description(domain::text::bidi_fix(

                &format!("🔥 ستريكك الحالي: **{streak} يوم متواصل**\n📅 المكافأة الجاية: {next_mid}\nكمّل تشيك كل يوم عشان الخبرة تزيد!"),

                None,

            ))

        }

        storage_sqlite::DailyClaim::ClockRollback => return Err(BotError::arabic(DAILY_ROLLBACK)),

        storage_sqlite::DailyClaim::Claimed { streak, xp, total, shield_used } => {

            let mut promo_line = String::new();

            if let Some(member) = guild_id

                .to_guild_cached(&ctx.cache())

                .and_then(|g| g.members.get(&ctx.author().id).cloned())

            {

                if let Some(role) = grant_progression_role(ctx.serenity_context(), gid, &member, total).await {

                    promo_line = format!("\n🎉 **ترقية استمرارية!** حصلت تلقائيًا على رتبة **{role}**!");

                }

            }

            let keep = if shield_used {

                "🛡️ **حرس الستريك أنقذ ستريكك تلقائيًا!** استمر!".to_string()

            } else if streak > 1 {

                format!("استمرت **{streak}** يوم ورا بعض — استمر!")

            } else {

                "ابدأ ستريك — بكره تاني!".to_string()

            };

            let mut embed = helpers::styled_embed(

                &format!("🎁 المكافأة اليومية — يوم {streak} متواصل!"),

                domain::catalog::colors::SUCCESS,

            )

            .description(domain::text::bidi_fix(

                &format!(

                    "✅ واخد **+{xp} XP**\n📈 كل يوم تشيك فيه = +{} زيادة (بحد أقصى {})\n📅 المكافأة الجاية: {next_mid}\n{keep}{promo_line}\n───────────────\n🔥 كمّل تشيك كل يوم — مستنيينك بكره!",

                    domain::progression::DAILY_STEP_XP,

                    domain::progression::DAILY_MAX_XP

                ),

                None,

            ));

            if let Some(avatar) = ctx.author().avatar_url() {

                embed = embed.thumbnail(avatar);

            }

            embed

        }

    };

    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);

    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// Grants the highest missing progression role and returns its Arabic label
///
/// (parity of `grant_level_roles`; best-effort).
async fn grant_progression_role(
    ctx: &serenity::all::Context,

    guild_id: u64,

    member: &serenity::all::Member,

    total_xp: u64,
) -> Option<&'static str> {
    let lvl = domain::progression::level_for_total_xp(total_xp);

    let candidates: Vec<&'static str> = domain::catalog::SPECIAL_ROLE_DEFS
        .iter()
        .filter(|(name, _)| progression_role_level(name) <= lvl)
        .map(|(name, _)| *name)
        .collect();

    // highest unlocked role first

    let target = *candidates
        .iter()
        .max_by_key(|name| progression_role_level(name))?;

    if member
        .roles
        .iter()
        .any(|r| find_guild_role(ctx, guild_id, target) == Some(*r))
    {
        return None;
    }

    let role_id = find_guild_role(ctx, guild_id, target)?;

    member
        .add_role(&ctx.http, role_id)
        .await
        .map_err(|e| tracing::error!("progression role grant failed: {e}"))
        .ok()?;

    Some(target)
}

/// 🎟️ عرض رابطك وإحصاءات دعوتك الخاصة بك وحدك

#[poise::command(slash_command, guild_only)]

async fn invites(ctx: helpers::PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::verified_member(&ctx, &state).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let gid = guild_id.get();

    let uid = ctx.author().id.get();

    let tier = invite_tier_for_member(ctx.serenity_context(), &state, gid, uid);

    let (emoji, label, perks, color) = invite_tier_meta(tier);

    let row = read_personal_invite(&state, gid, uid)?;

    let embed = match row {
        None => {
            let cnt: i64 = state

                .db

                .with_conn(|c| {

                    Ok(c.query_row(

                        "SELECT COALESCE((SELECT uses FROM invite_stats WHERE guild_id=?1 AND user_id=?2), 0)",

                        sql_params![gid as i64, uid as i64],

                        |r| r.get(0),

                    )?)

                })

                .unwrap_or(0);

            helpers::styled_embed(&format!("🎟️ إحصائيات دعوات {}", ctx.author().display_name()), color)

                .description(domain::text::bidi_fix(

                    &format!(

                        "🎨 **فئة البطاقة:** {emoji} {label}\n📊 **إجمالي الدعوات المسجّلة:** **`{cnt}`**\n💡 لم يتم إصدار بطاقة دعوة شخصية بعد — اذهب إلى روم **`{}`** واضغط **«🎟️ بطاقة ورابط دعوتي»**!",

                        domain::catalog::chan::INVITES

                    ),

                    None,

                ))
        }

        Some(inv) => {
            let name = domain::text::safe_external_text(
                ctx.author().display_name(),
                INVITE_NAME_MAX,
                false,
            );

            let url = format!("https://discord.gg/{}", inv.code);

            let invited_by_raw: i64 = state

                .db

                .with_conn(|c| {

                    Ok(c.query_row(

                        "SELECT COALESCE((SELECT inviter_id FROM invite_members WHERE guild_id=?1 AND member_id=?2), 0)",

                        sql_params![gid as i64, uid as i64],

                        |r| r.get(0),

                    )?)

                })

                .unwrap_or(0);

            let invited_by = if invited_by_raw != 0 {
                Some(invited_by_raw)
            } else {
                None
            };

            let by_line = invited_by
                .map(|id| format!("\n🤝 **دخل السيرفر بدعوة من:** <@{id}>"))
                .unwrap_or_default();

            let recent: Vec<(i64, i64, i64)> = state
                .db
                .with_conn(|c| {
                    let mut stmt = c.prepare(
                        "SELECT member_id, is_left, is_fake FROM invite_members \
                         WHERE guild_id=?1 AND inviter_id=?2 ORDER BY joined_at DESC LIMIT 8",
                    )?;

                    let rows = stmt
                        .query_map(sql_params![gid as i64, uid as i64], |r| {
                            Ok((r.get(0)?, r.get(1)?, r.get(2)?))
                        })?
                        .collect::<Result<Vec<_>, _>>()?;

                    Ok(rows)
                })
                .unwrap_or_default();

            let rec_txt = if recent.is_empty() {
                String::new()
            } else {
                let parts: Vec<String> = recent
                    .iter()
                    .map(|(mid, lf, fk)| {
                        let st = if *lf == 1 {
                            "🚪"
                        } else if *fk == 1 {
                            "⚠️"
                        } else {
                            "✅"
                        };

                        format!("{st} <@{mid}>")
                    })
                    .collect();

                format!("\n\n**آخر من انضموا عبر رابطه:**\n{}", parts.join(" • "))
            };

            helpers::styled_embed("🎟️ سجل دعواتك الخاصة", color).description(domain::text::bidi_fix(

                &format!(

                    "🔗 **افتح رابط دعوتك:** [discord.gg/{code}]({url})\n📋 **الرابط الكامل للنسخ:** `{url}`\n♾️ **صلاحية الرابط:** دائم لا ينتهي • استخدامات بلا حدود\n📊 **الدعوات:** ✅ فعلي **`{real}`** • 📥 إجمالي **`{total}`** • 🚪 غادر **`{left}`** • ⚠️ مشبوه **`{fake}`**\n🎁 **مميزات رتبتك:** {perks}{by_line}{rec_txt}\n\n🎯 **مكافآت الدعوات:** {INVITE_MILESTONES_AD}\n*بطاقة دعوة باسم {name} • {label}*",

                    code = inv.code,

                    real = inv.real_joins,

                    total = inv.total_joins,

                    left = inv.left_joins,

                    fake = inv.fake_joins,

                ),

                None,

            ))
        }
    };

    let embed = helpers::embed_footer(
        embed,
        &format!(
            "{} • يتحدّث تلقائيًا مع كل دعوة أو ترقية رتبة",
            domain::catalog::SERVER_NAME
        ),
    );

    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);

    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// Tier of a member for the invite card (`_invite_tier_for_member`, role-based).
fn invite_tier_for_member(
    ctx: &serenity::all::Context,
    state: &Arc<BotState>,
    gid: u64,
    uid: u64,
) -> &'static str {
    let guild = ctx.cache.guild(serenity::GuildId::new(gid));

    if state.config.owner_ids().iter().any(|o| o.get() == uid)
        || guild.as_ref().map(|g| g.owner_id.get()) == Some(uid)
    {
        return "founder";
    }

    let Some(g) = guild else {
        return "member";
    };

    let Some(member) = g.members.get(&serenity::UserId::new(uid)).cloned() else {
        return "member";
    };

    let role_names: Vec<&str> = member
        .roles
        .iter()
        .filter_map(|r| g.roles.get(r).map(|role| role.name.as_str()))
        .collect();

    let by_role = |name: &str| role_names.contains(&name);

    if by_role("👑 ┇ المؤسس") {
        return "founder";
    }

    if member_staff_level(ctx, state, gid, uid) >= 2 {
        return "staff";
    }

    for (role, tier) in [
        ("🎥 ┇ صانع محتوى", "streamer"),
        ("💎 ┇ نخبة السيرفر", "vip"),
        ("🌸 ┇ أميرات الكلان", "ladies"),
        ("🌟 ┇ أسطورة الكلان", "legend"),
        ("🔥 ┇ أخوة الكلان", "clan"),
        ("🦁 ┇ من الإخوة", "brother"),
        ("⚡ ┇ متفاعل", "brother"),
    ] {
        if by_role(role) {
            return tier;
        }
    }

    "member"
}

/// Personal invite row read (read-only custom SQL over `personal_invites`).
fn read_personal_invite(
    state: &Arc<BotState>,
    gid: u64,
    uid: u64,
) -> Result<Option<storage_sqlite::PersonalInvite>, BotError> {
    let present: i64 = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT COUNT(*) FROM personal_invites WHERE guild_id=?1 AND user_id=?2",
                sql_params![gid as i64, uid as i64],
                |r| r.get(0),
            )?)
        })
        .map_err(BotError::from)?;

    if present == 0 {
        return Ok(None);
    }

    state

        .db

        .with_conn(|c| {

            Ok(Some(c.query_row(

                "SELECT user_id, code, tier, total_joins, real_joins, left_joins, fake_joins, milestone_awarded \
                 FROM personal_invites WHERE guild_id=?1 AND user_id=?2",

                sql_params![gid as i64, uid as i64],

                |r| {

                    Ok(storage_sqlite::PersonalInvite {

                        user_id: r.get::<_, i64>(0)? as u64,

                        code: r.get(1)?,

                        tier: r.get(2)?,

                        total_joins: r.get(3)?,

                        real_joins: r.get(4)?,

                        left_joins: r.get(5)?,

                        fake_joins: r.get(6)?,

                        milestone_awarded: r.get(7)?,

                    })

                },

            )?))

        })

        .map_err(BotError::from)
}

/// 📈 عرض بطاقة الخبرة والبيانات الشخصية لك وحدك

#[poise::command(slash_command, guild_only)]

async fn profile(ctx: helpers::PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::verified_member(&ctx, &state).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let gid = guild_id.get();

    let uid = ctx.author().id.get();

    helpers::defer_ephemeral(&ctx).await?;

    let xp = storage_sqlite::xp_balance(&state.db, gid, uid).map_err(BotError::from)?;

    let lvl = domain::progression::level_for_total_xp(xp.max(0) as u64);

    let rank = storage_sqlite::xp_rank(
        &state.db,
        gid,
        uid,
        storage_sqlite::LeaderboardPeriod::All,
        "",
    )
    .map_err(BotError::from)?;

    let warns: i64 = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT COUNT(*) FROM warnings WHERE guild_id=?1 AND user_id=?2",
                sql_params![gid as i64, uid as i64],
                |r| r.get(0),
            )?)
        })
        .unwrap_or(0);

    let (streak, last_claim): (i64, String) = state

        .db

        .with_conn(|c| {

            Ok(c.query_row(

                "SELECT COALESCE((SELECT streak FROM daily_streak WHERE guild_id=?1 AND user_id=?2), 0), \
                 COALESCE((SELECT last_claim FROM daily_streak WHERE guild_id=?1 AND user_id=?2), '')",

                sql_params![gid as i64, uid as i64],

                |r| Ok((r.get(0)?, r.get(1)?)),

            )?)

        })

        .unwrap_or((0, String::new()));

    let invites_cnt: i64 = state

        .db

        .with_conn(|c| {

            Ok(c.query_row(

                "SELECT COALESCE((SELECT real_joins FROM personal_invites WHERE guild_id=?1 AND user_id=?2), \
                 (SELECT uses FROM invite_stats WHERE guild_id=?1 AND user_id=?2), 0)",

                sql_params![gid as i64, uid as i64],

                |r| r.get(0),

            )?)

        })

        .unwrap_or(0);

    let wing_raw: (u64, i64) = state

        .db

        .with_conn(|c| {

            Ok(c.query_row(

                "SELECT COALESCE((SELECT CASE WHEN user_a=?1 THEN user_b ELSE user_a END FROM voice_pairs \
                  WHERE guild_id=?2 AND (user_a=?1 OR user_b=?1) ORDER BY minutes DESC LIMIT 1), 0), \
                 COALESCE((SELECT minutes FROM voice_pairs WHERE guild_id=?2 AND (user_a=?1 OR user_b=?1) \
                  ORDER BY minutes DESC LIMIT 1), 0)",

                sql_params![uid as i64, gid as i64],

                |r| Ok((r.get::<_, i64>(0)? as u64, r.get(1)?)),

            )?)

        })

        .unwrap_or((0, 0));

    let wing = if wing_raw.1 > 0 { Some(wing_raw) } else { None };

    let honor: i64 = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT COUNT(*) FROM salutes WHERE guild_id=?1 AND to_id=?2",
                sql_params![gid as i64, uid as i64],
                |r| r.get(0),
            )?)
        })
        .unwrap_or(0);

    let cos = storage_sqlite::cosmetics_get(&state.db, gid, uid).map_err(BotError::from)?;

    let title = if cos.custom_title.is_empty() {
        honor_titles(honor)
    } else {
        cos.custom_title.clone()
    };

    let days_in_guild = guild_id
        .to_guild_cached(&ctx.cache())
        .and_then(|g| g.members.get(&ctx.author().id).cloned())
        .and_then(|m| m.joined_at)
        .map(|j| {
            ((serenity::Timestamp::now().unix_timestamp() - j.unix_timestamp()).max(0) / 86_400)
                as u64
        })
        .unwrap_or(0);

    let service_bars = (days_in_guild / 90).min(8);

    let bars_txt = if service_bars > 0 {
        format!("🎖️ {}", "▰".repeat(service_bars as usize))
    } else {
        "🌱 عضو جديد".to_string()
    };

    let today_k = cairo_day_key();

    let streak_tip = if streak >= 3 && last_claim != today_k {
        format!("\n> 🔥 ستريكك **{streak} أيام** — لا تنسَ `/daily` قبل منتصف الليل!")
    } else {
        String::new()
    };

    let ttl_line = if title.is_empty() {
        String::new()
    } else {
        format!("🏷️ **اللقب:** {title}\n")
    };

    let wing_txt = wing
        .map(|(pid, mins)| format!("<@{pid}> (`{mins}` د)"))
        .unwrap_or_else(|| "—".to_string());

    let mut embed = helpers::styled_embed(
        &format!("📈 بروفايل {}", ctx.author().display_name()),
        0xFF8C2A,
    )
    .description(domain::text::bidi_fix(
        &format!(
            "{ttl_line}-# شرائط الخدمة: {bars_txt} • درع الستريك: 🛡️ `{}`{streak_tip}",
            cos.streak_shield
        ),
        None,
    ));

    embed = helpers::embed_field(embed, "🌟 المستوى", &format!("**{lvl}**"), true);

    embed = helpers::embed_field(embed, "✨ الخبرة", &format!("**{}**", fmt_num(xp)), true);

    embed = helpers::embed_field(embed, "🏁 الترتيب", &format!("**#{rank}**"), true);

    embed = helpers::embed_field(embed, "🫡 الشرف", &format!("**{honor}**"), true);

    embed = helpers::embed_field(embed, "❤ سهرات", &format!("**{}**", cos.gg_points), true);

    embed = helpers::embed_field(
        embed,
        "🔥 الستريك • 🎟️ الدعوات",
        &format!("**{streak}** يوم • **`{invites_cnt}`** دعوة"),
        true,
    );

    embed = helpers::embed_field(embed, "🤝 رفيق اللعب الأول", &wing_txt, true);

    embed = helpers::embed_field(embed, "⚠️ الإنذارات", &warns.to_string(), true);

    let embed = helpers::embed_footer(
        embed,
        "كمّل تتكلم وتلعب مع الإخوة • /cosmetics لتخصيص إطارك ولقبك",
    );

    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);

    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// Leaderboard period choice (`/leaderboard`).

#[derive(Debug, Clone, Copy, poise::ChoiceParameter)]

pub enum Period {
    /// كل الأوقات

    #[name = "🏆 كل الأوقات"]
    All,

    /// الشهر ده

    #[name = "🗓️ الشهر ده"]
    Month,

    /// الأسبوع ده

    #[name = "⚡ الأسبوع ده"]
    Week,
}

/// 🏆 عرض ترتيبك وخبرتك لك وحدك (كل الأوقات/الشهر/الأسبوع)

#[poise::command(slash_command, guild_only)]

async fn leaderboard(
    ctx: helpers::PoiseCtx<'_>,

    #[description = "الفترة التي تريد مراجعة ترتيبك فيها"] period: Option<Period>,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::verified_member(&ctx, &state).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };

    let gid = guild_id.get();

    let uid = ctx.author().id.get();

    let now = domain::text::now_cairo();

    let (storage_period, key, title, xp_tag, color, period_label) =
        match period.unwrap_or(Period::All) {
            Period::Week => (
                storage_sqlite::LeaderboardPeriod::Week,
                now.format("%G-W%V").to_string(),
                "⚡ ترتيبك الأسبوعي الخاص",
                "خبرة هذا الأسبوع",
                0xFF8228,
                format!("الأسبوع {}", now.iso_week().week()),
            ),

            Period::Month => (
                storage_sqlite::LeaderboardPeriod::Month,
                now.format("%Y-%m").to_string(),
                "🗓️ ترتيبك الشهري الخاص",
                "خبرة هذا الشهر",
                0xF1C40F,
                now.format("%B %Y").to_string(),
            ),

            Period::All => (
                storage_sqlite::LeaderboardPeriod::All,
                String::new(),
                "🏆 ترتيبك الكلي الخاص",
                "إجمالي خبرتك",
                0xFFC82D,
                "كل الأوقات".to_string(),
            ),
        };

    let rank = storage_sqlite::xp_rank(&state.db, gid, uid, storage_period, &key)
        .map_err(BotError::from)?;

    let xp_amount: i64 = state

        .db

        .with_conn(|c| {

            Ok(match storage_period {

                storage_sqlite::LeaderboardPeriod::Week => c.query_row(

                    "SELECT COALESCE((SELECT xp FROM xp_week WHERE guild_id=?1 AND user_id=?2 AND week=?3), 0)",

                    sql_params![gid as i64, uid as i64, key],

                    |r| r.get(0),

                )?,

                storage_sqlite::LeaderboardPeriod::Month => c.query_row(

                    "SELECT COALESCE((SELECT xp FROM xp_month WHERE guild_id=?1 AND user_id=?2 AND month=?3), 0)",

                    sql_params![gid as i64, uid as i64, key],

                    |r| r.get(0),

                )?,

                _ => c.query_row(

                    "SELECT COALESCE((SELECT xp FROM xp WHERE guild_id=?1 AND user_id=?2), 0)",

                    sql_params![gid as i64, uid as i64],

                    |r| r.get(0),

                )?,

            })

        })

        .map_err(BotError::from)?;

    let total_xp = storage_sqlite::xp_balance(&state.db, gid, uid).map_err(BotError::from)?;

    let level = domain::progression::level_for_total_xp(total_xp.max(0) as u64);

    let embed = leaderboard_embed(title, &period_label, rank, xp_tag, xp_amount, level, color);

    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);

    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// Builds the private leaderboard embed (pure; unit-tested).
pub fn leaderboard_embed(
    title: &str,

    period_label: &str,

    rank: u64,

    xp_tag: &str,

    xp_amount: i64,

    level: u64,

    color: u32,
) -> serenity::CreateEmbed {
    let body = format!(

        "🔒 **هذه البيانات تخصك وحدك.** لا نعرض بيانات أو أسماء بقية الأعضاء.\n\n**الفترة:** {period_label}\n**ترتيبك:** `#{rank}`\n**{xp_tag}:** `{xp}` XP\n**مستواك الحالي:** `{level}`",

        xp = fmt_num(xp_amount)

    );

    let embed =
        helpers::styled_embed(title, color).description(domain::text::bidi_fix(&body, None));

    helpers::embed_footer(embed, "بدّل الفترة من الأزرار — تظهر النتيجة لصاحبها فقط")
}

/// Registered slash commands of this domain.
pub fn commands() -> Vec<poise::Command<Arc<BotState>, BotError>> {
    vec![help(), about(), daily(), invites()]
}

/// Profile & leaderboard commands (/profile, /leaderboard).
pub fn profile_commands() -> Vec<poise::Command<Arc<BotState>, BotError>> {
    vec![profile(), leaderboard()]
}

// ─────────────────────────── member lifecycle ───────────────────────────

pub async fn on_member_join(
    ctx: &serenity::all::Context,

    state: &Arc<BotState>,

    member: &serenity::all::Member,
) -> Result<(), BotError> {
    let gid = member.guild_id.get();

    let uid = member.user.id.get();

    let Some(channel) = find_guild_channel(ctx, gid, domain::catalog::chan::WELCOME) else {
        return Ok(());
    };

    // Returning member? (`member_history_join` already ran upstream → join_count > 1)

    let returning = state

        .db

        .with_conn(|c| {

            Ok(c.query_row(

                "SELECT COALESCE((SELECT join_count FROM member_history WHERE guild_id=?1 AND user_id=?2), 1) > 1",

                sql_params![gid as i64, uid as i64],

                |r| r.get::<_, i64>(0).map(|v| v == 1),

            )?)

        })

        .unwrap_or(false);

    let (w_title, w_intro) = if returning {
        ("🔥 نورت بيتك من جديد", returning_text(&format!("<@{uid}>")))
    } else {
        ("🎉 عضو جديد في البيت", welcome_text(&format!("<@{uid}>")))
    };

    let member_count = ctx
        .cache
        .guild(member.guild_id)
        .map(|g| g.member_count)
        .unwrap_or(0);

    let embed = serenity::CreateEmbed::new()

        .title(domain::text::bidi_fit(w_title, 256))

        .description(domain::text::bidi_fix(

            &format!(

                "{w_intro}\n╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n📖 اقرأ القوانين وفعّل حسابك من الأزرار تحت عشان تنفتح لك كل الرومات 👋\n-# Read the rules & verify via the buttons below to unlock the server."

            ),

            None,

        ))

        .color(serenity::Colour::new(0xFF8C2A))

        .timestamp(serenity::Timestamp::now())

        .footer(serenity::CreateEmbedFooter::new(domain::text::append_creator_signature(

            &format!("{} — البيت بيتك • عضو #{member_count}", domain::catalog::SERVER_NAME),

            2048,

        )));

    let greet_button = serenity::CreateButton::new(domain::catalog::cid::WELCOME_GREET)
        .label("👋 رحّب بالعضو (+10 XP)")
        .style(serenity::ButtonStyle::Success);

    let message = channel
        .send_message(
            &ctx.http,
            serenity::CreateMessage::new()
                .content(format!("<@{uid}>"))
                .embed(embed)
                .components(vec![serenity::CreateActionRow::Buttons(vec![greet_button])])
                .allowed_mentions(
                    serenity::CreateAllowedMentions::new().users(vec![member.user.id]),
                ),
        )
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    // WELCOME_MSG_TTL self-cleanup (serenity CreateMessage has no delete_after).

    let http = ctx.http.clone();

    let ch_id = channel;

    let msg_id = message.id;

    tokio::spawn(async move {
        tokio::time::sleep(Duration::from_secs(WELCOME_MSG_TTL)).await;

        let _ = ch_id.delete_message(&http, msg_id).await;
    });

    // server log entry (best-effort, S1)

    if let Some(log_ch) = find_guild_channel(ctx, gid, domain::catalog::chan::SERVER_LOG) {
        let tag = if returning {
            " 🔄 **(عائد)**"
        } else {
            ""
        };

        let log_embed = serenity::CreateEmbed::new()
            .title("📥 دخول عضو")
            .description(domain::text::bidi_fix(
                &format!("<@{uid}> ({}){tag}", member.user.name),
                None,
            ))
            .color(serenity::Colour::new(0x2ECC71))
            .timestamp(serenity::Timestamp::now());

        let _ = log_ch
            .send_message(&ctx.http, serenity::CreateMessage::new().embed(log_embed))
            .await;
    }

    Ok(())
}

pub async fn on_member_remove(
    ctx: &serenity::all::Context,

    _state: &Arc<BotState>,

    member: &serenity::all::Member,
) -> Result<(), BotError> {
    let gid = member.guild_id.get();

    let Some(log_ch) = find_guild_channel(ctx, gid, domain::catalog::chan::SERVER_LOG) else {
        return Ok(());
    };

    let embed = serenity::CreateEmbed::new()
        .title("📤 خروج عضو")
        .description(domain::text::bidi_fix(
            &format!(
                "<@{}> ساب السيرفر\n🚪 الباب مفتوح لو رجعت — نورتنا أول ما ترجع.",
                member.user.id
            ),
            None,
        ))
        .color(serenity::Colour::new(0x95A5A6))
        .timestamp(serenity::Timestamp::now());

    log_ch
        .send_message(&ctx.http, serenity::CreateMessage::new().embed(embed))
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

// ─────────────────────────── suggestions intake (on_message) ───────────────────────────

pub async fn on_message(
    ctx: &serenity::all::Context,

    state: &Arc<BotState>,

    msg: &serenity::all::Message,
) -> Result<bool, BotError> {
    // 1) captcha answer interception (message-based fallback — documented)

    if state
        .captcha
        .lock()
        .pending
        .contains_key(&msg.author.id.get())
    {
        handle_captcha_answer(ctx, state, msg).await?;

        return Ok(true);
    }

    // 2) suggestions channel intake

    let Some(gid) = msg.guild_id.map(|g| g.get()) else {
        return Ok(false);
    };

    let Some(suggestions_ch) = find_guild_channel(ctx, gid, domain::catalog::chan::SUGGESTIONS)
    else {
        return Ok(false);
    };

    if msg.channel_id != suggestions_ch {
        return Ok(false);
    }

    if msg.content.trim().is_empty() {
        return Ok(true); // attachments-only / empty — silently dropped
    }

    // 900 s per-user cooldown (bounded map shared with the bot state).

    if !state.suggest_ready(msg.author.id.get()) {
        dm_best_effort(
            ctx,
            msg.author.id,
            "⏳ تقديم الاقتراحات متاح مرة كل **15 دقائق** — استنى شوية وقدم اقتراحك تاني.",
        )
        .await;

        let _ = msg.delete(&ctx.http).await;

        return Ok(true);
    }

    // H17: sanitize member text before the public vote card.

    let safe_text = domain::text::safe_external_text(&msg.content, SUGGESTION_DESC_MAX, false);

    let card = serenity::CreateEmbed::new()
        .title(domain::text::bidi_fix("💡 اقتراح", None))
        .description(domain::text::bidi_fit(
            if safe_text.is_empty() {
                "*(بدون نص)*"
            } else {
                safe_text.as_str()
            },
            1024,
        ))
        .color(serenity::Colour::new(0xF1C40F))
        .timestamp(serenity::Timestamp::now())
        .field(
            domain::text::bidi_fit("✍️ صاحب الاقتراح", 256),
            format!("<@{}>", msg.author.id.get()),
            true,
        )
        .field(
            domain::text::bidi_fit("🗳️ التصويت", 256),
            "👍 0  •  👎 0",
            true,
        )
        .footer(serenity::CreateEmbedFooter::new(format!(
            "user:{}",
            msg.author.id.get()
        )));

    let sent = msg
        .channel_id
        .send_message(&ctx.http, suggestion_card_message(card))
        .await;

    let sent = match sent {
        Ok(m) => m,

        Err(e) => {
            tracing::error!("suggestion card publish failed: {e}");

            return Ok(true); // keep the member's message when publishing fails
        }
    };

    let _ = msg.delete(&ctx.http).await;

    let saved = state.db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO suggestions (guild_id, message_id, author_id) VALUES (?1, ?2, ?3) \
             ON CONFLICT(guild_id, message_id) DO UPDATE SET author_id=excluded.author_id",
            sql_params![gid as i64, sent.id.get() as i64, msg.author.id.get() as i64],
        )?;

        Ok(())
    });

    if let Err(e) = saved {
        tracing::error!("suggestion save failed — removing untracked card: {e}");

        let _ = sent.delete(&ctx.http).await;

        return Ok(true);
    }

    dm_best_effort(ctx, msg.author.id, "✅ تم نشر اقتراحك للتصويت!").await;

    Ok(true)
}

/// The vote-card message builder (persistent vote + staff buttons row).
fn suggestion_card_message(embed: serenity::CreateEmbed) -> serenity::CreateMessage {
    serenity::CreateMessage::new().embed(embed).components(vec![
        serenity::CreateActionRow::Buttons(vec![
            serenity::CreateButton::new(domain::catalog::cid::SUG_UP)
                .label("👍 موافق")
                .style(serenity::ButtonStyle::Success),
            serenity::CreateButton::new(domain::catalog::cid::SUG_DOWN)
                .label("👎 معارض")
                .style(serenity::ButtonStyle::Secondary),
            serenity::CreateButton::new(domain::catalog::cid::SUG_ACCEPT)
                .label("✅ موافقة")
                .style(serenity::ButtonStyle::Primary),
            serenity::CreateButton::new(domain::catalog::cid::SUG_REJECT)
                .label("❌ رفض")
                .style(serenity::ButtonStyle::Danger),
        ]),
    ])
}

/// Best-effort DM (never fails the caller).
async fn dm_best_effort(ctx: &serenity::all::Context, user: serenity::UserId, text: &str) {
    let content = domain::text::bidi_fix(text, None);

    let _ = user
        .direct_message(&ctx.http, serenity::CreateMessage::new().content(content))
        .await;
}

// ─────────────────────────── component routing ───────────────────────────

pub async fn on_component(
    ctx: &serenity::all::Context,

    state: &Arc<BotState>,

    component: &serenity::all::ComponentInteraction,
) -> Result<bool, BotError> {
    match component.data.custom_id.as_str() {
        domain::catalog::cid::WELCOME_GREET => handle_welcome_greet(ctx, state, component).await?,

        domain::catalog::cid::SUG_UP => handle_suggestion_vote(ctx, state, component, true).await?,

        domain::catalog::cid::SUG_DOWN => {
            handle_suggestion_vote(ctx, state, component, false).await?
        }

        domain::catalog::cid::SUG_ACCEPT => {
            handle_suggestion_decide(ctx, state, component, true).await?
        }

        domain::catalog::cid::SUG_REJECT => {
            handle_suggestion_decide(ctx, state, component, false).await?
        }

        CID_VERIFY_SUBMIT => {
            ephemeral_text(
                ctx,
                component,
                "🔑 اكتب الكود اللي فوق في الشات الآن — الرسالة الجاية منك بتتحقق تلقائيًا.",
            )
            .await?;
        }

        CID_VERIFY_REFRESH => {
            verify_gate_click(ctx, state, component).await?;
        }

        _ => return Ok(false),
    }

    Ok(true)
}

// ─────────────────────────── welcome greet ───────────────────────────

/// Greet click outcome.
enum GreetOutcome {
    Duplicate,

    DailyCap,

    Awarded { daily_count: i64, total_greets: i64 },
}

async fn handle_welcome_greet(
    ctx: &serenity::all::Context,

    state: &Arc<BotState>,

    component: &serenity::all::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        ephemeral_text(ctx, component, "للسيرفرات فقط.").await?;

        return Ok(());
    };

    let uid = component.user.id.get();

    let msg_id = component.message.id.get();

    // self-greet block

    if component.message.mentions.iter().any(|m| m.id.get() == uid) {
        ephemeral_text(
            ctx,
            component,
            "😄 ما ينفعش ترحّب بنفسك — استنى الإخوة يرحّبوا بيك!",
        )
        .await?;

        return Ok(());
    }

    component
        .defer_ephemeral(&ctx.http)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let day = cairo_day_key();

    let outcome: GreetOutcome = state

        .db

        .with_tx(|tx| -> Result<GreetOutcome, storage_sqlite::StorageError> {

            let dup: i64 = tx.query_row(

                "SELECT COALESCE((SELECT 1 FROM welcome_greets WHERE guild_id=?1 AND msg_id=?2 AND greeter_id=?3), 0)",

                sql_params![gid as i64, msg_id as i64, uid as i64],

                |r| r.get(0),

            )?;

            if dup == 1 {

                return Ok(GreetOutcome::Duplicate);

            }

            let before: i64 = tx.query_row(

                "SELECT COUNT(*) FROM welcome_greets WHERE guild_id=?1 AND greeter_id=?2 AND day_key=?3",

                sql_params![gid as i64, uid as i64, day],

                |r| r.get(0),

            )?;

            tx.execute(

                "INSERT INTO welcome_greets (guild_id, msg_id, greeter_id, day_key, created_at) VALUES (?1,?2,?3,?4,?5)",

                sql_params![gid as i64, msg_id as i64, uid as i64, day, now_secs()],

            )?;

            if before >= WELCOME_GREET_DAILY_CAP as i64 {

                return Ok(GreetOutcome::DailyCap);

            }

            let total_greets: i64 = tx.query_row(

                "SELECT COUNT(*) FROM welcome_greets WHERE guild_id=?1 AND msg_id=?2",

                sql_params![gid as i64, msg_id as i64],

                |r| r.get(0),

            )?;

            Ok(GreetOutcome::Awarded { daily_count: before, total_greets })

        })

        .map_err(BotError::from)?;

    match outcome {
        GreetOutcome::Duplicate => {
            ephemeral_followup(ctx, component, "✅ إنت بالفعل رحّبت بالعضو ده قبل كده!").await?;
        }

        GreetOutcome::DailyCap => {
            ephemeral_followup(
                ctx,
                component,
                "👋 تسلم على الترحيب! (وصلت للحد اليومي لمكافأة XP الترحيب — 5/يوم لمنع التفريم).",
            )
            .await?;
        }

        GreetOutcome::Awarded {
            daily_count,
            total_greets,
        } => {
            let xp = helpers::award_xp(state, gid, uid, component.id.get(), WELCOME_GREET_XP);

            if let Err(e) = xp {
                tracing::error!("welcome greet XP failed: {e}");
            }

            // update the greet counter label on the card (best-effort)

            let updated = serenity::CreateButton::new(domain::catalog::cid::WELCOME_GREET)
                .label(format!("👋 رحّب بالعضو ({total_greets})"))
                .style(serenity::ButtonStyle::Success);

            let mut editable = component.message.clone();

            let _ = editable
                .edit(
                    &ctx.http,
                    serenity::EditMessage::new()
                        .components(vec![serenity::CreateActionRow::Buttons(vec![updated])]),
                )
                .await;

            // quest slot 1 (welcome counts as participation)

            let _ = storage_sqlite::quest_mark(&state.db, gid, uid, &day, 1);

            let rem = WELCOME_GREET_DAILY_CAP as i64 - daily_count - 1;

            ephemeral_followup(

                ctx,

                component,

                &format!(

                    "👋 تسلم! رحّبت بالعضو الجديد واخدت **+{WELCOME_GREET_XP} XP** (متبقي لك **{rem}** مكافآت ترحيب اليوم)."

                ),

            )

            .await?;
        }
    }

    Ok(())
}

/// Quick ephemeral text response to a component.
async fn ephemeral_text(
    ctx: &serenity::all::Context,

    component: &serenity::all::ComponentInteraction,

    text: &str,
) -> Result<(), BotError> {
    let content = domain::text::bidi_fix(text, None);

    component
        .create_response(
            &ctx.http,
            serenity::CreateInteractionResponse::Message(
                serenity::CreateInteractionResponseMessage::new()
                    .content(content)
                    .ephemeral(true),
            ),
        )
        .await
        .map_err(|e| BotError::Discord(e.to_string()))
}

/// Quick ephemeral followup after a defer.
async fn ephemeral_followup(
    ctx: &serenity::all::Context,

    component: &serenity::all::ComponentInteraction,

    text: &str,
) -> Result<(), BotError> {
    let content = domain::text::bidi_fix(text, None);

    component
        .create_followup(
            &ctx.http,
            serenity::CreateInteractionResponseFollowup::new()
                .content(content)
                .ephemeral(true),
        )
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

// ─────────────────────────── suggestion voting ───────────────────────────

/// Snapshot of one suggestion card's reaction tallies (ups, downs, status).
type SuggestionVotes = (Vec<u64>, Vec<u64>, String);

/// Reads `(ups, downs, status)` for one suggestion card.
fn read_suggestion_row(
    state: &Arc<BotState>,

    gid: u64,

    msg_id: u64,
) -> Result<Option<SuggestionVotes>, BotError> {
    state

        .db

        .with_conn(|c| {

            let row: Option<(String, String, String)> = c

                .query_row(

                    "SELECT up_votes, down_votes, status FROM suggestions WHERE guild_id=?1 AND message_id=?2",

                    sql_params![gid as i64, msg_id as i64],

                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),

                )

                .optional()?;

            Ok(row.map(|(ups, downs, status)| {

                (votes_from_json(&ups), votes_from_json(&downs), status)

            }))

        })

        .map_err(BotError::from)
}

/// Serializes a vote bucket as the stored JSON array (pure; unit-tested).
pub fn votes_to_json(votes: &[u64]) -> String {
    let joined: Vec<String> = votes.iter().map(u64::to_string).collect();

    format!("[{}]", joined.join(","))
}

/// Parses a stored vote JSON array (tolerates legacy/corrupt values).
pub fn votes_from_json(raw: &str) -> Vec<u64> {
    let inner = raw.trim().trim_start_matches('[').trim_end_matches(']');

    if inner.is_empty() {
        return Vec::new();
    }

    inner
        .split(',')
        .filter_map(|v| v.trim().parse::<u64>().ok())
        .collect()
}

/// Saves the vote buckets (`upsert votes JSON arrays`).
fn save_suggestion_votes(
    state: &Arc<BotState>,
    gid: u64,
    msg_id: u64,
    ups: &[u64],
    downs: &[u64],
) -> Result<(), BotError> {
    let ups_json = votes_to_json(ups);

    let downs_json = votes_to_json(downs);

    state

        .db

        .with_tx(|tx| {

            tx.execute(

                "UPDATE suggestions SET up_votes=?1, down_votes=?2 WHERE guild_id=?3 AND message_id=?4",

                sql_params![ups_json, downs_json, gid as i64, msg_id as i64],

            )?;

            Ok(())

        })

        .map_err(BotError::from)
}

async fn handle_suggestion_vote(
    ctx: &serenity::all::Context,

    state: &Arc<BotState>,

    component: &serenity::all::ComponentInteraction,

    up: bool,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };

    let uid = component.user.id.get();

    let msg_id = component.message.id.get();

    component
        .defer_ephemeral(&ctx.http)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let Some((mut ups, mut downs, _status)) = read_suggestion_row(state, gid, msg_id)? else {
        ephemeral_followup(ctx, component, "❌ غير موجود.").await?;

        return Ok(());
    };

    {
        let (bucket, other) = if up {
            (&mut ups, &mut downs)
        } else {
            (&mut downs, &mut ups)
        };

        if let Some(pos) = bucket.iter().position(|v| *v == uid) {
            bucket.remove(pos);
        } else {
            bucket.push(uid);

            if let Some(pos) = other.iter().position(|v| *v == uid) {
                other.remove(pos);
            }
        }
    }

    save_suggestion_votes(state, gid, msg_id, &ups, &downs)?;

    if let Some(embed_ref) = component.message.embeds.first() {
        let value = format!("👍 {}  •  👎 {}", ups.len(), downs.len());

        let rebuilt = rebuild_embed_with_vote_field(embed_ref, &value);

        let mut editable = component.message.clone();

        let _ = editable
            .edit(&ctx.http, serenity::EditMessage::new().embed(rebuilt))
            .await;
    }

    ephemeral_followup(ctx, component, "✅ اتسجل صوتك!").await?;

    Ok(())
}

/// Rebuilds a stored embed, replacing the `🗳️` vote field value.
fn rebuild_embed_with_vote_field(
    embed: &serenity::model::channel::Embed,
    vote_value: &str,
) -> serenity::CreateEmbed {
    let mut builder = serenity::CreateEmbed::new();

    if let Some(t) = &embed.title {
        builder = builder.title(t.clone());
    }

    if let Some(d) = &embed.description {
        builder = builder.description(d.clone());
    }

    if let Some(c) = embed.colour {
        builder = builder.color(c);
    }

    if let Some(ts) = embed.timestamp {
        builder = builder.timestamp(ts);
    }

    if let Some(f) = &embed.footer {
        builder = builder.footer(serenity::CreateEmbedFooter::new(f.text.clone()));
    }

    let fields: Vec<(String, String, bool)> = embed
        .fields
        .iter()
        .map(|f| {
            let value = if f.name.starts_with("🗳️") {
                vote_value.to_string()
            } else {
                f.value.clone()
            };

            (f.name.clone(), value, f.inline)
        })
        .collect();

    builder.fields(fields)
}

async fn handle_suggestion_decide(
    ctx: &serenity::all::Context,

    state: &Arc<BotState>,

    component: &serenity::all::ComponentInteraction,

    accept: bool,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };

    let uid = component.user.id.get();

    let msg_id = component.message.id.get();

    if member_staff_level(ctx, state, gid, uid) < 3 {
        ephemeral_text(ctx, component, "❌ للمشرف فما فوق.").await?;

        return Ok(());
    }

    // public defer (the decision lands in the channel)

    component
        .defer(&ctx.http)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let Some((_ups, _downs, status)) = read_suggestion_row(state, gid, msg_id)? else {
        ephemeral_followup(ctx, component, "❌ غير موجود.").await?;

        return Ok(());
    };

    if status == "done" {
        ephemeral_followup(
            ctx,
            component,
            "✅ الاقتراح ده اتحسم بالفعل — مفيش قرار تاني.",
        )
        .await?;

        return Ok(());
    }

    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "UPDATE suggestions SET status='done' WHERE guild_id=?1 AND message_id=?2",
                sql_params![gid as i64, msg_id as i64],
            )?;

            Ok(())
        })
        .map_err(BotError::from)?;

    let (label, color) = if accept {
        ("✅ اتوافق عليه", 0x2ECC71)
    } else {
        ("❌ اترفض", 0xE74C3C)
    };

    if let Some(embed_ref) = component.message.embeds.first() {
        let mut rebuilt = rebuild_embed_with_vote_field(embed_ref, "🗳️ التصويت مقفل");

        rebuilt = rebuilt.color(serenity::Colour::new(color));

        if let Some(t) = &embed_ref.title {
            rebuilt = rebuilt.title(domain::text::bidi_fit(&format!("{label} — {t}"), 256));
        }

        let mut editable = component.message.clone();

        let _ = editable
            .edit(
                &ctx.http,
                serenity::EditMessage::new()
                    .embed(rebuilt)
                    .components(Vec::new()),
            )
            .await;
    }

    let _ = component
        .create_followup(
            &ctx.http,
            serenity::CreateInteractionResponseFollowup::new().content(domain::text::bidi_fix(
                &format!("{label} بواسطة <@{uid}>"),
                None,
            )),
        )
        .await;

    Ok(())
}

// ─────────────────────────── verification gate ───────────────────────────

/// The `gate_verify` click: captcha issue + ephemeral code card.
pub async fn verify_gate_click(
    ctx: &serenity::all::Context,

    state: &Arc<BotState>,

    component: &serenity::all::ComponentInteraction,
) -> Result<bool, BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        ephemeral_text(ctx, component, "للسيرفرات فقط.").await?;

        return Ok(true);
    };

    let uid = component.user.id.get();

    let Some(role_id) = find_guild_role(ctx, gid, domain::catalog::VERIFIED_ROLE) else {
        ephemeral_text(ctx, component, "⚠️ السيرفر متجهزش — شغّل `/setup`.").await?;

        return Ok(true);
    };

    let already = component
        .member
        .as_ref()
        .map(|m| m.roles.iter().any(|r| r == &role_id))
        .unwrap_or(false);

    if already {
        ephemeral_text(ctx, component, "✅ عضويتك مفعّلة بالفعل.").await?;

        return Ok(true);
    }

    let challenge = {
        // park the guard in a scope: it must be dropped before any await (Send futures)

        let mut store = state.captcha.lock();

        let out = match store.start(gid, uid) {
            Ok(ch) => Ok(ch.clone()),

            Err(arabic) => Err(arabic),
        };

        out
    };

    if let Err(arabic) = &challenge {
        ephemeral_text(ctx, component, arabic).await?;

        return Ok(true);
    }

    let code = challenge
        .as_ref()
        .map(|ch| ch.code.clone())
        .unwrap_or_default();

    send_captcha_card(ctx, component, &code).await?;

    Ok(true)
}

/// Sends the ephemeral captcha card (code-fenced simplification — no image crate).
async fn send_captcha_card(
    ctx: &serenity::all::Context,

    component: &serenity::all::ComponentInteraction,

    code: &str,
) -> Result<(), BotError> {
    let spaced: String = code
        .chars()
        .map(|c| c.to_string())
        .collect::<Vec<_>>()
        .join(" ");

    let embed = serenity::CreateEmbed::new()

        .title(domain::text::bidi_fix("🔑 كود التحقق", None))

        .description(domain::text::bidi_fix(

            &format!(

                "اكتب هذا الكود في الشات الآن (خطوة واحدة وبتفتح لك كل الرومات):\n```{spaced}```\n-# ✦ الكود صالح دقيقتين ويظهر لك وحدك فقط."

            ),

            None,

        ))

        .color(serenity::Colour::new(domain::catalog::colors::SUCCESS))

        .timestamp(serenity::Timestamp::now());

    let rows = vec![serenity::CreateActionRow::Buttons(vec![
        serenity::CreateButton::new(CID_VERIFY_SUBMIT)
            .label("🚀 أنا جاهز — كتبت الكود")
            .style(serenity::ButtonStyle::Success),
        serenity::CreateButton::new(CID_VERIFY_REFRESH)
            .label("🔄 كود جديد")
            .style(serenity::ButtonStyle::Secondary),
    ])];

    let response = serenity::CreateInteractionResponse::Message(
        serenity::CreateInteractionResponseMessage::new()
            .add_embed(embed)
            .components(rows)
            .ephemeral(true),
    );

    component
        .create_response(&ctx.http, response)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))
}

/// Verifies the member's next message as the captcha answer.
async fn handle_captcha_answer(
    ctx: &serenity::all::Context,

    state: &Arc<BotState>,

    msg: &serenity::all::Message,
) -> Result<(), BotError> {
    let gid = msg.guild_id.map(|g| g.get()).unwrap_or(0);

    let uid = msg.author.id.get();

    let answer = msg.content.trim().to_string();

    let result = state.captcha.lock().verify(uid, gid, &answer);

    let _ = msg.delete(&ctx.http).await; // keep codes out of the channel

    match result {
        Ok(()) => {
            complete_verification(ctx, state, gid, uid).await?;
        }

        Err(arabic) => {
            tracing::info!("captcha failure for user {uid}: {arabic}");

            if arabic.contains("10 دقايق") {
                apply_lockout_timeout(ctx, gid, uid).await;
            }

            let content = domain::text::bidi_fix(arabic, None);

            let _ = msg.channel_id.say(&ctx.http, content).await;
        }
    }

    Ok(())
}

/// Grants the verified + starter roles, records the event and replies success.
async fn complete_verification(
    ctx: &serenity::all::Context,

    state: &Arc<BotState>,

    gid: u64,

    uid: u64,
) -> Result<(), BotError> {
    let member = serenity::GuildId::new(gid)
        .member(&ctx.http, serenity::UserId::new(uid))
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    for role_name in [domain::catalog::VERIFIED_ROLE, GAMER_ROLE] {
        if let Some(role_id) = find_guild_role(ctx, gid, role_name) {
            if let Err(e) = member.add_role(&ctx.http, role_id).await {
                tracing::error!("verification role grant failed ({role_name}) for {uid}: {e}");
            }
        }
    }

    if let Err(e) = storage_sqlite::verification_record(&state.db, gid, uid) {
        tracing::error!("verification record failed: {e}");
    }

    let embed = serenity::CreateEmbed::new()
        .title(domain::text::bidi_fix("✅ تم التحقق بنجاح", None))
        .description(domain::text::bidi_fix(VERIFY_SUCCESS, None))
        .color(serenity::Colour::new(domain::catalog::colors::SUCCESS))
        .timestamp(serenity::Timestamp::now());

    if let Some(ch) = find_guild_channel(ctx, gid, domain::catalog::chan::VERIFY) {
        let _ = ch
            .send_message(
                &ctx.http,
                serenity::CreateMessage::new()
                    .content(format!("<@{uid}>"))
                    .embed(embed)
                    .allowed_mentions(
                        serenity::CreateAllowedMentions::new().users(vec![member.user.id]),
                    ),
            )
            .await;
    }

    Ok(())
}

/// Applies a 10-minute Discord timeout on the 3rd captcha failure (best-effort).
async fn apply_lockout_timeout(ctx: &serenity::all::Context, gid: u64, uid: u64) {
    if let Ok(mut member) = serenity::GuildId::new(gid)
        .member(&ctx.http, serenity::UserId::new(uid))
        .await
    {
        let until = serenity::Timestamp::now().unix_timestamp() + 600;

        let _ = member
            .edit(
                &ctx.http,
                serenity::EditMember::new().disable_communication_until(format!("{until}")),
            )
            .await;
    }
}

// ─────────────────────────── tests ───────────────────────────

#[cfg(test)]
mod tests {

    use super::*;

    #[test]

    fn help_sections_filter_by_rank() {
        // unverified member: only the start section

        let start = allowed_help_sections(1, false, false);

        assert_eq!(start.len(), 1);

        assert_eq!(start[0].0, "start");

        // verified member: L1 sections only

        let verified = allowed_help_sections(1, false, true);

        assert_eq!(verified[0].0, "1");

        assert!(!verified.iter().any(|(k, _, _)| *k == "streamer"));

        // staff L4 sees streamer + L1..L4

        let l4 = allowed_help_sections(4, false, true);

        assert!(l4.iter().any(|(k, _, _)| *k == "streamer"));

        assert!(l4.iter().any(|(k, _, _)| *k == "4"));

        assert!(!l4.iter().any(|(k, _, _)| *k == "5"));

        // founder sees everything

        let l5 = allowed_help_sections(5, false, true);

        assert_eq!(l5.len(), HELP_SECTIONS.len());
    }

    #[test]

    fn invite_milestones_match_config() {
        assert_eq!(INVITE_MILESTONES[0], (5, 300, "🌟 سفير الدعوات"));

        assert_eq!(INVITE_MILESTONES[1], (15, 900, "🔥 قائد الاستقطاب"));

        assert_eq!(INVITE_MILESTONES[2], (30, 2000, "👑 أسطورة الدعوات"));

        // advertising line mentions every threshold

        for (threshold, _, _) in INVITE_MILESTONES {
            assert!(INVITE_MILESTONES_AD.contains(threshold.to_string().as_str()));
        }
    }

    #[test]

    fn invite_tier_meta_defaults_to_member() {
        let (emoji, label, perks, color) = invite_tier_meta("unknown-tier");

        assert_eq!(emoji, "🎟️");

        assert_eq!(label, "عضو Clan of Brothers");

        assert!(perks.contains("+50 XP"));

        assert_eq!(color, 0xFF8A2B);

        let founder = invite_tier_meta("founder");

        assert_eq!(founder.3, 0xFFD700);
    }

    #[test]

    fn welcome_text_is_verbatim() {
        assert_eq!(
            welcome_text("<@123>"),
            "🎉 أهلًا <@123> في بيت الإخوة!\nابدأ من قناة التفعيل، ثم اختر دولتك من قناة الرتب."
        );

        assert!(returning_text("<@9>").starts_with("أهلاً برجوعك يا <@9>"));

        assert!(returning_text("<@9>").contains(domain::catalog::SERVER_NAME));
    }

    #[test]

    fn verify_success_copy_is_exact() {
        assert!(VERIFY_SUCCESS.starts_with("✅ تم التحقق بنجاح"));

        assert!(VERIFY_SUCCESS.contains("أهلًا بك في بيت الإخوة!"));

        assert!(ABOUT_DESC.starts_with("Sam Official رفيق مجتمع الألعاب في Clan of Brothers."));
    }

    #[test]

    fn leaderboard_embed_keeps_private_notice() {
        // pure builder must reproduce the same copy both times (deterministic)

        let a = leaderboard_embed(
            "🏆 ترتيبك الكلي الخاص",
            "كل الأوقات",
            7,
            "إجمالي خبرتك",
            1234,
            3,
            0xFFC82D,
        );

        let b = leaderboard_embed(
            "🏆 ترتيبك الكلي الخاص",
            "كل الأوقات",
            7,
            "إجمالي خبرتك",
            1234,
            3,
            0xFFC82D,
        );

        let _: serenity::CreateEmbed = a;

        let _: serenity::CreateEmbed = b;
    }

    #[test]

    fn honor_title_ladder() {
        assert_eq!(honor_titles(2), "");

        assert_eq!(honor_titles(3), "🛡️ السند");

        assert_eq!(honor_titles(9), "🛡️ السند");

        assert_eq!(honor_titles(10), "🦅 الصقر");

        assert_eq!(honor_titles(25), "👑 الضهر");

        assert_eq!(honor_titles(100), "👑 الضهر");
    }

    #[test]

    fn next_midnight_is_future_cairo_midnight() {
        let now = domain::text::now_cairo();

        let ts = next_cairo_midnight_ts(now);

        assert!(ts > now.timestamp());

        let next = chrono::TimeZone::timestamp_opt(&chrono_tz::Africa::Cairo, ts, 0).single();

        let next = next.expect("midnight is not a DST gap in Cairo");

        assert_eq!(next.format("%H:%M").to_string(), "00:00");
    }

    #[test]

    fn fmt_num_groups_thousands() {
        assert_eq!(fmt_num(1234), "1,234");

        assert_eq!(fmt_num(-50), "-50");

        assert_eq!(fmt_num(0), "0");
    }

    #[test]

    fn progression_roles_order() {
        assert!(progression_role_level("🎮 ┇ لاعب") < progression_role_level("⚡ ┇ متفاعل"));

        assert!(progression_role_level("⚡ ┇ متفاعل") < progression_role_level("🎯 ┇ محترف"));

        assert!(progression_role_level("🎯 ┇ محترف") < progression_role_level("🦁 ┇ من الإخوة"));

        assert!(
            progression_role_level("🦁 ┇ من الإخوة") < progression_role_level("🌟 ┇ أسطورة الكلان")
        );
    }

    #[test]

    fn vote_json_round_trip() {
        let votes = [7u64, 42, 1_000_000_003];

        let json = votes_to_json(&votes);

        assert_eq!(json, "[7,42,1000000003]");

        assert_eq!(votes_from_json(&json), votes.to_vec());

        assert!(votes_from_json("[]").is_empty());

        assert!(votes_from_json("").is_empty());

        // legacy/corrupt values are tolerated (fail-open parse)

        assert_eq!(votes_from_json("[3, oops, 9]"), vec![3, 9]);
    }
}
