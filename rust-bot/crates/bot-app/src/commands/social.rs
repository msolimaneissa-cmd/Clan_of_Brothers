//! social domain — `/salute` `/squad` `/when` `/quests` `/cosmetics` `/gift`
//! `/receipts` `/whenis`, the chat/intro XP message hooks, the RSVP / wildcard
//! / GG components and the session scheduler tick.

// MIGRATION CONTRACT: source of truth `cogs/social.py` (+ the chat/intro XP
// stages of bot.py). Constants mirror `config.py` (HONOR_TITLES, PROFILE_FRAMES,
// GIFT_*, WHEN_COOLDOWN, SALUTE_*, XP_MIN/MAX, INTRO_XP_BONUS). Storage goes
// through the atomic store fns (quest_*, gift_transfer, cosmetics_purchase,
// receipts_recent, xp_adjust) plus direct SQL for the feature tables
// (salutes, voice_pairs, scheduled_sessions, wildcard_challenges,
// after_action_*). Documented deviations: /salute takes `reason` as a slash
// option (160 chars) instead of a modal — modal submits are not dispatched by
// the current pipeline; the wildcard vote set lives in a bounded in-process
// map (SQLite-resumable), mirroring the Python `_WILDCARD_VOTES` cache.

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, LazyLock};
use std::time::{Duration, Instant};

use parking_lot::Mutex;
use poise::serenity_prelude as serenity;
use poise::serenity_prelude::Mentionable;
use rusqlite::params as sql_params;
use rusqlite::OptionalExtension;

use crate::error::BotError;
use crate::helpers::{self, PoiseCtx};
use crate::state::BotState;

use domain::catalog::cid as cids;
use domain::catalog::{chan, cid, colors};

// ─────────────────────────── constants (config.py parity) ───────────────────────────

/// Shared-voice minutes required before `/salute`.
const SALUTE_MIN_MINUTES: i64 = 15;
/// Weekly salute cap (`SALUTE_WEEKLY_LIMIT`).
const SALUTE_WEEKLY_LIMIT: i64 = 3;
/// Per-target repeat window in days (`SALUTE_MONTH_SAME_DAYS`).
const SALUTE_MONTH_SAME_DAYS: i64 = 30;
/// Gift minimum.
const GIFT_MIN: i64 = 50;
/// Gift daily cap (`GIFT_DAILY_LIMIT`).
const GIFT_DAILY_LIMIT: i64 = 2000;
/// Gift tax rate in bps (5%).
const GIFT_TAX_BPS: i64 = 500;
/// `/when` per-user cooldown seconds (`WHEN_COOLDOWN`).
const WHEN_COOLDOWN: u64 = 600;
/// Quest completion bonus XP.
const QUEST_BONUS_XP: i64 = 150;
/// XP granted once per wildcard challenge message.
const WILDCARD_XP: i64 = 25;
/// Daily cap of GG rewards received per member (`_GG_DAILY_CAP`).
const GG_DAILY_CAP: i64 = 3;
/// RSVP list cap per session.
const RSVP_CAP: usize = 25;
/// Stale feature-row cleanup window (14 days).
const MARKS_CLEANUP_DAYS: i64 = 14;

/// Honor titles (`config.HONOR_TITLES`): exact-total matches, checked in order.
const HONOR_TITLES: [(i64, &str); 3] = [(3, "🛡️ السند"), (10, "🦅 الصقر"), (25, "👑 الضهر")];

/// Profile frames (`config.PROFILE_FRAMES`): (key, label, price).
const PROFILE_FRAMES: [(&str, &str, i64); 5] = [
    ("gold", "👑 ذهبي ملكي", 0),
    ("rgb", "🌈 نيون RGB", 500),
    ("fire", "🔥 ناري متوهّج", 450),
    ("cyan", "💎 سماوي نيون", 400),
    ("purple", "🌌 بنفسجي ملكي", 450),
];

/// Streak shield price (`config.STREAK_SHIELD_PRICE`).
const STREAK_SHIELD_PRICE: i64 = 300;

/// Bounded per-user cooldown store (M-3 parity of `_check_cooldown`).
static WHEN_CD: LazyLock<Mutex<HashMap<u64, Instant>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));
/// Bounded wildcard voter sets per challenge message (Python `_WILDCARD_VOTES`).
static WILDCARD_VOTES: LazyLock<Mutex<HashMap<u64, HashSet<u64>>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

// ─────────────────────────── pure helpers (unit tested) ───────────────────────────

/// Honor title unlocked at an exact salute total (`next(t for req,t if total==req)`).
pub fn honor_title_for(total: i64) -> Option<&'static str> {
    HONOR_TITLES
        .iter()
        .find(|(req, _)| *req == total)
        .map(|(_, t)| *t)
}

/// `/squad` duration text: `H س M د` over an hour, else `M دقيقة`.
pub fn duration_text(mins: i64) -> String {
    if mins >= 60 {
        format!("{} س {} د", mins / 60, mins % 60)
    } else {
        format!("{mins} دقيقة")
    }
}

/// Wildcard confirmation threshold: half of eligible, never below 2 (H15-a).
pub fn wildcard_need(eligible: usize) -> usize {
    eligible.div_ceil(2).max(2)
}

/// Gift tax/net split (same floor-with-minimum-1 contract as the atomic store).
pub fn gift_split(amount: i64) -> (i64, i64) {
    let tax = ((amount * GIFT_TAX_BPS).div_euclid(10_000)).max(1);
    (tax, amount - tax)
}

/// Body of the `/quests` card (`_send_quests_response` description, verbatim).
pub fn quests_embed_body(q1: bool, q2: bool, q3: bool, claimed: bool, streak_hint: &str) -> String {
    let done_cnt = [q1, q2, q3].iter().filter(|d| **d).count();
    let tick = |done: bool| if done { "✅" } else { "⬜" };
    let claimed_note = if claimed {
        " (✅ تم الاستلام اليوم!)"
    } else {
        ""
    };
    format!(
        "## 📋 مهامك اليومية ({done_cnt}/3)\n\
         {} **1. شارك في السيرفر:** اكتب رسالة أو رحّب بعضو جديد أو اقتراح\n\
         {} **2. سهرة مع الإخوة:** اقعد في أي فويس مع أخ ليك\n\
         {} **3. روح الكلان:** اعمل `/salute` أو اضغط `✅ جاي` على ميعاد `/when`\n\n\
         🎁 **مكافأة الإكمال:** **`+{QUEST_BONUS_XP} XP`**{claimed_note}{streak_hint}",
        tick(q1),
        tick(q2),
        tick(q3),
    )
}

/// Body of the `/when` session card (`_session_embed` description, verbatim);
/// the caller renders the Discord timestamp tag into `ts_tag`.
pub fn session_embed_body(
    game: &str,
    host_id: u64,
    going: usize,
    maybe: usize,
    closed: bool,
    ts_tag: &str,
) -> String {
    let status_line = if closed {
        "🟢 بدأت السهرة."
    } else {
        "⏳ التذكير خاص بالمشاركين قبل الموعد بـ 10 دقائق."
    };
    format!(
        "## 🕘 ميعاد سهرة: {game}\n\
         > **✦ تنظيم سهرة بدون إزعاج**\n\
         > ───────────────────────\n\
         > ◈ اللعبة: {game}\n\
         > ◈ عدد المهتمين: {going} حاضر • {maybe} ربما\n\n\
         👑 **المنظّم:** <@{host_id}>\n\
         🕒 **الميعاد بتوقيتك:** {ts_tag}\n\
         ✅ **حاضر:** `{going}` • 🤔 **ربما:** `{maybe}`\n\
         🔒 أسماء المشاركين لا تظهر في الإعلان العام.\n\
         -# ✦ {status_line}"
    )
}

/// Session card embed.
fn session_embed(body: &str, closed: bool) -> serenity::CreateEmbed {
    let color = if closed {
        colors::NEUTRAL
    } else {
        colors::SUCCESS
    };
    helpers::styled_embed("🕘 ميعاد سهرة", color).description(domain::text::bidi_fit(body, 4096))
}

/// `ansi_box` parity (config.py) — the light Arabic markdown card.
fn ansi_box(title: &str, lines: &[String]) -> String {
    let mut out = format!(
        "> **✦ {}**\n> ───────────────────────",
        domain::text::bidi_fix(title, None)
    );
    for line in lines {
        if line.trim().is_empty() {
            continue;
        }
        out.push_str("\n> ◈ ");
        out.push_str(&domain::text::bidi_fix(line, None));
    }
    out
}

/// Inclusive random chat XP amount (XP_MIN..=XP_MAX).
fn random_xp_amount() -> i64 {
    rand::Rng::random_range(
        &mut rand::rng(),
        domain::progression::XP_MIN..=domain::progression::XP_MAX,
    ) as i64
}

/// Cairo day key (`%Y-%m-%d`).
fn today_key() -> String {
    domain::text::now_cairo().format("%Y-%m-%d").to_string()
}

/// Formats a stored `going_json`/`maybe_json` list (tolerates corrupt values).
pub fn ids_from_json(raw: &str) -> Vec<u64> {
    let trimmed = raw.trim();
    let inner = trimmed
        .strip_prefix('[')
        .and_then(|s| s.strip_suffix(']'))
        .unwrap_or(trimmed);
    inner
        .split(',')
        .filter_map(|p| p.trim().parse::<u64>().ok())
        .collect()
}

