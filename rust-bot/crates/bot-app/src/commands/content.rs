//! content domain — `/content_settings` `/content_game` `/content_games`
//! `/content_interest` `/content_preview` `/news_preview` `/content_audit`,
//! plus the publish tick that resolves stale `content_outbox` intents.

// MIGRATION CONTRACT: source of truth `cogs/content.py` (+ the content_outbox
// helper module). Writes go through `guild_content_settings`,
// `guild_content_game_preferences`, `member_content_subscriptions` and
// `content_outbox` (schema: rust-bot/storage/baseline_schema.sql).
// Documented deviation (v1): the source-fetch network layer
// (`safe_source_fetch` / Epic / GamerPower / Steam) is disabled — no new deps —
// so `/content_preview` and `/news_preview` answer with the honest
// "no network in v1" note instead of contacting any source, and `publish_tick`
// only resolves stale `reserved` intents to `unknown` (never re-sends).

use std::sync::Arc;

use poise::serenity_prelude as serenity;
use rusqlite::params as sql_params;
use rusqlite::OptionalExtension;

use crate::error::BotError;
use crate::helpers::{self, PoiseCtx};
use crate::state::BotState;

/// Outbox rows older than this are considered unresolved (15 min parity of
/// the guarded publisher pass cadence).
const STALE_RESERVED_SECS: f64 = 900.0;
/// Audit sample cap (parity of `content_outbox.audit` default).
const AUDIT_LIMIT: i64 = 2000;

// ─────────────────────────── source catalog ───────────────────────────

/// Sources of `/content_settings` (`guild_content_settings._ALLOWED_SOURCES`
/// with the verbatim Arabic choice labels of the Python command).
#[derive(Debug, poise::ChoiceParameter)]
enum SourceChoice {
    #[name = "🎁 عروض Epic المجانية"]
    EpicFree,
    #[name = "🎁 عروض الألعاب — GamerPower"]
    Gamerpower,
    #[name = "🎁 ألعاب Steam المجانية 100%"]
    SteamFree,
    #[name = "🎁 ألعاب GOG المجانية 100%"]
    GogFree,
    #[name = "📰 أخبار CS2 — Steam"]
    SteamnewsCs2,
    #[name = "📰 أخبار PUBG Battlegrounds — Steam"]
    SteamnewsPubg,
    #[name = "📰 أخبار Apex Legends — Steam"]
    SteamnewsApex,
    #[name = "📰 أخبار Overwatch 2 — Steam"]
    SteamnewsOverwatch,
    #[name = "📰 أخبار Call of Duty — Steam"]
    SteamnewsCod,
    #[name = "📰 أخبار GTA V Legacy — Steam"]
    SteamnewsGta,
}

impl SourceChoice {
    /// Wire value (parity of the Python choice values).
    fn value(&self) -> &'static str {
        match self {
            Self::EpicFree => "epic-free",
            Self::Gamerpower => "gamerpower",
            Self::SteamFree => "steam-free",
            Self::GogFree => "gog-free",
            Self::SteamnewsCs2 => "steamnews-cs2",
            Self::SteamnewsPubg => "steamnews-pubg-battlegrounds",
            Self::SteamnewsApex => "steamnews-apex-legends",
            Self::SteamnewsOverwatch => "steamnews-overwatch-2",
            Self::SteamnewsCod => "steamnews-call-of-duty",
            Self::SteamnewsGta => "steamnews-gta-v",
        }
    }
}

/// Actions of `/content_settings` (verbatim labels).
#[derive(Debug, poise::ChoiceParameter)]
enum SettingsAction {
    #[name = "📋 عرض الإعداد"]
    Status,
    #[name = "💾 حفظ قناة والنشر متوقف"]
    SetChannel,
    #[name = "🧹 إزالة الوجهة دون نشر"]
    ClearChannel,
    #[name = "▶️ تفعيل المصدر"]
    Enable,
    #[name = "⏸️ إيقاف المصدر"]
    Disable,
}