fn ids_to_json(ids: &[u64]) -> String {
    let joined: Vec<String> = ids.iter().map(u64::to_string).collect();
    format!("[{}]", joined.join(","))
}

/// Returns true when the cooldown elapsed and records the new timestamp.
fn cooldown_ready(map: &Mutex<HashMap<u64, Instant>>, key: u64, ttl: Duration) -> bool {
    let mut m = map.lock();
    if m.len() > 2048 {
        m.clear();
    }
    match m.get(&key) {
        Some(t) if t.elapsed() < ttl => false,
        _ => {
            m.insert(key, Instant::now());
            true
        }
    }
}

// ─────────────────────────── cache lookups (gateway hooks) ───────────────────────────

fn find_guild_channel(
    ctx: &serenity::Context,
    gid: u64,
    name: &str,
) -> Option<serenity::ChannelId> {
    ctx.cache.guild(serenity::GuildId::new(gid)).and_then(|g| {
        g.channels
            .iter()
            .find(|(_, ch)| ch.name == name)
            .map(|(id, _)| *id)
    })
}

fn display_name(ctx: &serenity::Context, gid: u64, uid: u64) -> String {
    ctx.cache
        .guild(serenity::GuildId::new(gid))
        .and_then(|g| g.members.get(&serenity::UserId::new(uid)).cloned())
        .map(|m| m.display_name().to_string())
        .unwrap_or_else(|| "عضو سابق".to_string())
}

/// Grants the highest missing progression role (parity of `grant_level_roles`).
async fn grant_level_roles(
    ctx: &serenity::Context,
    gid: u64,
    member: &serenity::Member,
    total_xp: u64,
) -> Option<&'static str> {
    let lvl = domain::progression::level_for_total_xp(total_xp);
    let role_level = |name: &str| -> u64 {
        domain::progression::PROGRESSION_TABLE
            .iter()
            .find(|s| s.role_ar == name)
            .map(|s| s.normal_level)
            .unwrap_or(0)
    };
    let target = domain::catalog::SPECIAL_ROLE_DEFS
        .iter()
        .filter(|(name, _)| role_level(name) <= lvl)
        .max_by_key(|(name, _)| role_level(name))?
        .0;
    let role_id = ctx
        .cache
        .guild(serenity::GuildId::new(gid))
        .and_then(|g| g.role_by_name(target).map(|r| r.id))?;
    if member.roles.contains(&role_id) {
        return None;
    }
    member
        .add_role(&ctx.http, role_id)
        .await
        .map_err(|e| tracing::error!("progression role grant failed: {e}"))
        .ok()?;
    Some(target)
}

// ─────────────────────────── slash commands ───────────────────────────

/// Salute atomic-record outcome (weekly cap / per-target window / recorded).
enum SaluteOutcome {
    WeekLimit,
    MonthLimit,
    Recorded(i64),
}

/// 🫡 أرسل تزكية شرف عامة لزميل لعبت معه 15+ دقيقة
#[poise::command(slash_command, guild_only)]
async fn salute(
    ctx: PoiseCtx<'_>,
    #[description = "الأخ اللي عايز تزكّيه"] member: serenity::Member,
    #[description = "سبب التزكية (ينشر علنًا)"]
    #[min_length = 3]
    #[max_length = 160]
    reason: String,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = ctx.author().id.get();
    let target = member.user.id.get();
    if member.user.bot || target == uid {
        return Err(BotError::arabic("❌ مش ينفع تزكّي نفسك أو بوت!"));
    }
    helpers::defer_ephemeral(&ctx).await?;
    // Documented-voice gate: 15 shared voice minutes (anti-farming parity).
    let minutes: i64 = state
        .db
        .with_conn(|c| {
            let (a, b) = if uid < target {
                (uid, target)
            } else {
                (target, uid)
            };
            Ok(c.query_row(
                "SELECT minutes FROM voice_pairs WHERE guild_id=?1 AND user_a=?2 AND user_b=?3",
                sql_params![gid as i64, a as i64, b as i64],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or(0))
        })
        .map_err(helpers::storage_arabic)?;
    if minutes < SALUTE_MIN_MINUTES {
        helpers::reply_text(
            &ctx,
            format!(
                "🛡️ **التزكية موثّقة لمنع الفارمنج:** لازم تكونوا قعدتوا في نفس الفويس سوا **{SALUTE_MIN_MINUTES} دقيقة** على الأقل.\n⏱️ وقتكم المسجّل سوا حاليًا: **`{minutes}` دقيقة** (فاضل `{}` دقيقة).",
                SALUTE_MIN_MINUTES - minutes
            ),
        )
        .await?;
        return Ok(());
    }
    let now = crate::util::now_secs();
    let clean_reason = domain::text::safe_external_text(&reason, 160, false);
    // Atomic check+insert (M-4 parity: weekly cap, 30-day per-target window).
    let outcome = state
        .db
        .with_tx(|tx| {
            let week: i64 = tx.query_row(
                "SELECT COUNT(*) FROM salutes WHERE guild_id=?1 AND from_id=?2 AND created_at >= ?3",
                sql_params![gid as i64, uid as i64, now - 7.0 * 86400.0],
                |r| r.get(0),
            )?;
            if week >= SALUTE_WEEKLY_LIMIT {
                return Ok(SaluteOutcome::WeekLimit);
            }
            let month_same: Option<i64> = tx
                .query_row(
                    "SELECT 1 FROM salutes WHERE guild_id=?1 AND from_id=?2 AND to_id=?3 AND created_at >= ?4",
                    sql_params![
                        gid as i64,
                        uid as i64,
                        target as i64,
                        now - SALUTE_MONTH_SAME_DAYS as f64 * 86400.0
                    ],
                    |r| r.get(0),
                )
                .optional()?;
            if month_same.is_some() {
                return Ok(SaluteOutcome::MonthLimit);
            }
            tx.execute(
                "INSERT INTO salutes (guild_id, from_id, to_id, reason, created_at) VALUES (?1,?2,?3,?4,?5)",
                sql_params![gid as i64, uid as i64, target as i64, clean_reason, now],
            )?;
            let total: i64 = tx.query_row(
                "SELECT COUNT(*) FROM salutes WHERE guild_id=?1 AND to_id=?2",
                sql_params![gid as i64, target as i64],
                |r| r.get(0),
            )?;
            Ok(SaluteOutcome::Recorded(total))
        })
        .map_err(helpers::storage_arabic)?;
    let total = match outcome {
        SaluteOutcome::WeekLimit => {
            helpers::reply_text(&ctx, "⏳ وصلت للحد الأسبوعي (3 تزكيات في الأسبوع).").await?;
            return Ok(());
        }
        SaluteOutcome::MonthLimit => {
            let name = domain::text::bidi_fix(member.display_name(), None);
            helpers::reply_text(
                &ctx,
                format!("⏳ زكّيت **{name}** خلال آخر 30 يوم — تقدر تزكّي أخ تاني!"),
            )
            .await?;
            return Ok(());
        }
        SaluteOutcome::Recorded(t) => t,
    };
    let target_name = domain::text::bidi_fix(member.display_name(), None);
    let unlock = match honor_title_for(total) {
        Some(t) => format!("\n🏆 **فتح لقب جديد:** {t}!"),
        None => String::new(),
    };
    let body = format!(
        "## 🫡 تزكية شرف موثّقة!\n{}\n🎖️ إجمالي شرف **{target_name}**: **`{total}`**{unlock}",
        ansi_box(
            "شرف أخوة الكلان",
            &[
                format!("من: {}", ctx.author().display_name()),
                format!("إلى: {target_name}"),
                format!("السبب: {clean_reason}"),
            ]
        ),
    );
    let embed = helpers::styled_embed("🫡 تزكية شرف موثّقة", colors::WARNING)
        .description(domain::text::bidi_fit(&body, 4096));
    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);
    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// 🧬 وقت اللعب المشترك مع زملائك — يظهر لك فقط
#[poise::command(slash_command, guild_only)]
async fn squad(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = ctx.author().id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let rows: Vec<(i64, i64)> = state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT CASE WHEN user_a=?1 THEN user_b ELSE user_a END AS partner, minutes \
                 FROM voice_pairs WHERE guild_id=?2 AND (user_a=?1 OR user_b=?1) \
                 ORDER BY minutes DESC LIMIT 5",
            )?;
            let rows = stmt
                .query_map(sql_params![uid as i64, gid as i64], |r| {
                    Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?))
                })?
                .filter_map(|r| r.ok())
                .collect();
            Ok(rows)
        })
        .map_err(helpers::storage_arabic)?;
    let body = if rows.is_empty() {
        "لا توجد دقائق لعب مشتركة مسجّلة لك بعد.".to_string()
    } else {
        rows.iter()
            .enumerate()
            .map(|(i, (pid, mins))| {
                let name = display_name(ctx.serenity_context(), gid, *pid as u64);
                format!(
                    "**{}. {}** — `{}` لعبتماها سويًا",
                    i + 1,
                    name,
                    duration_text(*mins)
                )
            })
            .collect::<Vec<_>>()
            .join("\n")
    };
    let duo_line = rows
        .first()
        .filter(|(_, mins)| *mins >= 5)
        .map(|(pid, mins)| {
            let name = display_name(ctx.serenity_context(), gid, *pid as u64);
            format!("\n\n👑 **أقرب زميل لعب لك:** {name} (`{mins}` دقيقة)")
        })
        .unwrap_or_default();
    let desc = format!(
        "🔒 هذه الإحصاءات تخصك أنت فقط.\n\n{body}{duo_line}\n\n-# 15 دقيقة لعب مشتركة تتيح لك إرسال تزكية `/salute`."
    );
    let embed = helpers::styled_embed("🧬 سجل فريقك الخاص", colors::INFO)
        .description(domain::text::bidi_fit(&desc, 4096));
    let embed = helpers::embed_footer(embed, "الفويس مع الإخوة = دقائق مشتركة تُسجّل تلقائيًا");
    let reply = poise::CreateReply::default().embed(embed).ephemeral(true);
    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// 🕘 انشر سهرة عامة؛ تظهر الأعداد فقط ولا تُكشف الأسماء