impl SettingsAction {
    fn value(&self) -> &'static str {
        match self {
            Self::Status => "status",
            Self::SetChannel => "set_channel",
            Self::ClearChannel => "clear_channel",
            Self::Enable => "enable",
            Self::Disable => "disable",
        }
    }
}

/// Actions of `/content_game` (verbatim labels).
#[derive(Debug, poise::ChoiceParameter)]
enum GameAction {
    #[name = "📋 عرض"]
    Status,
    #[name = "✅ اختيار"]
    Select,
    #[name = "⏸️ إلغاء"]
    Unselect,
}

impl GameAction {
    fn value(&self) -> &'static str {
        match self {
            Self::Status => "status",
            Self::Select => "select",
            Self::Unselect => "unselect",
        }
    }
}

/// Actions of `/content_interest` (verbatim labels).
#[derive(Debug, poise::ChoiceParameter)]
enum InterestAction {
    #[name = "📋 عرض اشتراكاتي"]
    Status,
    #[name = "🔔 اشتراك لعبة"]
    Subscribe,
    #[name = "⏸️ إلغاء لعبة"]
    Unsubscribe,
    #[name = "🧹 إلغاء كل الاشتراكات"]
    UnsubscribeAll,
}

impl InterestAction {
    fn value(&self) -> &'static str {
        match self {
            Self::Status => "status",
            Self::Subscribe => "subscribe",
            Self::Unsubscribe => "unsubscribe",
            Self::UnsubscribeAll => "unsubscribe_all",
        }
    }
}

/// Member news-game choices (`safe_source_fetch.supported_news_games()`, the
/// set also enforced by the `member_content_subscriptions` CHECK constraint).
#[derive(Debug, poise::ChoiceParameter)]
enum NewsGame {
    #[name = "Counter-Strike 2"]
    Cs2,
    #[name = "PUBG Battlegrounds"]
    Pubg,
    #[name = "Apex Legends"]
    Apex,
    #[name = "Overwatch 2"]
    Overwatch,
    #[name = "Call of Duty"]
    Cod,
    #[name = "GTA V Legacy"]
    Gta,
}

impl NewsGame {
    fn value(&self) -> &'static str {
        match self {
            Self::Cs2 => "cs2",
            Self::Pubg => "pubg-battlegrounds",
            Self::Apex => "apex-legends",
            Self::Overwatch => "overwatch-2",
            Self::Cod => "call-of-duty",
            Self::Gta => "gta-v",
        }
    }
}

// ─────────────────────────── storage helpers ───────────────────────────

/// Reads `(channel_id, enabled)` for one source (`guild_content_settings.read`).
fn read_source_setting(
    state: &Arc<BotState>,
    gid: u64,
    source: &str,
) -> Result<(Option<i64>, i64), BotError> {
    state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT channel_id, enabled FROM guild_content_settings WHERE guild_id=?1 AND source=?2",
                sql_params![gid as i64, source],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?
            .unwrap_or((None, 0)))
        })
        .map_err(helpers::storage_arabic)
}

/// Writes the destination and disables publishing (`configure_disabled`).
fn configure_disabled(
    state: &Arc<BotState>,
    gid: u64,
    source: &str,
    channel_id: Option<u64>,
) -> Result<(), BotError> {
    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "INSERT INTO guild_content_settings (guild_id, source, channel_id, enabled, updated_at) \
                 VALUES (?1, ?2, ?3, 0, ?4) \
                 ON CONFLICT(guild_id, source) DO UPDATE SET \
                 channel_id=excluded.channel_id, enabled=0, updated_at=excluded.updated_at",
                sql_params![
                    gid as i64,
                    source,
                    channel_id.map(|v| v as i64),
                    crate::util::now_secs()
                ],
            )?;
            Ok(())
        })
        .map_err(helpers::storage_arabic)
}

/// Flips the enabled flag for a configured source (`set_enabled`).
fn set_enabled(
    state: &Arc<BotState>,
    gid: u64,
    source: &str,
    channel_id: Option<i64>,
    enabled: bool,
) -> Result<(), BotError> {
    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "INSERT INTO guild_content_settings (guild_id, source, channel_id, enabled, updated_at) \
                 VALUES (?1, ?2, ?3, ?4, ?5) \
                 ON CONFLICT(guild_id, source) DO UPDATE SET \
                 channel_id=excluded.channel_id, enabled=excluded.enabled, updated_at=excluded.updated_at",
                sql_params![
                    gid as i64,
                    source,
                    channel_id,
                    i64::from(enabled),
                    crate::util::now_secs()
                ],
            )?;
            Ok(())
        })
        .map_err(helpers::storage_arabic)
}

/// Reads the game preference (`content_game_preferences.read`).
fn read_game_pref(state: &Arc<BotState>, gid: u64, game: &str) -> Result<bool, BotError> {
    state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT selected FROM guild_content_game_preferences WHERE guild_id=?1 AND game_id=?2",
                sql_params![gid as i64, game],
                |r| r.get::<_, i64>(0),
            )
            .optional()?
            .unwrap_or(0)
            == 1)
        })
        .map_err(helpers::storage_arabic)
}

/// Writes the game preference (`content_game_preferences.configure`).
fn configure_game(
    state: &Arc<BotState>,
    gid: u64,
    game: &str,
    selected: bool,
) -> Result<(), BotError> {
    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "INSERT INTO guild_content_game_preferences (guild_id, game_id, selected, updated_at) \
                 VALUES (?1, ?2, ?3, ?4) \
                 ON CONFLICT(guild_id, game_id) DO UPDATE SET \
                 selected=excluded.selected, updated_at=excluded.updated_at",
                sql_params![gid as i64, game, i64::from(selected), crate::util::now_secs()],
            )?;
            Ok(())
        })
        .map_err(helpers::storage_arabic)
}

/// Lists selected games (`content_game_preferences.list_selected`).
fn list_selected_games(state: &Arc<BotState>, gid: u64) -> Result<Vec<String>, BotError> {
    state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT game_id FROM guild_content_game_preferences \
                 WHERE guild_id=?1 AND selected=1 ORDER BY game_id",
            )?;
            let rows = stmt
                .query_map(sql_params![gid as i64], |r| r.get::<_, String>(0))?
                .filter_map(|r| r.ok())
                .collect();
            Ok(rows)
        })
        .map_err(helpers::storage_arabic)
}

// ─────────────────────────── slash commands ───────────────────────────