#[poise::command(slash_command, guild_only)]
async fn when(
    ctx: PoiseCtx<'_>,
    #[description = "اسم اللعبة"]
    #[max_length = 50]
    game: String,
    #[description = "الساعة بتوقيت مصر (مثل 10pm أو 22:30)"]
    #[max_length = 30]
    time_cairo: String,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = ctx.author().id.get();
    // 600 s per-user card-spam cooldown (M-3 parity).
    if !cooldown_ready(&WHEN_CD, uid, Duration::from_secs(WHEN_COOLDOWN)) {
        return Err(BotError::arabic(format!(
            "⏳ نشر المواعيد متاح مرة كل **{} دقائق** — حاول بعد شوية.",
            WHEN_COOLDOWN / 60
        )));
    }
    let Some(dt) = domain::text::parse_cairo_time(&time_cairo) else {
        return Err(BotError::arabic(
            "❌ صيغة الوقت مش واضحة — اكتب مثلًا: `10pm` أو `22:30` أو `2026-12-05 21:00` (بتوقيت مصر).",
        ));
    };
    helpers::defer_ephemeral(&ctx).await?;
    let target_ch = find_guild_channel(ctx.serenity_context(), gid, chan::GAM_CHAT)
        .unwrap_or_else(|| ctx.channel_id());
    let game = domain::text::safe_external_text(&game, 50, true);
    let going = vec![uid];
    let start_unix = dt.timestamp();
    let body = session_embed_body(
        &game,
        uid,
        1,
        0,
        false,
        &domain::text::discord_ts(start_unix, "F"),
    );
    let embed = session_embed(&body, false);
    let rows = session_rows();
    let sent = target_ch
        .send_message(
            &ctx.http(),
            serenity::CreateMessage::new()
                .embed(embed)
                .components(rows)
                .allowed_mentions(serenity::CreateAllowedMentions::new()),
        )
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "INSERT INTO scheduled_sessions \
                 (guild_id, channel_id, message_id, host_id, game, start_ts, going_json) \
                 VALUES (?1,?2,?3,?4,?5,?6,?7)",
                sql_params![
                    gid as i64,
                    target_ch.get() as i64,
                    sent.id.get() as i64,
                    uid as i64,
                    game,
                    start_unix as f64,
                    ids_to_json(&going)
                ],
            )?;
            Ok(())
        })
        .map_err(helpers::storage_arabic)?;
    let _ = storage_sqlite::quest_mark(&state.db, gid, uid, &today_key(), 3);
    let ch_mention = format!("<#{target_ch}>");
    helpers::reply_text(
        &ctx,
        format!(
            "✅ تم نشر ميعاد **{game}** في {ch_mention} ({}) بدون أي منشن مزعج!",
            domain::text::discord_ts(start_unix, "F")
        ),
    )
    .await?;
    Ok(())
}

/// RSVP action rows (persistent custom ids `when_going` / `when_maybe` / `when_cancel`).
fn session_rows() -> Vec<serenity::CreateActionRow> {
    vec![serenity::CreateActionRow::Buttons(vec![
        serenity::CreateButton::new(cid::WHEN_GOING)
            .label("✅ جاي")
            .style(serenity::ButtonStyle::Success),
        serenity::CreateButton::new(cid::WHEN_MAYBE)
            .label("🤔 يمكن")
            .style(serenity::ButtonStyle::Secondary),
        serenity::CreateButton::new(cid::WHEN_CANCEL)
            .label("❌ إلغاء")
            .style(serenity::ButtonStyle::Danger),
    ])]
}

/// 📋 مهامك اليومية الـ 3 وبونص +150 XP
#[poise::command(slash_command, guild_only)]
async fn quests(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = ctx.author().id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let embed = quests_card(&state, gid, uid)?;
    let claim = can_claim(&state, gid, uid)?;
    let reply = poise::CreateReply::default()
        .embed(embed)
        .components(quest_rows(claim))
        .ephemeral(true);
    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// Builds the quests card embed (shared with the panels guide buttons).
pub fn quests_card(
    state: &Arc<BotState>,
    gid: u64,
    uid: u64,
) -> Result<serenity::CreateEmbed, BotError> {
    let day = today_key();
    let qs =
        storage_sqlite::quest_state(&state.db, gid, uid, &day).map_err(helpers::storage_arabic)?;
    let hint = daily_streak_hint(state, gid, uid, &day);
    let body = quests_embed_body(qs.q1, qs.q2, qs.q3, qs.bonus_claimed, &hint);
    let color = if qs.q1 && qs.q2 && qs.q3 {
        colors::SUCCESS
    } else {
        colors::INFO
    };
    Ok(helpers::styled_embed("📋 مهامك اليومية", color)
        .description(domain::text::bidi_fit(&body, 4096)))
}

fn can_claim(state: &Arc<BotState>, gid: u64, uid: u64) -> Result<bool, BotError> {
    let day = today_key();
    let qs =
        storage_sqlite::quest_state(&state.db, gid, uid, &day).map_err(helpers::storage_arabic)?;
    Ok(qs.q1 && qs.q2 && qs.q3 && !qs.bonus_claimed)
}

fn quest_rows(can_claim: bool) -> Vec<serenity::CreateActionRow> {
    let (label, style, disabled) = if can_claim {
        (
            "🎁 استلم بونص المهام (+150 XP)",
            serenity::ButtonStyle::Success,
            false,
        )
    } else {
        (
            "🔒 أكمل المهام الـ 3 أولًا",
            serenity::ButtonStyle::Secondary,
            true,
        )
    };
    vec![serenity::CreateActionRow::Buttons(vec![
        serenity::CreateButton::new("quest_claim_bonus")
            .label(label)
            .style(style)
            .disabled(disabled),
    ])]
}

/// Quiet daily-streak reminder (S6): streak ≥ 3 and `/daily` not taken today.
fn daily_streak_hint(state: &Arc<BotState>, gid: u64, uid: u64, day: &str) -> String {
    let row: Option<(String, i64)> = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT last_claim, streak FROM daily_streak WHERE guild_id=?1 AND user_id=?2",
                sql_params![gid as i64, uid as i64],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?)
        })
        .unwrap_or(None);
    match row {
        Some((last, streak)) if last != day && streak >= 3 => {
            format!("\n> 🔥 **تذكير هادئ:** ستريكك اليومي **{streak} أيام** — لا تنسَ `/daily` قبل منتصف الليل!")
        }
        _ => String::new(),
    }
}