/// ⚙️ إعداد وجهة المحتوى وتفعيل المصدر للسيرفر
#[poise::command(slash_command, guild_only)]
async fn content_settings(
    ctx: PoiseCtx<'_>,
    #[description = "عرض أو تعيين أو تفعيل أو إيقاف المصدر"] action: SettingsAction,
    #[description = "قناة نصية من نفس السيرفر"] channel: Option<serenity::ChannelId>,
    #[description = "مصدر المحتوى"] source: SourceChoice,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::require_level(&ctx, &state, 4).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let action_v = action.value();
    let source_v = source.value();
    if action_v == "set_channel" {
        let Some(ch) = channel else {
            return Err(BotError::arabic("❌ اختر قناة نصية متاحة من السيرفر."));
        };
        let is_guild_text = ctx
            .cache()
            .guild(guild_id)
            .and_then(|g| {
                g.channels
                    .get(&ch)
                    .map(|c| c.kind == serenity::ChannelType::Text)
            })
            .unwrap_or(false);
        if !is_guild_text {
            return Err(BotError::arabic("❌ اختر قناة نصية متاحة من السيرفر."));
        }
    }
    helpers::defer_ephemeral(&ctx).await?;
    match action_v {
        "set_channel" => configure_disabled(&state, gid, source_v, channel.map(|c| c.get()))?,
        "clear_channel" => configure_disabled(&state, gid, source_v, None)?,
        "enable" | "disable" => {
            let (channel_id, _) = read_source_setting(&state, gid, source_v)?;
            if channel_id.is_none() {
                helpers::reply_text(&ctx, "⚠️ الوجهة غير متاحة أو الصلاحيات ناقصة.").await?;
                return Ok(());
            }
            set_enabled(&state, gid, source_v, channel_id, action_v == "enable")?;
        }
        _ => {}
    }
    let (channel_id, enabled) = read_source_setting(&state, gid, source_v)?;
    let destination = channel_id
        .map(|c| format!("<#{c}>"))
        .unwrap_or_else(|| "غير محددة".to_string());
    let note = if enabled == 1 {
        "مفعّل"
    } else {
        "متوقف"
    };
    let action_note = match action_v {
        "status" => "عرض الإعداد الحالي دون أي تغيير",
        "set_channel" => "تم حفظ القناة والنشر متوقف",
        "clear_channel" => "تم إزالة الوجهة دون تغيير حالة التفعيل",
        "enable" => "تم تفعيل النشر لهذا المصدر",
        _ => "تم إيقاف النشر لهذا المصدر",
    };
    helpers::reply_text(
        &ctx,
        format!(
            "⚙️ المصدر: {source_v} • القناة: {destination}\n{action_note}.\nالنشر الجديد: {note}؛ المفتاح العام: {}.",
            if content_autopublish_enabled() { "مفعّل" } else { "متوقف" }
        ),
    )
    .await?;
    Ok(())
}

/// Process-level opt-in flag (`config.CONTENT_AUTOPUBLISH_ENABLED`).
fn content_autopublish_enabled() -> bool {
    std::env::var("CONTENT_AUTOPUBLISH_ENABLED")
        .map(|v| v == "1")
        .unwrap_or(false)
}

/// ⚙️ تفضيل لعبة للسيرفر دون تشغيل النشر
#[poise::command(slash_command, guild_only)]
async fn content_game(
    ctx: PoiseCtx<'_>,
    #[description = "معرف ثابت مثل valorant أو cs2"] game: String,
    #[description = "عرض أو اختيار أو إلغاء اختيار اللعبة"] action: GameAction,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::require_level(&ctx, &state, 4).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let game_v = game.trim().to_lowercase();
    if !domain::catalog::KNOWN_GAMES
        .iter()
        .any(|(id, _, _, _)| *id == game_v)
    {
        return Err(BotError::arabic(
            "❌ استخدم معرف لعبة معروف مثل valorant أو cs2.",
        ));
    }
    helpers::defer_ephemeral(&ctx).await?;
    let action_v = action.value();
    if action_v != "status" {
        configure_game(&state, gid, &game_v, action_v == "select")?;
    }
    let selected = read_game_pref(&state, gid, &game_v)?;
    helpers::reply_text(
        &ctx,
        format!(
            "🎮 `{game_v}`: {}.\nاختيار اللعبة وحده ولا يفعّل النشر.",
            if selected {
                "مختارة"
            } else {
                "غير مختارة"
            }
        ),
    )
    .await?;
    Ok(())
}

/// 📋 عرض ألعاب المحتوى المختارة للسيرفر
#[poise::command(slash_command, guild_only)]
async fn content_games(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::require_level(&ctx, &state, 4).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let games = list_selected_games(&state, gid)?;
    let listing = if games.is_empty() {
        "لا توجد ألعاب مختارة".to_string()
    } else {
        games
            .iter()
            .map(|g| format!("`{g}`"))
            .collect::<Vec<_>>()
            .join(", ")
    };
    helpers::reply_text(
        &ctx,
        format!("🎮 الألعاب المختارة: {listing}\nلا يُفعّل ذلك النشر وحده."),
    )
    .await?;
    Ok(())
}