/// 🛡️ متجر الزينة: حرس الستريك وإطارات وألقاب البروفايل
#[poise::command(slash_command, guild_only)]
async fn cosmetics(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = ctx.author().id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let xp = storage_sqlite::xp_balance(&state.db, gid, uid).map_err(helpers::storage_arabic)?;
    let cos =
        storage_sqlite::cosmetics_get(&state.db, gid, uid).map_err(helpers::storage_arabic)?;
    let current_label = PROFILE_FRAMES
        .iter()
        .find(|(k, _, _)| *k == cos.frame_style)
        .map(|(_, l, _)| *l)
        .unwrap_or("👑 ذهبي ملكي");
    let desc = format!(
        "## 🛡️ متجر الزينة وحرس الستريك\n{}\n\
         - **🛡️ حرس الستريك (`{STREAK_SHIELD_PRICE} XP`):** يحمي ستريك `/daily` تلقائيًا لو غبت يوم!\n\
         - **🎨 إطارات `/profile` (`400–500 XP`):** نيون RGB، ناري، سماوي، بنفسجي ملكي.\n\
         - **🏷️ لقب مخصّص (`400 XP`):** يظهر مباشرة على كارت بروفايلك!",
        ansi_box(
            "رصيدك ومقتنياتك",
            &[
                format!("رصيدك: {} XP", crate::util::thousands(xp.max(0) as u64)),
                format!("درع حرس الستريك: {}", cos.streak_shield),
                format!("الإطار الحالي: {current_label}"),
            ]
        ),
    );
    let embed = helpers::styled_embed("🛡️ متجر الزينة وحرس الستريك", colors::HANGOUT)
        .description(domain::text::bidi_fit(&desc, 4096));
    let reply = poise::CreateReply::default()
        .embed(embed)
        .components(cosmetics_rows())
        .ephemeral(true);
    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// Cosmetics purchase components: frame select + shield/title buttons.
fn cosmetics_rows() -> Vec<serenity::CreateActionRow> {
    let options: Vec<serenity::CreateSelectMenuOption> = PROFILE_FRAMES
        .iter()
        .filter(|(k, _, _)| *k != "gold")
        .map(|(k, label, price)| {
            serenity::CreateSelectMenuOption::new(*label, *k).description(format!("{price} XP"))
        })
        .collect();
    let select = serenity::CreateSelectMenu::new(
        "cosmetics_frame",
        serenity::CreateSelectMenuKind::String { options },
    )
    .placeholder("🎨 اشتري أو بدّل إطار كارت /profile");
    vec![
        serenity::CreateActionRow::SelectMenu(select),
        serenity::CreateActionRow::Buttons(vec![
            serenity::CreateButton::new("cosmetics_shield")
                .label(format!("🛡️ اشتري حرس الستريك ({STREAK_SHIELD_PRICE} XP)"))
                .style(serenity::ButtonStyle::Success),
            serenity::CreateButton::new("cosmetics_title")
                .label("🏷️ لقب مخصّص (400 XP)")
                .style(serenity::ButtonStyle::Primary),
        ]),
    ]
}

/// 🎁 إهداء نقاط XP لأخ في السيرفر (بضريبة 5% لحماية الاقتصاد)
#[poise::command(slash_command, guild_only)]
async fn gift(
    ctx: PoiseCtx<'_>,
    #[description = "الأخ المستلم"] member: serenity::Member,
    #[description = "الكمية (من 50 إلى 2000)"] amount: i64,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = ctx.author().id.get();
    let target = member.user.id.get();
    if member.user.bot || target == uid {
        return Err(BotError::arabic("❌ اختار عضو حقيقي غيرك!"));
    }
    if !(GIFT_MIN..=GIFT_DAILY_LIMIT).contains(&amount) {
        return Err(BotError::arabic(format!(
            "❌ الكمية لازم تكون بين `50` و `{GIFT_DAILY_LIMIT}` XP."
        )));
    }
    let interaction_id = match ctx {
        poise::Context::Application(sc) => sc.interaction.id.get(),
        _ => 0,
    };
    helpers::defer_ephemeral(&ctx).await?;
    let now = domain::text::now_cairo();
    let periods = storage_sqlite::PeriodKeys {
        month: now.format("%Y-%m").to_string(),
        week: now.format("%G-W%V").to_string(),
    };
    let day = now.format("%Y-%m-%d").to_string();
    let outcome = storage_sqlite::gift_transfer(
        &state.db,
        gid,
        interaction_id,
        uid,
        target,
        amount,
        GIFT_TAX_BPS,
        GIFT_DAILY_LIMIT,
        &day,
        &periods,
    )
    .map_err(helpers::storage_arabic)?;
    match outcome {
        storage_sqlite::GiftOutcome::Replay => {
            helpers::reply_text(&ctx, "✅ الهدية دي مسجلة بالفعل.").await?;
        }
        storage_sqlite::GiftOutcome::DailyLimit { remaining } => {
            helpers::reply_text(
                &ctx,
                format!("⏳ الحد اليومي للإهداء `{GIFT_DAILY_LIMIT} XP` — فاضلك `{remaining} XP`."),
            )
            .await?;
        }
        storage_sqlite::GiftOutcome::Insufficient { balance } => {
            helpers::reply_text(
                &ctx,
                format!(
                    "❌ رصيدك الحالي `{}` XP أقل من المبلغ المطلوب.",
                    crate::util::thousands(balance.max(0) as u64)
                ),
            )
            .await?;
        }
        storage_sqlite::GiftOutcome::StaleEpoch => {
            helpers::reply_text(&ctx, "❌ الهدية قبل المسح.").await?;
        }
        storage_sqlite::GiftOutcome::Conflict => {
            helpers::reply_text(&ctx, "⚠️ تعذّر تأكيد الهدية؛ راجع الإدارة قبل تكرارها.").await?;
        }
        storage_sqlite::GiftOutcome::Sent { .. } => {
            let (tax, net) = gift_split(amount);
            let receipt = helpers::styled_embed("🎁 تم إرسال الهدية", colors::SUCCESS).description(
                domain::text::bidi_fit(
                    &format!(
                        "أُرسل إلى **{}** صافي **`{}` XP**.\n**المخصوم من رصيدك:** `{}` XP\n**ضريبة حماية الاقتصاد:** `{}` XP",
                        domain::text::bidi_fix(member.display_name(), None),
                        crate::util::thousands(net.max(0) as u64),
                        crate::util::thousands(amount as u64),
                        crate::util::thousands(tax.max(0) as u64),
                    ),
                    4096,
                ),
            );
            let reply = poise::CreateReply::default()
                .embed(receipt)
                .allowed_mentions(serenity::CreateAllowedMentions::new())
                .ephemeral(true);
            poise::send_reply(ctx, reply)
                .await
                .map_err(|e| BotError::Discord(e.to_string()))?;
            let notice = helpers::styled_embed("🎁 وصلتك هدية نقاط", colors::SUCCESS).description(
                domain::text::bidi_fit(
                    &format!(
                        "أرسل لك **{}** صافي **`{}` XP**.\n🔒 تفاصيل رصيدك لا تظهر للآخرين.",
                        ctx.author().display_name(),
                        crate::util::thousands(net.max(0) as u64)
                    ),
                    4096,
                ),
            );
            dm_embed_temp(ctx.serenity_context(), member.user.id, notice).await;
        }
    }
    Ok(())
}

/// Temporary DM (delete_after parity via spawn) — failures never abort.
async fn dm_embed_temp(
    ctx: &serenity::Context,
    user: serenity::UserId,
    embed: serenity::CreateEmbed,
) {
    let Ok(dm) = user.create_dm_channel(&ctx.http).await else {
        return;
    };
    let http = ctx.http.clone();
    if let Ok(sent) = dm
        .send_message(
            &http,
            serenity::CreateMessage::new()
                .embed(embed)
                .allowed_mentions(serenity::CreateAllowedMentions::new()),
        )
        .await
    {
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(300)).await;
            let _ = dm.id.delete_message(&http, sent.id).await;
        });
    }
}

/// 🧾 إيصالاتك الأخيرة
#[poise::command(slash_command, guild_only)]
async fn receipts(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = ctx.author().id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let rows = storage_sqlite::receipts_recent(&state.db, gid, uid, 10)
        .map_err(helpers::storage_arabic)?;
    let labels = [
        ("sent", "🎁 هدية أرسلتها"),
        ("received", "🎁 هدية استلمتها"),
        ("purchase", "🛍️ زينة — السعر المسجّل"),
    ];
    let text = if rows.is_empty() {
        "🧾 مفيش إيصالات مسجّلة.".to_string()
    } else {
        let mut text = "🧾 **آخر إيصالاتك**\n".to_string();
        for row in &rows {
            let label = labels
                .iter()
                .find(|(k, _)| *k == row.kind)
                .map(|(_, l)| *l)
                .unwrap_or("• إيصال");
            text.push_str(&format!(
                "• {label}: `{}` XP\n",
                crate::util::thousands(row.amount.max(0) as u64)
            ));
        }
        text.push_str(
            "سعر الزينة مسجّل بالسعر الأصلي؛ مش بالضرورة المبلغ المخصوم. السجل محدود وقد يُمسح عند المسح.",
        );
        text
    };
    helpers::reply_text(&ctx, text).await?;
    Ok(())
}

/// ⏰ حوّل وقت مصر لتوقيتك المحلي بكود جاهز للنسخ
#[poise::command(slash_command)]
async fn whenis(
    ctx: PoiseCtx<'_>,
    #[description = "الوقت بتوقيت مصر (مثال: 9pm أو 21:30)"]
    #[max_length = 30]
    time_cairo: String,
) -> Result<(), BotError> {
    let Some(dt) = domain::text::parse_cairo_time(&time_cairo) else {
        return Err(BotError::arabic(
            "❌ صيغة غير مفهومة — اكتب مثلًا: `9pm` أو `21:30` أو `2026-12-05 21:00`.",
        ));
    };
    let ts = dt.timestamp();
    let full = domain::text::discord_ts(ts, "F");
    let rel = domain::text::discord_ts(ts, "R");
    helpers::reply_text(
        &ctx,
        format!(
            "⏰ **التوقيت بتوقيتك المحلي:** {full} ({rel})\n📋 **انسخ الكود ده لأي رسالة:** ``{full} ({rel})``"
        ),
    )
    .await?;
    Ok(())
}

/// Registered slash commands of this domain.
pub fn commands() -> Vec<poise::Command<Arc<BotState>, BotError>> {
    vec![
        salute(),
        squad(),
        when(),
        quests(),
        cosmetics(),
        gift(),
        receipts(),
        whenis(),
    ]
}

// ─────────────────────────── message hooks (chat/intro XP) ───────────────────────────