/// 🔔 اشترك أو ألغِ رسائل أخبار وعروض اللعبة على الخاص
#[poise::command(slash_command, guild_only)]
async fn content_interest(
    ctx: PoiseCtx<'_>,
    #[description = "عرض أو إدارة اشتراكاتك الخاصة"] action: InterestAction,
    #[description = "لعبة تدعمها مصادر Steam"] game: Option<NewsGame>,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::verified_member(&ctx, &state).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let uid = ctx.author().id.get();
    let action_v = action.value();
    let game_v = game.as_ref().map(|g| g.value());
    if matches!(action_v, "subscribe" | "unsubscribe") && game_v.is_none() {
        return Err(BotError::arabic("❌ اختر لعبة مدعومة أو إجراءً صحيحًا."));
    }
    helpers::defer_ephemeral(&ctx).await?;
    let result = match (action_v, game_v) {
        ("subscribe", Some(game)) => {
            let inserted = subscribe_member(&state, gid, uid, game)?;
            format!(
                "✅ {} في `{game}`.",
                if inserted {
                    "تم الاشتراك"
                } else {
                    "أنت مشترك بالفعل"
                }
            )
        }
        ("unsubscribe", Some(game)) => {
            let removed = unsubscribe_member(&state, gid, uid, game)?;
            format!(
                "{} للعبة `{game}`.",
                if removed {
                    "✅ أُلغي الاشتراك"
                } else {
                    "لم يكن هناك اشتراك"
                }
            )
        }
        ("unsubscribe_all", _) => {
            let removed = unsubscribe_all(&state, gid, uid)?;
            format!("✅ أُلغي {removed} اشتراك/اشتراكات خاصة بك.")
        }
        _ => {
            let games = list_member_games(&state, gid, uid)?;
            let listing = if games.is_empty() {
                "لا توجد اشتراكات".to_string()
            } else {
                games
                    .iter()
                    .map(|g| format!("`{g}`"))
                    .collect::<Vec<_>>()
                    .join(", ")
            };
            format!("📋 اشتراكاتك الخاصة: {listing}.")
        }
    };
    let member_notifications = std::env::var("MEMBER_CONTENT_NOTIFICATIONS_ENABLED")
        .map(|v| v == "1")
        .unwrap_or(false);
    let note = if member_notifications {
        "تعمل الرسائل فقط للألعاب التي اشتركت فيها بنفسك."
    } else {
        "التنبيهات الخاصة متوقفة حاليًا؛ اشتراكك محفوظ ولا تصلك رسائل حتى تفعيلها من الإدارة."
    };
    helpers::reply_text(
        &ctx,
        format!(
            "{result}\n{note}\nالمصادر المدعومة: أخبار Steam وعروض Steam المطابقة لمعرّف اللعبة فقط. للعروض الأخرى لا يوجد ربط موثوق بعد."
        ),
    )
    .await?;
    Ok(())
}

/// Subscribe (idempotent) — returns true when a new row was inserted.
fn subscribe_member(
    state: &Arc<BotState>,
    gid: u64,
    uid: u64,
    game: &str,
) -> Result<bool, BotError> {
    state
        .db
        .with_tx(|tx| {
            let changed = tx.execute(
                "INSERT OR IGNORE INTO member_content_subscriptions (guild_id, user_id, game_id, subscribed_at) \
                 VALUES (?1, ?2, ?3, ?4)",
                sql_params![gid as i64, uid as i64, game, crate::util::now_secs()],
            )?;
            Ok(changed > 0)
        })
        .map_err(helpers::storage_arabic)
}

/// Unsubscribe — returns true when a row was removed.
fn unsubscribe_member(
    state: &Arc<BotState>,
    gid: u64,
    uid: u64,
    game: &str,
) -> Result<bool, BotError> {
    state
        .db
        .with_tx(|tx| {
            let changed = tx.execute(
                "DELETE FROM member_content_subscriptions WHERE guild_id=?1 AND user_id=?2 AND game_id=?3",
                sql_params![gid as i64, uid as i64, game],
            )?;
            Ok(changed > 0)
        })
        .map_err(helpers::storage_arabic)
}