pub async fn on_message(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    msg: &serenity::Message,
) -> Result<bool, BotError> {
    let Some(guild_id) = msg.guild_id else {
        return Ok(false);
    };
    let gid = guild_id.get();
    let uid = msg.author.id.get();
    let Some(member) = guild_id
        .to_guild_cached(&ctx.cache)
        .and_then(|g| g.members.get(&msg.author.id).cloned())
    else {
        return Ok(false);
    };

    // ── chat XP: 4..9 XP per 60 s per member ──
    if !msg.content.trim().is_empty() && state.chat_xp_ready(gid, uid) {
        let amount = random_xp_amount();
        let outcome = award_xp(state, gid, uid, msg.id.get(), amount);
        if let Ok(storage_sqlite::XpOutcome::Applied { new_total }) = outcome {
            let new_lvl = domain::progression::level_for_total_xp(new_total.max(0) as u64);
            let old_lvl =
                domain::progression::level_for_total_xp((new_total - amount).max(0) as u64);
            if new_lvl > old_lvl {
                level_up_announce(ctx, gid, &member, new_lvl).await;
            }
        }
    }

    // ── intro XP: first real self-introduction in the intro channel (+50 once) ──
    if let Some(intro_ch) = find_guild_channel(ctx, gid, chan::INTRO) {
        if msg.channel_id == intro_ch && msg.content.trim().chars().count() >= 10 {
            let inserted = state
                .db
                .with_tx(|tx| {
                    let changed = tx.execute(
                        "INSERT OR IGNORE INTO intro_done (guild_id, user_id, created_at) VALUES (?1,?2,?3)",
                        sql_params![gid as i64, uid as i64, crate::util::now_secs()],
                    )?;
                    Ok(changed > 0)
                })
                .unwrap_or(false);
            if inserted {
                let amount = domain::progression::INTRO_XP_BONUS as i64;
                if let Ok(storage_sqlite::XpOutcome::Applied { new_total }) =
                    award_xp(state, gid, uid, msg.id.get(), amount)
                {
                    let _ = grant_level_roles(ctx, gid, &member, new_total.max(0) as u64).await;
                }
                let _ = msg
                    .reply(
                        &ctx.http,
                        format!(
                            "🎉 أول تعريف ليك في السيرفر = **+{} XP**! نورت البيت",
                            domain::progression::INTRO_XP_BONUS
                        ),
                    )
                    .await;
            }
        }
    }
    Ok(false)
}

/// XP award with Cairo period keys (helpers::award_xp for gateway hooks).
fn award_xp(
    state: &Arc<BotState>,
    gid: u64,
    uid: u64,
    interaction_id: u64,
    amount: i64,
) -> Result<storage_sqlite::XpOutcome, BotError> {
    let now = domain::text::now_cairo();
    let periods = storage_sqlite::PeriodKeys {
        month: now.format("%Y-%m").to_string(),
        week: now.format("%G-W%V").to_string(),
    };
    storage_sqlite::xp_adjust(&state.db, gid, uid, interaction_id, amount, &periods)
        .map_err(helpers::storage_arabic)
}

/// Level-up announcement in ⭐・المستويات (temporary message, F-18 parity).
async fn level_up_announce(
    ctx: &serenity::Context,
    gid: u64,
    member: &serenity::Member,
    new_lvl: u64,
) {
    let Some(target) = find_guild_channel(ctx, gid, chan::LEVELUP) else {
        return;
    };
    let content = format!(
        "🎉 **{} وصل للمستوى {}!**\n╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\nشوية كمان والمستوى **{}** في انتظارك — كمّل ⚡",
        member.mention(),
        new_lvl,
        new_lvl + 1
    );
    let http = ctx.http.clone();
    let sent = target
        .send_message(
            &http,
            serenity::CreateMessage::new()
                .content(domain::text::bidi_fix(&content, None))
                .allowed_mentions(
                    serenity::CreateAllowedMentions::new().users(vec![member.user.id]),
                ),
        )
        .await
        .map(|m| m.id);
    if let Ok(id) = sent {
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(120)).await;
            let _ = target.delete_message(&http, id).await;
        });
    }
    let granted = grant_level_roles(
        ctx,
        gid,
        member,
        domain::progression::total_xp_for_level(new_lvl),
    )
    .await;
    if let Some(role) = granted {
        let _ = target
            .send_message(
                &ctx.http,
                serenity::CreateMessage::new().content(format!("🎁 واخد رتبة **{role}**!")),
            )
            .await;
    }
}

// ─────────────────────────── component hooks ───────────────────────────

/// Ephemeral component reply (rooms.rs parity).
fn ephemeral_reply(text: &str) -> serenity::CreateInteractionResponse {
    serenity::CreateInteractionResponse::Message(
        serenity::CreateInteractionResponseMessage::new()
            .content(domain::text::bidi_fix(text, None))
            .ephemeral(true),
    )
}

pub async fn on_component(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<bool, BotError> {
    let Some(guild_id) = component.guild_id else {
        return Ok(false);
    };
    let gid = guild_id.get();
    let uid = component.user.id.get();
    match component.data.custom_id.as_str() {
        cid::WHEN_GOING | cid::WHEN_MAYBE | cid::WHEN_CANCEL => {
            handle_rsvp(ctx, state, component, gid, uid).await?;
            Ok(true)
        }
        "quest_claim_bonus" => {
            handle_quest_claim(ctx, state, component, gid, uid).await?;
            Ok(true)
        }
        "cosmetics_shield" | "cosmetics_title" | "cosmetics_frame" => {
            handle_cosmetics_buy(ctx, state, component, gid, uid).await?;
            Ok(true)
        }
        cids::WC_DONE => {
            handle_wildcard_done(ctx, state, component, gid, uid).await?;
            Ok(true)
        }
        cid::AA_GG => {
            handle_gg_vote(ctx, state, component, gid, uid).await?;
            Ok(true)
        }
        _ => Ok(false),
    }
}

/// Staff level for component interactions (mirror of helpers::staff_level; sync —
/// cache reads and storage reads only, safe under the RSVP lock).
fn component_level(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    guild_id: serenity::GuildId,
    user: serenity::UserId,
) -> u8 {
    let uid = user.get();
    if state.config.owner_ids().iter().any(|o| o.get() == uid) {
        return 5;
    }
    let Some(g) = guild_id.to_guild_cached(&ctx.cache) else {
        return 0;
    };
    if g.owner_id == user {
        return 5;
    }
    let member_roles: Vec<u64> = g
        .members
        .get(&user)
        .map(|m| m.roles.iter().map(|r| r.get()).collect())
        .unwrap_or_default();
    let records = storage_sqlite::staff_roles(&state.db, guild_id.get()).unwrap_or_default();
    let mut level = 0u8;
    for (name, lvl) in domain::catalog::STAFF_LEVELS {
        if let Some((_, rid)) = records.iter().find(|(rname, _)| rname == name) {
            if member_roles.contains(rid) && lvl > level {
                level = lvl;
            }
        }
    }
    level
}

/// Reads the scheduled session row for a message (None when expired).
#[allow(clippy::type_complexity)]
fn read_session(
    state: &Arc<BotState>,
    msg_id: u64,
) -> Result<Option<(i64, i64, String, f64, String, String, i64)>, BotError> {
    state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT id, host_id, game, start_ts, going_json, maybe_json, opened \
                 FROM scheduled_sessions WHERE message_id=?1",
                sql_params![msg_id as i64],
                |r| {
                    Ok((
                        r.get(0)?,
                        r.get(1)?,
                        r.get(2)?,
                        r.get(3)?,
                        r.get(4)?,
                        r.get(5)?,
                        r.get(6)?,
                    ))
                },
            )
            .optional()?)
        })
        .map_err(helpers::storage_arabic)
}

/// Outcome of the lock-scoped RSVP read-modify-write pass.
enum RsvpPass {
    Missing,
    Opened,
    CancelDenied,
    Cancelled,
    GoingFull,
    MaybeFull,
    Updated(String),
}

/// RSVP toggle (M20: read-modify-write serialized per message lock; the lock is
/// never held across an await — all state mutation completes before Discord IO).
async fn handle_rsvp(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
    gid: u64,
    uid: u64,
) -> Result<(), BotError> {
    let msg_id = component.message.id.get();
    let lock = {
        let mut locks = state.rsvp_locks.lock();
        if locks.len() > 512 {
            locks.clear();
        }
        locks.entry(msg_id).or_default().clone()
    };
    // Lock scope: DB reads/writes + decision only — no awaits inside.
    let pass = {
        let _guard = lock.lock();
        let session = read_session(state, msg_id)?;
        match session {
            None => RsvpPass::Missing,
            Some((sid, host_id, game, start_ts, gj, mj, opened)) => decide_rsvp(
                ctx, state, component, gid, uid, sid, host_id, game, start_ts, gj, mj, opened,
            )?,
        }
    };
    // Discord IO happens after the lock is released (no guard across await).
    match pass {
        RsvpPass::Missing => finish_ephemeral(ctx, component, "❌ الميعاد ده انتهى.").await,
        RsvpPass::Opened => finish_ephemeral(ctx, component, "ℹ️ السهرة بدأت بالفعل!").await,
        RsvpPass::CancelDenied => {
            finish_ephemeral(ctx, component, "❌ الإلغاء لصاحب الميعاد فقط.").await
        }
        RsvpPass::Cancelled => finish_cancel(ctx, component).await,
        RsvpPass::GoingFull => {
            finish_ephemeral(
                ctx,
                component,
                "ℹ️ اكتمل الحد الآمن للمشاركين في هذه السهرة (25 شخصًا).",
            )
            .await
        }
        RsvpPass::MaybeFull => {
            finish_ephemeral(ctx, component, "ℹ️ اكتمل حد قائمة «ربما» (25 شخصًا).").await
        }
        RsvpPass::Updated(body) => {
            let updated = serenity::CreateInteractionResponse::UpdateMessage(
                serenity::CreateInteractionResponseMessage::new()
                    .embed(session_embed(&body, false))
                    .components(session_rows()),
            );
            component
                .create_response(&ctx.http, updated)
                .await
                .map_err(|e| BotError::Discord(e.to_string()))?;
            Ok(())
        }
    }
}

/// Lock-scoped RSVP decision + storage mutation (pure with respect to awaits).
#[allow(clippy::too_many_arguments)]
fn decide_rsvp(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
    gid: u64,
    uid: u64,
    sid: i64,
    host_id: i64,
    game: String,
    start_ts: f64,
    gj: String,
    mj: String,
    opened: i64,
) -> Result<RsvpPass, BotError> {
    if opened == 1 {
        return Ok(RsvpPass::Opened);
    }
    let action = component.data.custom_id.as_str();
    if action == cid::WHEN_CANCEL {
        let staff = component_level(
            ctx,
            state,
            guild_id_for(component),
            serenity::UserId::new(uid),
        );
        if uid != host_id as u64 && staff < 3 {
            return Ok(RsvpPass::CancelDenied);
        }
        state
            .db
            .with_tx(|tx| {
                tx.execute(
                    "DELETE FROM scheduled_sessions WHERE id=?1",
                    sql_params![sid],
                )?;
                Ok(())
            })
            .map_err(helpers::storage_arabic)?;
        return Ok(RsvpPass::Cancelled);
    }
    let mut going = ids_from_json(&gj);
    let mut maybe = ids_from_json(&mj);
    if action == cid::WHEN_GOING {
        if let Some(pos) = going.iter().position(|u| *u == uid) {
            going.remove(pos);
        } else if going.len() >= RSVP_CAP {
            return Ok(RsvpPass::GoingFull);
        } else {
            going.push(uid);
            maybe.retain(|u| *u != uid);
            let _ = storage_sqlite::quest_mark(&state.db, gid, uid, &today_key(), 3);
        }
    } else if let Some(pos) = maybe.iter().position(|u| *u == uid) {
        maybe.remove(pos);
    } else if maybe.len() >= RSVP_CAP {
        return Ok(RsvpPass::MaybeFull);
    } else {
        maybe.push(uid);
        going.retain(|u| *u != uid);
    }
    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "UPDATE scheduled_sessions SET going_json=?1, maybe_json=?2 WHERE id=?3",
                sql_params![ids_to_json(&going), ids_to_json(&maybe), sid],
            )?;
            Ok(())
        })
        .map_err(helpers::storage_arabic)?;
    Ok(RsvpPass::Updated(session_embed_body(
        &game,
        host_id as u64,
        going.len(),
        maybe.len(),
        false,
        &domain::text::discord_ts(start_ts as i64, "F"),
    )))
}

/// Guild id of a component interaction (never zero in real traffic).
fn guild_id_for(component: &serenity::ComponentInteraction) -> serenity::GuildId {
    component.guild_id.unwrap_or_default()
}

/// Sends the ephemeral component reply and swallows Discord failures.
async fn finish_ephemeral(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
    text: &str,
) -> Result<(), BotError> {
    component
        .create_response(&ctx.http, ephemeral_reply(text))
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// Cancels a session: plain text card without buttons.
async fn finish_cancel(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let updated = serenity::CreateInteractionResponse::UpdateMessage(
        serenity::CreateInteractionResponseMessage::new()
            .content(domain::text::bidi_fix("❌ **تم إلغاء الميعاد.**", None))
            .components(Vec::new()),
    );
    component
        .create_response(&ctx.http, updated)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// Quest bonus claim (+150 XP, atomic via quest_claim_bonus).
async fn handle_quest_claim(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
    gid: u64,
    uid: u64,
) -> Result<(), BotError> {
    let day = today_key();
    let bonus = storage_sqlite::quest_claim_bonus(
        &state.db,
        gid,
        uid,
        &day,
        QUEST_BONUS_XP,
        component.id.get(),
    )
    .map_err(helpers::storage_arabic)?;
    match bonus {
        storage_sqlite::QuestBonus::Granted => {
            if let Some(member) = guild_id_cached_member(ctx, component.guild_id, component.user.id)
            {
                let total = storage_sqlite::xp_balance(&state.db, gid, uid).unwrap_or(0);
                let _ = grant_level_roles(ctx, gid, &member, total.max(0) as u64).await;
            }
            finish_ephemeral(ctx, component, "🎉 أكملت مهامك واستلمت **+150 XP**!").await
        }
        storage_sqlite::QuestBonus::Incomplete => {
            finish_ephemeral(ctx, component, "❌ لسه ما كمّلتش المهام!").await
        }
        storage_sqlite::QuestBonus::Already => {
            finish_ephemeral(ctx, component, "ℹ️ استلمت البونص بالفعل!").await
        }
    }
}

fn guild_id_cached_member(
    ctx: &serenity::Context,
    guild_id: Option<serenity::GuildId>,
    user: serenity::UserId,
) -> Option<serenity::Member> {
    guild_id
        .and_then(|gid| gid.to_guild_cached(&ctx.cache))
        .and_then(|g| g.members.get(&user).cloned())
}

/// Cosmetics purchase (shield / title / frame) through the atomic store path.
async fn handle_cosmetics_buy(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
    gid: u64,
    uid: u64,
) -> Result<(), BotError> {
    let action = component.data.custom_id.as_str();
    // Title needs member text input; the modal pipeline is not dispatched, so the
    // button explains the flow instead of silently failing (documented deviation).
    if action == "cosmetics_title" {
        return finish_ephemeral(
            ctx,
            component,
            "🏷️ اللقب المخصّص يُشترى من المتجر عبر أمر الزينة قريبًا؛ شراء الإطارات وحرس الستريك متاح الآن.",
        )
        .await;
    }
    let (kind, value, price) = if action == "cosmetics_shield" {
        ("shield", String::new(), STREAK_SHIELD_PRICE)
    } else {
        let chosen = match &component.data.kind {
            serenity::ComponentInteractionDataKind::StringSelect { values } => {
                values.first().cloned().unwrap_or_default()
            }
            _ => String::new(),
        };
        let Some((_, _, frame_price)) = PROFILE_FRAMES.iter().find(|(k, _, _)| *k == chosen) else {
            return finish_ephemeral(ctx, component, "❌ إطار غير معروف.").await;
        };
        ("frame", chosen, *frame_price)
    };
    let outcome = storage_sqlite::cosmetics_purchase(
        &state.db,
        gid,
        uid,
        component.id.get(),
        kind,
        &value,
        price,
    )
    .map_err(helpers::storage_arabic)?;
    let msg = match outcome {
        storage_sqlite::PurchaseOutcome::Purchased { remaining, .. } => {
            if kind == "shield" {
                format!("🛡️ تم شراء حرس الستريك! معاك **`{remaining}`** درع.")
            } else {
                let label = PROFILE_FRAMES
                    .iter()
                    .find(|(k, _, _)| *k == value)
                    .map(|(_, l, _)| *l)
                    .unwrap_or("الإطار");
                format!("🎨 تم تفعيل إطار **{label}**!")
            }
        }
        storage_sqlite::PurchaseOutcome::Insufficient { .. } => "❌ رصيد XP غير كافٍ.".to_string(),
        storage_sqlite::PurchaseOutcome::AlreadyOwned => {
            "ℹ️ الإطار ده مملوك بالفعل — تم تفعيله.".to_string()
        }
        storage_sqlite::PurchaseOutcome::StaleEpoch => "❌ العملية قبل المسح.".to_string(),
    };
    finish_ephemeral(ctx, component, &msg).await
}

/// Humans currently inside the given voice channel (H15 parity).
fn voice_eligible(ctx: &serenity::Context, guild_id: u64, channel_id: u64) -> HashSet<u64> {
    let Some(g) = ctx.cache.guild(serenity::GuildId::new(guild_id)) else {
        return HashSet::new();
    };
    let target = serenity::ChannelId::new(channel_id);
    g.voice_states
        .iter()
        .filter(|(_, vs)| vs.channel_id == Some(target))
        .filter(|(uid, _)| g.members.get(uid).map(|m| !m.user.bot).unwrap_or(false))
        .map(|(uid, _)| uid.get())
        .collect()
}

/// Wildcard challenge confirm (`wc_done`): voice-only majority, +25 XP once.
async fn handle_wildcard_done(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
    gid: u64,
    uid: u64,
) -> Result<(), BotError> {
    let msg_id = component.message.id.get();
    let row: Option<(i64, String, String, i64, f64)> = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT owner_id, game, participants, rewarded, expires_at \
                 FROM wildcard_challenges WHERE guild_id=?1 AND message_id=?2",
                sql_params![gid as i64, msg_id as i64],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
            )
            .optional()?)
        })
        .map_err(helpers::storage_arabic)?;
    let Some((_owner_id, title, _participants, rewarded, expires_at)) = row else {
        return finish_ephemeral(ctx, component, "ℹ️ التحدي ده انتهى بالفعل.").await;
    };
    if rewarded == 1 {
        return finish_ephemeral(ctx, component, "ℹ️ التحدي ده انتهى بالفعل.").await;
    }
    if crate::util::now_secs() > expires_at {
        let _ = state.db.with_tx(|tx| {
            tx.execute(
                "DELETE FROM wildcard_challenges WHERE guild_id=?1 AND message_id=?2",
                sql_params![gid as i64, msg_id as i64],
            )?;
            Ok(())
        });
        return finish_ephemeral(
            ctx,
            component,
            "⌛ انتهى التحدي — التحديات مدتها 10 دقائق، ابدأ واحدًا جديدًا!",
        )
        .await;
    }
    // H15-a: confirm inside the same voice channel; eligible = current humans.
    let channel_id = component.message.channel_id;
    let is_voice = ctx
        .cache
        .guild(serenity::GuildId::new(gid))
        .and_then(|g| {
            g.channels
                .get(&channel_id)
                .map(|c| c.kind == serenity::ChannelType::Voice)
        })
        .unwrap_or(false);
    if !is_voice {
        return finish_ephemeral(ctx, component, "❌ تأكيد التحدي متاح داخل روم الفويس فقط.").await;
    }
    let eligible = voice_eligible(ctx, gid, channel_id.get());
    if !eligible.contains(&uid) {
        return finish_ephemeral(
            ctx,
            component,
            "❌ لازم تكون جوه روم الفويس مع السكواد وقت التأكيد!",
        )
        .await;
    }
    let need = wildcard_need(eligible.len());
    // Bounded in-memory voter set (restart-safe fallback: the click itself counts).
    let confirmed: Vec<u64> = {
        let mut votes = WILDCARD_VOTES.lock();
        if votes.len() > 256 {
            votes.clear();
        }
        let set = votes.entry(msg_id).or_default();
        set.insert(uid);
        set.intersection(&eligible).copied().collect::<Vec<_>>()
    };
    if confirmed.len() < need {
        return finish_ephemeral(
            ctx,
            component,
            &format!(
                "✅ تم تسجيل تأكيدك (`{}/{need}`) — محتاجين تأكيد باقي السكواد!",
                confirmed.len()
            ),
        )
        .await;
    }
    // Claim the reward flag first (single grant per challenge message).
    let claimed = state
        .db
        .with_tx(|tx| {
            let changed = tx.execute(
                "UPDATE wildcard_challenges SET rewarded=1 WHERE guild_id=?1 AND message_id=?2 AND rewarded=0",
                sql_params![gid as i64, msg_id as i64],
            )?;
            Ok(changed == 1)
        })
        .unwrap_or(false);
    if !claimed {
        return finish_ephemeral(ctx, component, "ℹ️ مكافأة التحدي دي اتوزعت بالفعل.").await;
    }
    let mut failed = false;
    for voter in &confirmed {
        let outcome = award_xp(state, gid, *voter, component.id.get(), WILDCARD_XP);
        match outcome {
            Ok(storage_sqlite::XpOutcome::Applied { new_total }) => {
                if let Some(member) =
                    guild_id_cached_member(ctx, component.guild_id, serenity::UserId::new(*voter))
                {
                    let _ = grant_level_roles(ctx, gid, &member, new_total.max(0) as u64).await;
                }
            }
            _ => failed = true,
        }
    }
    if failed {
        let _ = state.db.with_tx(|tx| {
            tx.execute(
                "UPDATE wildcard_challenges SET rewarded=0 WHERE guild_id=?1 AND message_id=?2",
                sql_params![gid as i64, msg_id as i64],
            )?;
            Ok(())
        });
        WILDCARD_VOTES.lock().remove(&msg_id);
        return finish_ephemeral(ctx, component, "⚠️ تعذّر تأكيد المكافأة.").await;
    }
    let title_clean = domain::text::bidi_fit(&title, 100);
    let updated = serenity::CreateInteractionResponse::UpdateMessage(
        serenity::CreateInteractionResponseMessage::new()
            .content(domain::text::bidi_fix(
                &format!("🏆 **كفو يا أبطال!** تم تنفيذ التحدي **{title_clean}** وحصل المشاركون على **+{WILDCARD_XP} XP**!"),
                None,
            ))
            .components(Vec::new()),
    );
    component
        .create_response(&ctx.http, updated)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// After-action GG vote (`aa_gg_btn`): +1 GG per participant, cap 3/day (M20).