/// Unsubscribe from every game — returns the number of removed rows.
fn unsubscribe_all(state: &Arc<BotState>, gid: u64, uid: u64) -> Result<i64, BotError> {
    state
        .db
        .with_tx(|tx| {
            let changed = tx.execute(
                "DELETE FROM member_content_subscriptions WHERE guild_id=?1 AND user_id=?2",
                sql_params![gid as i64, uid as i64],
            )?;
            Ok(changed as i64)
        })
        .map_err(helpers::storage_arabic)
}

/// Lists the member's subscribed games.
fn list_member_games(state: &Arc<BotState>, gid: u64, uid: u64) -> Result<Vec<String>, BotError> {
    state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT game_id FROM member_content_subscriptions \
                 WHERE guild_id=?1 AND user_id=?2 ORDER BY game_id",
            )?;
            let rows = stmt
                .query_map(sql_params![gid as i64, uid as i64], |r| {
                    r.get::<_, String>(0)
                })?
                .filter_map(|r| r.ok())
                .collect();
            Ok(rows)
        })
        .map_err(helpers::storage_arabic)
}

/// 🔎 فحص مبدئي للعروض بدون نشر أو تخزين
#[poise::command(slash_command, guild_only)]
async fn content_preview(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::require_level(&ctx, &state, 4).await?;
    helpers::defer_ephemeral(&ctx).await?;
    // Honest v1 note: the source-fetch network layer is disabled in this port.
    helpers::reply_text(
        &ctx,
        "🔎 الفحص المباشر للمصادر يحتاج طبقة شبكة غير مفعّلة في هذا الإصدار — لم نتصل بأي مصدر ولم ننشر أو نخزّن شيئًا.",
    )
    .await?;
    Ok(())
}

/// 🔎 معاينة أخبار لعبة مدعومة من Steam بدون نشر
#[poise::command(slash_command, guild_only)]
async fn news_preview(
    ctx: PoiseCtx<'_>,
    #[description = "معرّف لعبة مدعومة مثل cs2 أو apex-legends"] game: NewsGame,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::require_level(&ctx, &state, 4).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let game_v = game.value();
    // Every source requires the explicit server selection before any contact.
    let selected = match read_game_pref(&state, gid, game_v) {
        Ok(v) => v,
        Err(_) => {
            helpers::reply_text(&ctx, "⚠️ تعذّر فحص التفضيل؛ لم نتصل بالمصدر.").await?;
            return Ok(());
        }
    };
    if !selected {
        helpers::reply_text(&ctx, "⏸️ اللعبة غير مختارة للسيرفر؛ لم نتصل بالمصدر.").await?;
        return Ok(());
    }
    helpers::defer_ephemeral(&ctx).await?;
    helpers::reply_text(
        &ctx,
        "📰 فحص الأخبار المباشر يحتاج طبقة شبكة غير مفعّلة في هذا الإصدار — لم نتصل بالمصدر ولم ننشر شيئًا.",
    )
    .await?;
    Ok(())
}

/// Outbox audit counts (`content_outbox.audit` semantics, read-only).
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct OutboxCounts {
    pub reserved: usize,
    pub unknown: usize,
    pub sent: usize,
    pub invalid: usize,
    pub shared_message: i64,
    pub truncated: bool,
}

/// Computes the audit counts over a bounded snapshot of outbox rows.
pub fn outbox_audit_counts(rows: &[(String, Option<i64>, String, Option<i64>)]) -> OutboxCounts {
    let mut c = OutboxCounts::default();
    let mut message_refs: std::collections::HashMap<i64, usize> = std::collections::HashMap::new();
    for (state, message_id, _source, channel_id) in rows {
        // validity: channel positive; state known; message id must match the
        // state exactly (sent ⇒ present, reserved/unknown ⇒ absent).
        let valid_channel = channel_id.map(|v| v > 0).unwrap_or(false);
        let state_ok = matches!(state.as_str(), "reserved" | "unknown" | "sent");
        let message_ok = match state.as_str() {
            "sent" => message_id.map(|m| m > 0).unwrap_or(false),
            _ => message_id.is_none(),
        };
        if !valid_channel || !state_ok || !message_ok {
            c.invalid += 1;
            continue;
        }
        match state.as_str() {
            "reserved" => c.reserved += 1,
            "unknown" => c.unknown += 1,
            _ => {
                c.sent += 1;
                if let Some(m) = message_id {
                    *message_refs.entry(m.to_owned()).or_default() += 1;
                }
            }
        }
    }
    c.shared_message = message_refs
        .values()
        .filter(|n| **n > 1)
        .map(|n| n - 1)
        .sum::<usize>() as i64;
    c.truncated = rows.len() >= AUDIT_LIMIT as usize;
    c
}