async fn handle_gg_vote(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
    gid: u64,
    uid: u64,
) -> Result<(), BotError> {
    let msg_id = component.message.id.get();
    let day = today_key();
    let report: Option<String> = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT participant_ids FROM after_action_reports WHERE guild_id=?1 AND message_id=?2",
                sql_params![gid as i64, msg_id as i64],
                |r| r.get(0),
            )
            .optional()?)
        })
        .map_err(helpers::storage_arabic)?;
    let Some(participants_json) = report else {
        return finish_ephemeral(
            ctx,
            component,
            "⚠️ الملخص ده قديم أو غير مسجل؛ مفيش نقطة GG اتحسبت.",
        )
        .await;
    };
    let inserted = state
        .db
        .with_tx(|tx| {
            let changed = tx.execute(
                "INSERT OR IGNORE INTO after_action_gg_votes (guild_id, message_id, user_id, created_at) \
                 VALUES (?1,?2,?3,?4)",
                sql_params![gid as i64, msg_id as i64, uid as i64, crate::util::now_secs()],
            )?;
            Ok(changed > 0)
        })
        .map_err(helpers::storage_arabic)?;
    if !inserted {
        return finish_ephemeral(ctx, component, "❤️ أنت قلت GG للسهرة دي بالفعل!").await;
    }
    let count: i64 = state
        .db
        .with_tx(|tx| {
            // M20: 3 GG rewards/day/member — the cap ledger reuses the bounded
            // `gift_daily` table with a `gg:` day-key namespace (schema unchanged).
            for pid in ids_from_json(&participants_json) {
                if pid == uid {
                    continue;
                }
                let cap_key = format!("gg:{day}");
                let used: i64 = tx
                    .query_row(
                        "SELECT COALESCE((SELECT amount FROM gift_daily WHERE guild_id=?1 AND user_id=?2 AND day_key=?3), 0)",
                        sql_params![gid as i64, pid as i64, cap_key],
                        |r| r.get(0),
                    )
                    .unwrap_or(0);
                if used >= GG_DAILY_CAP {
                    continue;
                }
                tx.execute(
                    "INSERT INTO user_cosmetics (guild_id, user_id, gg_points) VALUES (?1,?2,1) \
                     ON CONFLICT(guild_id, user_id) DO UPDATE SET gg_points=gg_points+1",
                    sql_params![gid as i64, pid as i64],
                )?;
                tx.execute(
                    "INSERT INTO gift_daily (guild_id, user_id, day_key, amount) VALUES (?1,?2,?3,1) \
                     ON CONFLICT(guild_id, user_id, day_key) DO UPDATE SET amount=amount+1",
                    sql_params![gid as i64, pid as i64, cap_key],
                )?;
            }
            let count: i64 = tx.query_row(
                "SELECT COUNT(*) FROM after_action_gg_votes WHERE guild_id=?1 AND message_id=?2",
                sql_params![gid as i64, msg_id as i64],
                |r| r.get(0),
            )?;
            Ok(count)
        })
        .map_err(helpers::storage_arabic)?;
    let updated = serenity::CreateInteractionResponse::UpdateMessage(
        serenity::CreateInteractionResponseMessage::new().components(vec![
            serenity::CreateActionRow::Buttons(vec![serenity::CreateButton::new(cid::AA_GG)
                .label(format!("❤️ GG للسكواد! ({count})"))
                .style(serenity::ButtonStyle::Success)]),
        ]),
    );
    component
        .create_response(&ctx.http, updated)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

// ─────────────────────────── session scheduler tick ───────────────────────────

/// Reminder + open pass over `scheduled_sessions` (45 s cadence from tasks.rs).
pub async fn sessions_tick(ctx: &serenity::Context, state: &Arc<BotState>) {
    let now = crate::util::now_secs();
    /// One scheduled-session row pending reminder/open.
    type SessionRow = (i64, i64, i64, i64, i64, String, f64, i64, String, String);
    let rows: Vec<SessionRow> = match state.db.with_conn(|c| {
        let mut stmt = c.prepare(
            "SELECT id, guild_id, channel_id, message_id, host_id, game, start_ts, reminded, going_json, maybe_json \
             FROM scheduled_sessions WHERE opened=0 AND start_ts <= ?1",
        )?;
        let rows = stmt
            .query_map(sql_params![now + 620.0], |r| {
                Ok((
                    r.get(0)?,
                    r.get(1)?,
                    r.get(2)?,
                    r.get(3)?,
                    r.get(4)?,
                    r.get(5)?,
                    r.get(6)?,
                    r.get(7)?,
                    r.get(8)?,
                    r.get(9)?,
                ))
            })?
            .filter_map(|r| r.ok())
            .collect();
        Ok(rows)
    }) {
        Ok(rows) => rows,
        Err(e) => {
            tracing::error!("sessions_tick read failed: {e}");
            return;
        }
    };
    for (sid, _gid, ch_id, msg_id, host_id, game, start_ts, reminded, gj, mj) in rows {
        let going = ids_from_json(&gj);
        let maybe = ids_from_json(&mj);
        // 1) 10-minute private reminder to “going” participants (names stay hidden).
        if reminded == 0 && start_ts - now <= 600.0 && start_ts > now - 60.0 {
            let _ = state.db.with_tx(|tx| {
                tx.execute(
                    "UPDATE scheduled_sessions SET reminded=1 WHERE id=?1",
                    sql_params![sid],
                )?;
                Ok(())
            });
            let text = format!(
                "⏰ فاضل 10 دقائق على سهرة **{game}** في <#{ch_id}>. التذكير خاص بك لأنك اخترت «حاضر»؛ أنشئ غرفة الفريق من المدخل المركزي عند الموعد."
            );
            for uid in going.iter().take(RSVP_CAP) {
                dm_temp(ctx, *uid, &text).await;
            }
        }
        // 2) mark opened and close the card at start time.
        if start_ts <= now {
            let _ = state.db.with_tx(|tx| {
                tx.execute(
                    "UPDATE scheduled_sessions SET opened=1 WHERE id=?1",
                    sql_params![sid],
                )?;
                Ok(())
            });
            let body = session_embed_body(
                &game,
                host_id as u64,
                going.len(),
                maybe.len(),
                true,
                &domain::text::discord_ts(start_ts as i64, "F"),
            );
            let edited = serenity::EditMessage::new()
                .embed(session_embed(&body, true))
                .components(Vec::new());
            let _ = serenity::ChannelId::new(ch_id as u64)
                .edit_message(&ctx.http, msg_id as u64, edited)
                .await;
            let entry = format!(
                "🚀 بدأت سهرة **{game}** الآن!\nافتح قناة `{}` وأنشئ غرفة فريق.\nالإعلان: <#{ch_id}>",
                chan::GAME_PLAY
            );
            for uid in going.iter().take(RSVP_CAP) {
                dm_temp(ctx, *uid, &entry).await;
            }
        }
    }
    cleanup_stale_rows(state);
}

/// 14-day cleanup of stale feature rows (M20 parity; salutes/voice_pairs kept).
fn cleanup_stale_rows(state: &Arc<BotState>) {
    let now = crate::util::now_secs();
    let cutoff = now - MARKS_CLEANUP_DAYS as f64 * 86400.0;
    let day_cutoff = (domain::text::now_cairo() - chrono::Duration::days(MARKS_CLEANUP_DAYS))
        .format("%Y-%m-%d")
        .to_string();
    let _ = state.db.with_tx(|tx| {
        tx.execute(
            "DELETE FROM clip_marks WHERE created_at < ?1",
            sql_params![cutoff],
        )?;
        tx.execute(
            "DELETE FROM after_action_reports WHERE created_at < ?1",
            sql_params![cutoff],
        )?;
        tx.execute(
            "DELETE FROM after_action_gg_votes WHERE created_at < ?1",
            sql_params![cutoff],
        )?;
        tx.execute(
            "DELETE FROM scheduled_sessions WHERE opened=1 OR start_ts < ?1",
            sql_params![cutoff],
        )?;
        tx.execute(
            "DELETE FROM daily_quests WHERE day_key < ?1",
            sql_params![day_cutoff],
        )?;
        tx.execute(
            "DELETE FROM gift_daily WHERE day_key < ?1",
            sql_params![day_cutoff],
        )?;
        tx.execute(
            "DELETE FROM wildcard_challenges WHERE created_at < ?1",
            sql_params![cutoff],
        )?;
        Ok(())
    });
}

/// Private best-effort DM deleted after 300 s (F-18 parity).
async fn dm_temp(ctx: &serenity::Context, uid: u64, text: &str) {
    let user = serenity::UserId::new(uid);
    let Ok(dm) = user.create_dm_channel(&ctx.http).await else {
        return;
    };
    let content = domain::text::bidi_fix(text, None);
    let http = ctx.http.clone();
    if let Ok(sent) = dm
        .send_message(
            &http,
            serenity::CreateMessage::new()
                .content(content)
                .allowed_mentions(serenity::CreateAllowedMentions::new()),
        )
        .await
    {
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(300)).await;
            let _ = dm.id.delete_message(&http, sent.id).await;
        });
    }
}

// ─────────────────────────── tests ───────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn salute_eligibility_math() {
        // 15 shared minutes gate + weekly cap + per-target window.
        let shared_minutes = 15i64;
        assert!(shared_minutes >= SALUTE_MIN_MINUTES, "15 min qualifies");
        assert!((shared_minutes - 1) < SALUTE_MIN_MINUTES, "14 min does not");
        assert_eq!(SALUTE_WEEKLY_LIMIT, 3);
        assert_eq!(SALUTE_MONTH_SAME_DAYS, 30);
        assert_eq!(honor_title_for(3), Some("🛡️ السند"));
        assert_eq!(honor_title_for(10), Some("🦅 الصقر"));
        assert_eq!(honor_title_for(25), Some("👑 الضهر"));
        assert_eq!(honor_title_for(4), None);
        assert_eq!(honor_title_for(0), None);
    }

    #[test]
    fn quest_embed_body_matches_python_template() {
        let body = quests_embed_body(true, false, false, false, "");
        assert!(body.contains("## 📋 مهامك اليومية (1/3)"));
        assert!(body.contains("✅ **1. شارك في السيرفر:**"));
        assert!(body.contains("⬜ **2. سهرة مع الإخوة:**"));
        assert!(body.contains("⬜ **3. روح الكلان:**"));
        assert!(body.contains("🎁 **مكافأة الإكمال:** **`+150 XP`**"));
        let done = quests_embed_body(
            true,
            true,
            true,
            true,
            "\n> 🔥 **تذكير هادئ:** ستريكك 5 أيام",
        );
        assert!(done.contains("(3/3)"));
        assert!(done.contains("(✅ تم الاستلام اليوم!)"));
        assert!(done.contains("🔥 **تذكير هادئ:**"));
    }

    #[test]
    fn session_embed_body_shows_counts_without_names() {
        let body = session_embed_body("Valorant", 42, 3, 1, false, "<t:1:F>");
        assert!(body.contains("## 🕘 ميعاد سهرة: Valorant"));
        assert!(body.contains("👑 **المنظّم:** <@42>"));
        assert!(body.contains("🕒 **الميعاد بتوقيتك:** <t:1:F>"));
        assert!(body.contains("✅ **حاضر:** `3` • 🤔 **ربما:** `1`"));
        assert!(body.contains("🔒 أسماء المشاركين لا تظهر"));
        assert!(body.contains("⏳ التذكير خاص بالمشاركين"));
        let closed = session_embed_body("FC", 1, 2, 0, true, "");
        assert!(closed.contains("🟢 بدأت السهرة."));
    }

    #[test]
    fn squad_duration_and_wildcard_need() {
        assert_eq!(duration_text(45), "45 دقيقة");
        assert_eq!(duration_text(75), "1 س 15 د");
        assert_eq!(duration_text(125), "2 س 5 د");
        assert_eq!(wildcard_need(2), 2);
        assert_eq!(wildcard_need(3), 2);
        assert_eq!(wildcard_need(4), 2);
        assert_eq!(wildcard_need(5), 3);
        assert_eq!(wildcard_need(9), 5);
        assert_eq!(wildcard_need(1), 2, "threshold never below 2");
    }

    #[test]
    fn gift_split_follows_store_contract() {
        assert_eq!(gift_split(50), (2, 48));
        assert_eq!(gift_split(100), (5, 95));
        assert_eq!(gift_split(2000), (100, 1900));
        assert_eq!(gift_split(10), (1, 9), "minimum tax of 1");
    }

    #[test]
    fn participant_json_roundtrip_tolerates_garbage() {
        assert_eq!(ids_from_json("[1,2,3]"), vec![1, 2, 3]);
        assert_eq!(ids_from_json("[]"), Vec::<u64>::new());
        assert_eq!(ids_from_json(""), Vec::<u64>::new());
        assert_eq!(ids_from_json("not-json"), Vec::<u64>::new());
        assert_eq!(ids_to_json(&[7, 42]), "[7,42]");
    }

    #[test]
    fn component_ids_are_the_registry_ones() {
        assert_eq!(cid::WHEN_GOING, "when_going");
        assert_eq!(cid::WHEN_MAYBE, "when_maybe");
        assert_eq!(cid::WHEN_CANCEL, "when_cancel");
        assert_eq!(cid::AA_GG, "aa_gg_btn");
        assert_eq!(cids::WC_DONE, "wc_done");
    }

    #[test]
    fn cooldown_records_and_blocks_second_call() {
        let map = Mutex::new(HashMap::new());
        let key = 0xdead_beef;
        assert!(cooldown_ready(&map, key, Duration::from_secs(600)));
        assert!(!cooldown_ready(&map, key, Duration::from_secs(600)));
        assert!(cooldown_ready(&map, key + 1, Duration::from_secs(600)));
    }
}