/// 🔎 معاينة سجل نشر المحتوى دون إعادة إرسال
#[poise::command(slash_command, guild_only)]
async fn content_audit(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::require_level(&ctx, &state, 4).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let rows: Vec<(String, Option<i64>, String, Option<i64>)> = state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT state, message_id, source, channel_id FROM content_outbox \
                 WHERE guild_id=?1 ORDER BY source, external_id LIMIT ?2",
            )?;
            let rows = stmt
                .query_map(sql_params![gid as i64, AUDIT_LIMIT], |r| {
                    Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))
                })?
                .filter_map(|r| r.ok())
                .collect();
            Ok(rows)
        })
        .map_err(helpers::storage_arabic)?;
    let counts = outbox_audit_counts(&rows);
    helpers::reply_text(
        &ctx,
        format!(
            "📋 **معاينة سجل المحتوى فقط**\n\
             حجز معلّق: {reserved}، نتيجة مجهولة: {unknown}، مراجع إرسال مسجلة: {sent}.\n\
             سجلات غير صالحة: {invalid}، مراجع رسائل مكررة: {shared}.\n\
             {trunc}لا نتحقق من Discord؛ المعلّق والمجهول يحتاجان مراجعة ولا يعنيان إعادة الإرسال.",
            reserved = counts.reserved,
            unknown = counts.unknown,
            sent = counts.sent,
            invalid = counts.invalid,
            shared = counts.shared_message,
            trunc = if counts.truncated {
                "⚠️ العينة مقطوعة؛ الأعداد غير شاملة. "
            } else {
                ""
            },
        ),
    )
    .await?;
    Ok(())
}

/// Registered slash commands of this domain.
pub fn commands() -> Vec<poise::Command<Arc<BotState>, BotError>> {
    vec![
        content_settings(),
        content_game(),
        content_games(),
        content_interest(),
        content_preview(),
        news_preview(),
        content_audit(),
    ]
}

// ─────────────────────────── hooks ───────────────────────────

// RUST-PARITY-NOTE: component dispatch hook reserved for the content cog
// migration (suggestion/news panels live in community.rs for now).
#[allow(dead_code)]
pub async fn on_component(
    _ctx: &serenity::all::Context,
    _state: &Arc<crate::state::BotState>,
    _component: &serenity::all::ComponentInteraction,
) -> Result<bool, BotError> {
    Ok(false)
}

/// Publish tick — the guarded publisher's safe v1 subset: stale `reserved`
/// intents are resolved to `unknown` so they are never blindly re-sent.
pub async fn publish_tick(ctx: &serenity::all::Context, state: &Arc<BotState>) {
    if !content_autopublish_enabled() {
        return;
    }
    let now = crate::util::now_secs();
    let stale = state
        .db
        .with_tx(|tx| {
            let changed = tx.execute(
                "UPDATE content_outbox SET state='unknown', updated_at=?1 \
                 WHERE state='reserved' AND updated_at <= ?2",
                sql_params![now, now - STALE_RESERVED_SECS],
            )?;
            Ok(changed)
        })
        .unwrap_or(0);
    if stale > 0 {
        tracing::warn!(
            "publish_tick: network layer disabled in v1 — {stale} stale reserved content intent(s) \
             resolved to 'unknown' for manual review (never re-sent)"
        );
    } else {
        tracing::info!(
            "publish_tick: network layer disabled in v1 — no source fetches; outbox unchanged"
        );
    }
    let _ = ctx;
    let _ = state;
}

// ─────────────────────────── tests ───────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn outbox_counts_match_audit_semantics() {
        // (state, message_id, source, channel_id)
        let rows = vec![
            (
                "sent".to_string(),
                Some(10),
                "gamerpower".to_string(),
                Some(100),
            ),
            (
                "sent".to_string(),
                Some(10),
                "gamerpower".to_string(),
                Some(100),
            ), // duplicate ref
            (
                "reserved".to_string(),
                None,
                "epic-free".to_string(),
                Some(101),
            ),
            (
                "unknown".to_string(),
                None,
                "epic-free".to_string(),
                Some(101),
            ),
            ("sent".to_string(), None, "epic-free".to_string(), Some(102)), // invalid: sent w/o id
            (
                "reserved".to_string(),
                Some(9),
                "steam-free".to_string(),
                Some(103),
            ), // invalid: reserved w/ id
            (
                "weird".to_string(),
                None,
                "steam-free".to_string(),
                Some(104),
            ), // invalid: state
            (
                "sent".to_string(),
                Some(11),
                "steamnews-cs2".to_string(),
                Some(0),
            ), // invalid: channel
        ];
        let c = outbox_audit_counts(&rows);
        assert_eq!(c.reserved, 1);
        assert_eq!(c.unknown, 1);
        assert_eq!(c.sent, 2, "both message-10 rows are valid sent refs");
        assert_eq!(c.invalid, 4);
        assert_eq!(
            c.shared_message, 1,
            "two rows share message 10 → one excess ref"
        );
        assert!(!c.truncated);
    }

    #[test]
    fn outbox_counts_empty_snapshot() {
        let c = outbox_audit_counts(&[]);
        assert_eq!(c, OutboxCounts::default());
        assert!(!c.truncated);
    }

    #[test]
    fn outbox_counts_truncated_at_limit() {
        let rows: Vec<(String, Option<i64>, String, Option<i64>)> = (0..AUDIT_LIMIT)
            .map(|i| ("reserved".to_string(), None, format!("src{i}"), Some(i + 1)))
            .collect();
        let c = outbox_audit_counts(&rows);
        assert!(c.truncated);
        assert_eq!(c.reserved, AUDIT_LIMIT as usize);
    }

    #[test]
    fn choice_values_match_python_contract() {
        assert_eq!(SourceChoice::EpicFree.value(), "epic-free");
        assert_eq!(
            SourceChoice::SteamnewsPubg.value(),
            "steamnews-pubg-battlegrounds"
        );
        assert_eq!(SourceChoice::SteamnewsGta.value(), "steamnews-gta-v");
        assert_eq!(SettingsAction::SetChannel.value(), "set_channel");
        assert_eq!(SettingsAction::ClearChannel.value(), "clear_channel");
        assert_eq!(GameAction::Unselect.value(), "unselect");
        assert_eq!(InterestAction::UnsubscribeAll.value(), "unsubscribe_all");
        assert_eq!(NewsGame::Pubg.value(), "pubg-battlegrounds");
        assert_eq!(NewsGame::Gta.value(), "gta-v");
    }

    #[test]
    fn news_games_match_subscription_check_constraint() {
        // The schema CHECK set of member_content_subscriptions.
        let allowed = [
            "cs2",
            "pubg-battlegrounds",
            "apex-legends",
            "overwatch-2",
            "call-of-duty",
            "gta-v",
        ];
        for game in [
            NewsGame::Cs2,
            NewsGame::Pubg,
            NewsGame::Apex,
            NewsGame::Overwatch,
            NewsGame::Cod,
            NewsGame::Gta,
        ] {
            assert!(
                allowed.contains(&game.value()),
                "{} not in CHECK set",
                game.value()
            );
        }
    }
}
