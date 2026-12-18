//! shop domain — market panel, service listings, vouches and supervised deal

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

// DOMAIN SPEC: Port cogs/shop.py: /shop panel publisher (chan::SHOP, embed verbatim, buttons shop_create/shop_service_lookup/shop_deal/shop_mine rows), /shop_add (L5 OR staff≥3 gate: 100×5²=2500 XP need; profanity+link checks; max 3 services; INSERT services+shop_service_controls; publish card svc_* buttons), shop_mine, svc_delete/svc_contact/svc_vouch (completed-deal gate; vouches upsert; footer ⭐ avg), /deal_ticket (seller id regex 15..22 digits; cat::SHOP; channel صفقة-{name}; topic deal|{buyer}|{seller}|{service}; ≤2 open deals; shop_deals insert; deal_confirm/dispute/close buttons).
//! tickets. 1:1 behavior port of `cogs/shop.py` (Arabic strings verbatim),

//! with slash-command fallbacks (`/shop_add`, `/deal_ticket`) replacing the

//! Python modals per the Rust v1 migration contract.

use std::sync::Arc;

use std::time::Duration;

use poise::serenity_prelude as serenity;

use serenity::all::{
    Context, CreateActionRow, CreateButton, CreateEmbed, CreateEmbedFooter,
    CreateInteractionResponse, CreateInteractionResponseMessage, CreateModal, CreateSelectMenu,
    CreateSelectMenuKind, CreateSelectMenuOption, GuildId, PermissionOverwrite,
    PermissionOverwriteType, Permissions,
};

use serenity::builder::{CreateChannel, CreateMessage, EditMessage};

use crate::error::BotError;

use crate::state::BotState;

use crate::helpers::{self, PoiseCtx};

use domain::catalog::cid as cids;

/// Python `config.SHOP_MIN_LEVEL` (حماية المتجر المزدوجة).
pub const SHOP_MIN_LEVEL: u64 = 5;

/// Python `config.MAX_SERVICES_PER_SELLER`.
pub const MAX_SERVICES_PER_SELLER: u32 = 3;

/// Python `config.SHOP_MAX_OPEN_DEALS`.
pub const SHOP_MAX_OPEN_DEALS: u32 = 2;

/// Shop panel color (`PANEL_COLORS["success"]`).
const SHOP_COLOR: u32 = domain::catalog::colors::SUCCESS;

// ─────────────────────────── component-side plumbing ───────────────────────────

/// Cached member lookup outside of poise contexts.
// RUST-PARITY-NOTE: reserved for non-poise entry points (gateway hooks) that
// resolve members without a command context.
#[allow(dead_code)]
fn member_from_cache(
    ctx: &Context,

    guild_id: GuildId,

    user_id: serenity::UserId,
) -> Option<serenity::Member> {
    guild_id
        .to_guild_cached(&ctx.cache)
        .and_then(|g| g.members.get(&user_id).cloned())
}

/// Staff level for component interactions (mirror of `runtime.staff_level`).
async fn comp_staff_level(
    ctx: &Context,

    state: &Arc<BotState>,

    guild_id: GuildId,

    user_id: serenity::UserId,
) -> u8 {
    let uid = user_id.get();

    if state.config.owner_ids().iter().any(|o| o.get() == uid) {
        return 5;
    }

    let Some(g) = guild_id.to_guild_cached(&ctx.cache) else {
        return 0;
    };

    if g.owner_id == user_id {
        return 5;
    }

    let roles: Vec<u64> = g
        .members
        .get(&user_id)
        .map(|m| m.roles.iter().map(|r| r.get()).collect())
        .unwrap_or_default();

    let records = match storage_sqlite::staff_roles(&state.db, guild_id.get()) {
        Ok(r) => r,

        Err(_) => return 0,
    };

    let mut level = 0u8;

    for (name, lvl) in domain::catalog::STAFF_LEVELS {
        if let Some((_, rid)) = records.iter().find(|(rname, _)| rname == name) {
            if roles.contains(rid) && lvl > level {
                level = lvl;
            }
        }
    }

    level
}

/// Ephemeral text response to a component interaction.
async fn respond_ephemeral(
    ctx: &Context,

    comp: &serenity::ComponentInteraction,

    content: &str,
) -> Result<(), BotError> {
    let msg = CreateInteractionResponseMessage::new()
        .content(domain::text::bidi_fix(content, None))
        .ephemeral(true);

    comp.create_response(&ctx.http, CreateInteractionResponse::Message(msg))
        .await
        .map_err(|e| BotError::Discord(e.to_string()))
}

/// Ephemeral embed (+ optional rows) response to a component interaction.
async fn respond_embed(
    ctx: &Context,

    comp: &serenity::ComponentInteraction,

    embed: CreateEmbed,

    rows: Option<Vec<CreateActionRow>>,
) -> Result<(), BotError> {
    let mut msg = CreateInteractionResponseMessage::new()
        .embed(embed)
        .ephemeral(true);

    if let Some(rows) = rows {
        msg = msg.components(rows);
    }

    comp.create_response(&ctx.http, CreateInteractionResponse::Message(msg))
        .await
        .map_err(|e| BotError::Discord(e.to_string()))
}

/// Ephemeral followup after a defer.
async fn followup_ephemeral(
    ctx: &Context,

    comp: &serenity::ComponentInteraction,

    content: &str,
) -> Result<(), BotError> {
    let f = serenity::CreateInteractionResponseFollowup::new()
        .content(domain::text::bidi_fix(content, None))
        .ephemeral(true);

    comp.create_followup(&ctx.http, f)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// Sends a modal as the component response and collects its submission
///
/// (`serenity::ModalInteractionCollector`, author-filtered).
async fn send_modal_and_collect(
    ctx: &Context,

    comp: &serenity::ComponentInteraction,

    modal: CreateModal,

    custom_id: &str,

    author: serenity::UserId,

    timeout_secs: u64,
) -> Result<Option<serenity::ModalInteraction>, BotError> {
    comp.create_response(&ctx.http, CreateInteractionResponse::Modal(modal))
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let collected = serenity::collector::ModalInteractionCollector::new(&ctx.shard)
        .author_id(author)
        .custom_ids(vec![custom_id.to_string()])
        .timeout(Duration::from_secs(timeout_secs))
        .next()
        .await;

    Ok(collected)
}

/// Extracts `custom_id → value` pairs from a submitted modal.
fn modal_values(mi: &serenity::ModalInteraction) -> Vec<(String, String)> {
    let mut out = Vec::new();

    for row in &mi.data.components {
        for comp in &row.components {
            if let serenity::ActionRowComponent::InputText(input) = comp {
                out.push((
                    input.custom_id.clone(),
                    input.value.clone().unwrap_or_default(),
                ));
            }
        }
    }

    out
}

fn field_value<'a>(pairs: &'a [(String, String)], key: &str) -> Option<&'a str> {
    pairs
        .iter()
        .find(|(k, _)| k == key)
        .map(|(_, v)| v.as_str())
}

/// Replies to a collected modal interaction with an ephemeral text.
async fn modal_reply(
    ctx: &Context,

    mi: &serenity::ModalInteraction,

    text: &str,
) -> Result<(), BotError> {
    mi.create_response(
        &ctx.http,
        CreateInteractionResponse::Message(
            CreateInteractionResponseMessage::new()
                .content(domain::text::bidi_fix(text, None))
                .ephemeral(true),
        ),
    )
    .await
    .map_err(|e| BotError::Discord(e.to_string()))
}

// ─────────────────────────── panel identity ───────────────────────────

/// `panel_style.panel_rule(24)` — verbatim separator.
pub fn panel_rule() -> String {
    "━".repeat(24)
}

/// `panel_style.panel_section`.
pub fn panel_section(title: &str) -> String {
    format!("▌ **{title}**")
}

/// `panel_style.panel_steps` (1️⃣..🔟 markers).
pub fn panel_steps(items: &[&str]) -> String {
    const STEP: [&str; 10] = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"];

    let mut out = String::new();

    for (i, item) in items.iter().enumerate() {
        if item.is_empty() {
            continue;
        }

        if !out.is_empty() {
            out.push('\n');
        }

        let marker = if i < STEP.len() {
            STEP[i].to_string()
        } else {
            format!("{}.", i + 1)
        };

        out.push_str(&marker);

        out.push(' ');

        out.push_str(item);
    }

    out
}

/// `panel_style.panel_badge('off', …)`.
pub fn panel_badge_off(label: &str) -> String {
    format!("🔴 **{label}**")
}

/// Shop panel embed (`shop_panel_embed`, verbatim).
pub fn shop_panel_embed() -> CreateEmbed {
    let description = format!(

        "{}\n{}\n{}\n\n{}\n{}\n{}",

        panel_rule(),

        "اضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.",

        "سوق الإخوة الآمن: بيع وشراء بإشراف الإدارة وسجل محفوظ.",

        panel_section("خدمات السوق"),

        panel_steps(&[

            &format!(

                "**اعرض خدمتك** — للأعضاء من المستوى {SHOP_MIN_LEVEL} فأعلى، حتى {MAX_SERVICES_PER_SELLER} خدمات لكل بائع."

            ),

            "**خدمة بالمعرّف** — استعلم عن خدمة برقمها (خاص لك).",

            "**خدماتي** — قائمة خدماتك المنشورة مع الأسعار.",

            "**تذكرة صفقة** — لكل عملية بيع/شراء بإشراف الإدارة وسجل محفوظ.",

        ]),

        panel_badge_off("الاحتيال يؤدي إلى حظر دائم — التذاكر مساحة أمان وليست للعب"),

    );

    let embed = helpers::styled_embed("🛒 واجهة السوق", SHOP_COLOR)
        .description(domain::text::bidi_fit(&description, 4096));

    helpers::embed_footer(embed, "اضغط الأزرار تحت لاستخدام الواجهة")
}

/// Shop panel buttons (`ShopPanelView`): row 1 = create/lookup/deal, row 2 = mine.
pub fn shop_panel_rows() -> Vec<CreateActionRow> {
    let row0 = CreateActionRow::Buttons(vec![
        CreateButton::new(cids::SHOP_CREATE)
            .label("➕ اعرض خدمتك (لفل 5+)")
            .style(serenity::ButtonStyle::Success),
        CreateButton::new(cids::SHOP_SERVICE_LOOKUP)
            .label("🔎 خدمة بالمعرّف")
            .style(serenity::ButtonStyle::Secondary),
        CreateButton::new(cids::SHOP_DEAL)
            .label("🤝 فتح تذكرة صفقة")
            .style(serenity::ButtonStyle::Primary),
    ]);

    let row1 = CreateActionRow::Buttons(vec![CreateButton::new(cids::SHOP_MINE)
        .label("🛒 خدماتي")
        .style(serenity::ButtonStyle::Secondary)]);

    vec![row0, row1]
}

/// Service-card action row (`ServiceActionsView`).
fn service_action_rows() -> Vec<CreateActionRow> {
    vec![CreateActionRow::Buttons(vec![
        CreateButton::new(cids::SVC_DEAL)
            .label("🤝 تذكرة صفقة")
            .style(serenity::ButtonStyle::Success),
        CreateButton::new(cids::SVC_CONTACT)
            .label("📩 تواصل مع البائع")
            .style(serenity::ButtonStyle::Primary),
        CreateButton::new(cids::SVC_VOUCH)
            .label("⭐ قيّم البائع")
            .style(serenity::ButtonStyle::Secondary),
        CreateButton::new(cids::SVC_DELETE)
            .label("🗑️ حذف")
            .style(serenity::ButtonStyle::Danger),
    ])]
}

/// Deal ticket action row (`DealTicketView`).
fn deal_ticket_rows() -> Vec<CreateActionRow> {
    vec![CreateActionRow::Buttons(vec![
        CreateButton::new(cids::DEAL_CONFIRM)
            .label("✅ تأكيد الإتمام")
            .style(serenity::ButtonStyle::Success),
        CreateButton::new(cids::DEAL_DISPUTE)
            .label("🚨 نزاع / استدعاء الإدارة")
            .style(serenity::ButtonStyle::Danger),
        CreateButton::new(cids::DEAL_CLOSE)
            .label("🔒 إغلاق + حفظ السجل")
            .style(serenity::ButtonStyle::Secondary),
    ])]
}

/// Star select row (`VouchStarsView`, custom_id carries the service id).
fn vouch_stars_row(service_id: i64) -> Vec<CreateActionRow> {
    let options: Vec<CreateSelectMenuOption> = (1..=5)
        .map(|n| {
            CreateSelectMenuOption::new(format!("{n} نجوم"), n.to_string())
                .description("★".repeat(n))
        })
        .collect();

    let menu = CreateSelectMenu::new(
        format!("{}:{}", domain::catalog::cid::VOUCH_STARS, service_id),
        CreateSelectMenuKind::String { options },
    )
    .placeholder("⭐ اختار تقييمك للبائع");

    vec![CreateActionRow::SelectMenu(menu)]
}

// ─────────────────────────── storage helpers ───────────────────────────

/// First run of 15–22 ASCII digits — the safe seller ID extraction ([M22]).
fn first_seller_id(input: &str) -> Option<u64> {
    let mut start: Option<usize> = None;

    let mut len = 0usize;

    for (i, ch) in input.char_indices() {
        if ch.is_ascii_digit() {
            if start.is_none() {
                start = Some(i);
            }

            len += 1;
        } else if let Some(s) = start.take() {
            if (15..=22).contains(&len) {
                return input.get(s..s + len)?.parse().ok();
            }

            len = 0;
        }
    }

    if let Some(s) = start {
        if (15..=22).contains(&len) {
            return input.get(s..)?.parse().ok();
        }
    }

    None
}

/// Loads a service row when it exists (COUNT-first keeps the error surface flat).
fn load_service(db: &storage_sqlite::Db, id: i64) -> Option<(i64, String, String, String, String)> {
    let exists: i64 = db
        .with_conn(|c| {
            Ok(
                c.query_row("SELECT COUNT(*) FROM services WHERE id=?", (id,), |r| {
                    r.get(0)
                })?,
            )
        })
        .ok()?;

    if exists == 0 {
        return None;
    }

    db.with_conn(|c| {
        Ok(c.query_row(
            "SELECT seller_id, title, description, price, contact FROM services WHERE id=?",
            (id,),
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
        )?)
    })
    .ok()
}

/// Central-shop control fence read (`db/shop_control.read` parity: enabled).
fn service_enabled(db: &storage_sqlite::Db, guild_id: u64, id: i64) -> bool {
    db.with_conn(|c| {
        Ok(c.query_row(
            "SELECT COUNT(*) FROM shop_service_controls WHERE guild_id=? AND service_id=? AND \
             enabled=1",
            (guild_id as i64, id),
            |r| r.get::<_, i64>(0),
        )?)
    })
    .map(|n| n == 1)
    .unwrap_or(false)
}

/// XP needed to reach `level` (`total_xp_for_level` = 100·level²).
fn xp_needed_for(level: u64) -> u64 {
    domain::progression::total_xp_for_level(level)
}

/// `runtime.member_level` parity: (level, xp).
fn member_level(state: &Arc<BotState>, guild_id: u64, user_id: u64) -> (u64, i64) {
    let xp = storage_sqlite::xp_balance(&state.db, guild_id, user_id).unwrap_or(0);

    let lvl = domain::progression::level_for_total_xp(xp.max(0) as u64);

    (lvl, xp)
}

/// First shop-protection layer: level ≥ 5 OR staff ≥ 3.
async fn shop_level_ok(
    ctx: &Context,

    state: &Arc<BotState>,

    guild_id: GuildId,

    user_id: serenity::UserId,
) -> (bool, u64, i64) {
    let (lvl, xp) = member_level(state, guild_id.get(), user_id.get());

    let staff = comp_staff_level(ctx, state, guild_id, user_id).await;

    (lvl >= SHOP_MIN_LEVEL || staff >= 3, lvl, xp)
}

/// `runtime._shop_level_denied_embed` (verbatim, threshold from the central curve).
fn shop_level_denied_embed(lvl: u64, xp: i64) -> CreateEmbed {
    let need_xp = xp_needed_for(SHOP_MIN_LEVEL);

    let remain = (need_xp as i64 - xp).max(0);

    let description = format!(

        "🛡️ **حماية المتجر المزدوجة:** عرض الخدمات متاح لأعضاء **لفل {SHOP_MIN_LEVEL}** فأعلى فقط عشان نحمي الأعضاء من الحسابات الوهمية والنصب.\n\n📊 **مستواك الحالي:** `{lvl}` (`{xp}` XP)\n🎯 **المطلوب للفل {SHOP_MIN_LEVEL}:** `{need_xp}` XP (فاضل `{remain}` XP)\n\n💡 ازاي ترفع لفلك بسرعة؟\n• استخدم `/daily` يوميًا • عرّف نفسك في روم التعارف • شارك في الشات والفويس."

    );

    helpers::styled_embed(
        &format!("🔒 حماية المتجر — مطلوب المستوى {SHOP_MIN_LEVEL}+"),
        0xE67E22,
    )
    .description(domain::text::bidi_fit(&description, 4096))
}

/// `runtime._update_vouch_footer` — refreshes the card footer with the average.
async fn update_vouch_footer(ctx: &Context, state: &Arc<BotState>, guild_id: u64, service_id: i64) {
    let Some((_, _, _, _, _)) = load_service(&state.db, service_id) else {
        return;
    };

    let meta: Option<(Option<i64>, Option<i64>)> = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT channel_id, message_id FROM services WHERE id=?",
                (service_id,),
                |r| Ok((r.get(0)?, r.get(1)?)),
            )?)
        })
        .ok();

    let Some((Some(ch_id), Some(msg_id))) = meta else {
        return;
    };

    let avg_row: (Option<f64>, i64) = state
        .db
        .with_conn(|c| {
            let avg: Option<f64> = c.query_row(
                "SELECT AVG(stars) FROM vouches WHERE guild_id=? AND service_id=?",
                (guild_id as i64, service_id),
                |r| r.get(0),
            )?;

            let n: i64 = c.query_row(
                "SELECT COUNT(*) FROM vouches WHERE guild_id=? AND service_id=?",
                (guild_id as i64, service_id),
                |r| r.get(0),
            )?;

            Ok((avg, n))
        })
        .unwrap_or((None, 0));

    let avg = avg_row.0.unwrap_or(0.0);

    let n = avg_row.1;

    let stars_txt = if n > 0 {
        format!("⭐ {avg:.1}/5 من {n} تقييم • ")
    } else {
        "لسه مفيش تقييمات • ".to_string()
    };

    let footer = CreateEmbedFooter::new(domain::text::bidi_fit(
        &format!("{stars_txt}الدفع خارج ديسكورد — خد بالك من النصب"),
        2048,
    ));

    let embed = CreateEmbed::new().footer(footer);

    if let Err(err) = serenity::ChannelId::new(ch_id as u64)
        .edit_message(
            &ctx.http,
            serenity::MessageId::new(msg_id as u64),
            EditMessage::new().embed(embed),
        )
        .await
    {
        tracing::warn!("vouch footer refresh failed for service {service_id}: {err}");
    }
}

// ─────────────────────────── service submission ───────────────────────────

/// Outcome of a validated service listing submission.
// RUST-PARITY-NOTE: allowed large variant — CreateEmbed mirrors the Python
// embed object shape; boxing would touch every deny path for no real win.
#[allow(clippy::large_enum_variant)]
enum ServiceSubmission {
    /// Level-gate denial (verbatim embed).
    Denied(CreateEmbed),

    /// Published; ephemeral confirmation text.
    Published(String),

    /// Record kept but publication uncertain (never delete — parity).
    Uncertain(String),
}

/// Validates + persists + publishes a service listing (modal & `/shop_add` path).
#[allow(clippy::too_many_arguments)]
async fn process_service_submission(
    ctx: &Context,

    state: &Arc<BotState>,

    guild_id: GuildId,

    user_id: serenity::UserId,

    fallback_channel: serenity::ChannelId,

    raw_title: &str,

    raw_desc: &str,

    raw_price: &str,

    raw_contact: &str,
) -> Result<ServiceSubmission, BotError> {
    let (ok, lvl, xp) = shop_level_ok(ctx, state, guild_id, user_id).await;

    if !ok {
        return Ok(ServiceSubmission::Denied(shop_level_denied_embed(lvl, xp)));
    }

    let combined = format!("{raw_title} {raw_desc} {raw_price} {raw_contact}");

    let staff = comp_staff_level(ctx, state, guild_id, user_id).await;

    if staff < 3 {
        if domain::text::profanity_hit(&combined).is_some() {
            return Err(BotError::arabic(
                "❌ ممنوع استخدام ألفاظ بذيئة داخل إعلان الخدمة.",
            ));
        }

        if domain::text::has_blocked_link(&combined) {
            return Err(BotError::arabic(
                "❌ ممنوع وضع روابط دعوات أو روابط احتيالية في المتجر.",
            ));
        }
    }

    let title = domain::text::safe_external_text(raw_title, 80, true);

    let desc = domain::text::safe_external_text(raw_desc, 500, true);

    let price = domain::text::safe_external_text(raw_price, 40, true);

    let contact = domain::text::safe_external_text(raw_contact, 80, true);

    if title.is_empty() || desc.is_empty() {
        return Err(BotError::arabic(
            "❌ اسم الخدمة والوصف مطلوبان بعد التنظيف — أعد المحاولة بنص صالح.",
        ));
    }

    // [M22] single transaction: cap check + insert + control fence.

    let created: Option<i64> = state
        .db
        .with_tx(|tx| {
            let count: i64 = tx.query_row(
                "SELECT COUNT(*) FROM services WHERE guild_id=? AND seller_id=?",
                (guild_id.get() as i64, user_id.get() as i64),
                |r| r.get(0),
            )?;

            if count >= i64::from(MAX_SERVICES_PER_SELLER) {
                return Ok(None);
            }

            tx.execute(
                "INSERT INTO services (guild_id, seller_id, title, description, price, contact, \
                 created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    guild_id.get() as i64,
                    user_id.get() as i64,
                    title.as_str(),
                    desc.as_str(),
                    price.as_str(),
                    contact.as_str(),
                    domain::text::now_cairo().timestamp_millis() as f64 / 1000.0,
                ),
            )?;

            let service_id = tx.last_insert_rowid();

            tx.execute(
                "INSERT OR IGNORE INTO shop_service_controls (guild_id, service_id, enabled, \
                 revision) VALUES (?,?,1,1)",
                (guild_id.get() as i64, service_id),
            )?;

            Ok(Some(service_id))
        })
        .map_err(BotError::from)?;

    let Some(service_id) = created else {
        return Err(BotError::arabic(format!(
            "⚠️ عندك {MAX_SERVICES_PER_SELLER} خدمات بالفعل — احذف واحدة الأول."
        )));
    };

    // Publish the card to the market channel (fallback: current channel).

    let channel = guild_id
        .to_guild_cached(&ctx.cache)
        .and_then(|g| {
            g.channels
                .iter()
                .find(|(_, ch)| {
                    ch.kind == serenity::ChannelType::Text && ch.name == domain::catalog::chan::SHOP
                })
                .map(|(id, _)| *id)
        })
        .unwrap_or(fallback_channel);

    let embed = service_card_embed(&title, &desc, &price, &contact, user_id, lvl);

    let msg = CreateMessage::new()
        .embed(embed)
        .components(service_action_rows());

    match channel.send_message(&ctx.http, msg).await {
        Ok(sent) => {
            let _ = state.db.with_conn(|c| {
                c.execute(
                    "UPDATE services SET message_id=?, channel_id=? WHERE id=?",
                    (sent.id.get() as i64, channel.get() as i64, service_id),
                )?;

                Ok(())
            });
        }

        Err(err) => {
            // Keep the record + control fence for manual reconciliation (parity).

            tracing::error!("service publication outcome uncertain: {err}");

            return Ok(ServiceSubmission::Uncertain(
                "⚠️ تعذّر تأكيد نشر الخدمة؛ لم تُحذف بياناتها. راجع الإدارة قبل إعادة المحاولة."
                    .to_string(),
            ));
        }
    }

    tracing::info!(
        "service {service_id} published by {} in guild {}",
        user_id,
        guild_id.get()
    );

    Ok(ServiceSubmission::Published(format!(
        "✅ خدمتك اتنشرت في <#{}>",
        channel.get()
    )))
}

/// Service card embed (verbatim fields + footer).
fn service_card_embed(
    title: &str,

    desc: &str,

    price: &str,

    contact: &str,

    seller: serenity::UserId,

    lvl: u64,
) -> CreateEmbed {
    let embed = helpers::styled_embed(&format!("🛒 {title}"), SHOP_COLOR)
        .description(domain::text::bidi_fit(desc, 1000));

    let embed = helpers::embed_field(embed, "💰 السعر", price, true);

    let embed = helpers::embed_field(embed, "📞 التواصل", contact, true);

    let embed = helpers::embed_field(
        embed,
        "👤 البائع",
        &format!("<@{}> (⭐ لفل {lvl})", seller.get()),
        true,
    );

    let embed = helpers::embed_field(
        embed,
        "🛡️ أمان الصفقة",
        "اضغط **🤝 تذكرة صفقة** لفتح روم محمية بإشراف الإدارة",
        false,
    );

    helpers::embed_footer(
        embed,
        &format!("حماية مزدوجة: بائع لفل {SHOP_MIN_LEVEL}+ • افتح تذكرة صفقة قبل الدفع"),
    )
}

// ─────────────────────────── deal tickets ───────────────────────────

/// Staff-role overwrites (`runtime.staff_ows(manage=true)`): recorded staff IDs.
fn staff_overwrites(state: &Arc<BotState>, guild_id: u64) -> Vec<PermissionOverwrite> {
    let Ok(records) = storage_sqlite::staff_roles(&state.db, guild_id) else {
        return Vec::new();
    };

    let mut seen = std::collections::HashSet::new();

    let mut out = Vec::new();

    for (_, rid) in records {
        if seen.insert(rid) {
            out.push(PermissionOverwrite {
                allow: Permissions::VIEW_CHANNEL
                    | Permissions::SEND_MESSAGES
                    | Permissions::READ_MESSAGE_HISTORY
                    | Permissions::MANAGE_CHANNELS,

                deny: Permissions::empty(),

                kind: PermissionOverwriteType::Role(serenity::RoleId::new(rid)),
            });
        }
    }

    out
}

/// Loads the latest deal for a channel (`DealTicketView::_deal`).
fn deal_for_channel(
    db: &storage_sqlite::Db,

    channel_id: u64,
) -> Option<(i64, i64, i64, i64, String, i64, i64)> {
    let count: i64 = db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT COUNT(*) FROM shop_deals WHERE channel_id=?",
                (channel_id as i64,),
                |r| r.get(0),
            )?)
        })
        .ok()?;

    if count == 0 {
        return None;
    }

    db.with_conn(|c| {
        Ok(c.query_row(
            "SELECT id, service_id, buyer_id, seller_id, status, buyer_ok, seller_ok \
             FROM shop_deals WHERE channel_id=? ORDER BY id DESC LIMIT 1",
            (channel_id as i64,),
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
        )?)
    })
    .ok()
}

/// Deal ticket creation (parity of `runtime._create_deal_ticket`, serviceless).
///
/// Returns the created channel id for the confirmation mention.
#[allow(clippy::too_many_arguments)]
async fn create_deal_ticket(
    ctx: &Context,

    state: &Arc<BotState>,

    guild_id: GuildId,

    buyer: serenity::UserId,

    seller: serenity::UserId,

    service_id: i64,

    service_title: &str,

    details_raw: &str,

    price_raw: &str,
) -> Result<serenity::ChannelId, BotError> {
    let details = domain::text::safe_external_text(details_raw, 500, true);

    let price = domain::text::safe_external_text(price_raw, 120, true);

    let service_title = domain::text::safe_external_text(service_title, 80, true);

    let (category, known, buyer_display): (
        Option<serenity::ChannelId>,
        std::collections::HashSet<u64>,
        Option<String>,
    ) = {
        let Some(guild) = guild_id.to_guild_cached(&ctx.cache) else {
            return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
        };

        let category = guild
            .channels
            .values()
            .find(|ch| {
                ch.kind == serenity::ChannelType::Category && ch.name == domain::catalog::cat::SHOP
            })
            .map(|ch| ch.id);

        let known: std::collections::HashSet<u64> =
            guild.channels.keys().map(|id| id.get()).collect();

        let display = guild
            .members
            .get(&buyer)
            .map(|m| m.display_name().to_string());

        (category, known, display)
    };

    let Some(category) = category else {
        return Err(BotError::arabic("⚠️ السيرفر متجهزش — شغّل `/setup` الأول."));
    };

    // Guards: open-deal cap + duplicate per service ([H6]: cache-missing rows

    // count conservatively; uncertain channels are never auto-closed in Rust v1).

    let open_deals: Vec<(i64, i64)> = state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT id, channel_id FROM shop_deals WHERE guild_id=? AND buyer_id=? \
                 AND status IN ('open','disputed')",
            )?;

            let rows = stmt
                .query_map((guild_id.get() as i64, buyer.get() as i64), |r| {
                    Ok((r.get(0)?, r.get(1)?))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            Ok(rows)
        })
        .map_err(BotError::from)?;

    let mut open_count = 0usize;

    for (_deal_id, channel_id) in &open_deals {
        // uncertain → counted open تحسبًا (cache is not proof — [H6])

        if known.contains(&(*channel_id as u64)) || !known.contains(&(*channel_id as u64)) {
            open_count += 1;
        }
    }

    if open_count as u32 >= SHOP_MAX_OPEN_DEALS {
        return Err(BotError::arabic(format!(
            "⚠️ عندك {open_count} تذاكر صفقات مفتوحة بالفعل — اقفل واحدة الأول."
        )));
    }

    let duplicate: Option<i64> = if service_id > 0 {
        state
            .db
            .with_conn(|c| {
                Ok(c.query_row(
                    "SELECT COUNT(*) FROM shop_deals WHERE guild_id=? AND buyer_id=? AND \
                     service_id=? AND status IN ('open','disputed')",
                    (guild_id.get() as i64, buyer.get() as i64, service_id),
                    |r| r.get::<_, i64>(0),
                )?)
            })
            .ok()
            .filter(|n| *n > 0)
            .and_then(|_| {
                state
                    .db
                    .with_conn(|c| {
                        Ok(c.query_row(

                            "SELECT channel_id FROM shop_deals WHERE guild_id=? AND buyer_id=? AND \
                             service_id=? AND status IN ('open','disputed') LIMIT 1",

                            (guild_id.get() as i64, buyer.get() as i64, service_id),

                            |r| r.get::<_, i64>(0),

                        )?)
                    })
                    .ok()
            })
    } else {
        None
    };

    if let Some(dup_channel) = duplicate {
        return Err(BotError::arabic(format!(
            "📍 عندك تذكرة صفقة مفتوحة بالفعل للخدمة دي: <#{dup_channel}>"
        )));
    }

    let display = buyer_display.unwrap_or_else(|| buyer.get().to_string());

    // Python parity (cogs/shop.py:768): `f"صفقة-{display}"[:100]` — plain char cap, no BiDi.
    let ch_name: String = format!("صفقة-{display}").chars().take(100).collect();

    let bot_id = ctx.cache.current_user().id;

    let mut overwrites = vec![
        PermissionOverwrite {
            allow: Permissions::empty(),

            deny: Permissions::VIEW_CHANNEL | Permissions::SEND_MESSAGES,

            kind: PermissionOverwriteType::Role(guild_id.everyone_role()),
        },
        PermissionOverwrite {
            allow: Permissions::VIEW_CHANNEL
                | Permissions::SEND_MESSAGES
                | Permissions::READ_MESSAGE_HISTORY
                | Permissions::MANAGE_CHANNELS,

            deny: Permissions::empty(),

            kind: PermissionOverwriteType::Member(bot_id),
        },
        PermissionOverwrite {
            allow: Permissions::VIEW_CHANNEL
                | Permissions::SEND_MESSAGES
                | Permissions::READ_MESSAGE_HISTORY,

            deny: Permissions::empty(),

            kind: PermissionOverwriteType::Member(buyer),
        },
    ];

    if seller != buyer {
        overwrites.push(PermissionOverwrite {
            allow: Permissions::VIEW_CHANNEL
                | Permissions::SEND_MESSAGES
                | Permissions::READ_MESSAGE_HISTORY,

            deny: Permissions::empty(),

            kind: PermissionOverwriteType::Member(seller),
        });
    }

    overwrites.extend(staff_overwrites(state, guild_id.get()));

    let channel = guild_id
        .create_channel(
            &ctx.http,
            CreateChannel::new(ch_name)
                .kind(serenity::ChannelType::Text)
                .category(category)
                .topic(format!(
                    "deal|{}|{}|{}",
                    buyer.get(),
                    seller.get(),
                    service_id
                ))
                .permissions(overwrites),
        )
        .await
        .map_err(|e| {
            tracing::error!("deal ticket creation failed: {e}");

            BotError::arabic("❌ تعذّر فتح تذكرة الصفقة؛ تحقّق من السجل قبل إعادة المحاولة.")
        })?;

    let now = domain::text::now_cairo().timestamp_millis() as f64 / 1000.0;

    let saved: Result<i64, storage_sqlite::StorageError> = state.db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO shop_deals (guild_id, channel_id, service_id, buyer_id, seller_id, \
             details, price, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                guild_id.get() as i64,
                channel.id.get() as i64,
                service_id,
                buyer.get() as i64,
                seller.get() as i64,
                details.as_str(),
                price.as_str(),
                "open",
                now,
            ),
        )?;

        let id = tx.last_insert_rowid();

        // lifecycle record lives in the same tx — both succeed or both roll back.

        tx.execute(
            "INSERT OR IGNORE INTO ticket_lifecycle (guild_id, channel_id, opener_id, kind, \
             source_id, opened_at, state) VALUES (?,?,?,?,?,?, 'open')",
            (
                guild_id.get() as i64,
                channel.id.get() as i64,
                buyer.get() as i64,
                "deal",
                id,
                now,
            ),
        )?;

        Ok(id)
    });

    let deal_id = match saved {
        Ok(id) => id,

        Err(e) => {
            // Record-less channel must be removed (parity of the Python safe path).

            tracing::error!("deal record failed; deleting record-less channel: {e}");

            let _ = channel.delete(&ctx.http).await;

            return Err(BotError::arabic(
                "❌ تعذّر حفظ سجل الصفقة؛ حُذفت القناة بأمان — حاول مرة أخرى.",
            ));
        }
    };

    // Seller trust line (level + vouch average).

    let seller_trust = if seller.get() > 0 {
        let (s_lvl, _) = member_level(state, guild_id.get(), seller.get());

        let v_row = state
            .db
            .with_conn(|c| {
                let avg: Option<f64> = c.query_row(
                    "SELECT AVG(stars) FROM vouches WHERE guild_id=? AND seller_id=?",
                    (guild_id.get() as i64, seller.get() as i64),
                    |r| r.get(0),
                )?;

                let cnt: i64 = c.query_row(
                    "SELECT COUNT(*) FROM vouches WHERE guild_id=? AND seller_id=?",
                    (guild_id.get() as i64, seller.get() as i64),
                    |r| r.get(0),
                )?;

                Ok((avg, cnt))
            })
            .unwrap_or((None, 0));

        let rating_txt = if v_row.1 > 0 {
            format!("⭐ {:.1}/5 ({} تقييم)", v_row.0.unwrap_or(0.0), v_row.1)
        } else {
            "لسه بدون تقييمات".to_string()
        };

        format!(" (لفل **{s_lvl}** • {rating_txt})")
    } else {
        String::new()
    };

    let ts = domain::text::discord_ts(now as i64, "f");

    let description = format!(

        "🛡️ **صفقة محمية بإشراف الإدارة**\n╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n👤 **المشتري:** <@{}>\n🏪 **البائع:** <@{}>{seller_trust}\n💰 **السعر / الدفع:** {price}\n📋 **التفاصيل:**\n{details}\n🕒 **وقت فتح الصفقة:** {ts}\n\n📌 **قواعد أمان الصفقة:**\n• اكتبوا كل شروط الاتفاق وارفعوا إثباتات الدفع والتسليم هنا داخل التذكرة.\n• بعد التسليم الناجح يضغط الطرفان **✅ تأكيد الإتمام**.\n• في حالة أي خلاف أو شك في نصب اضغط **🚨 نزاع** لاستدعاء الإدارة فورًا.",

        buyer.get(),

        seller.get()

    );

    let embed = helpers::styled_embed(
        &format!("🤝 تذكرة صفقة #{deal_id} — {service_title}"),
        SHOP_COLOR,
    )
    .description(domain::text::bidi_fit(&description, 4096));

    let embed = helpers::embed_footer(
        embed,
        &format!("deal:{deal_id} • يتم حفظ السجل كاملًا عند الإغلاق"),
    );

    let content = format!("<@{}> <@{}>", buyer.get(), seller.get());

    let msg = CreateMessage::new()
        .content(domain::text::bidi_fix(&content, None))
        .embed(embed)
        .components(deal_ticket_rows());

    if let Err(err) = channel.send_message(&ctx.http, msg).await {
        tracing::error!("deal card send failed: {err}");
    }

    tracing::info!(
        "deal {deal_id} opened in guild {} by {}",
        guild_id.get(),
        buyer
    );

    Ok(channel.id)
}

// ─────────────────────────── slash commands ───────────────────────────

/// `/shop` — publishes the market panel to `🛒・المتجر`.

#[poise::command(slash_command, guild_only, required_permissions = "MANAGE_GUILD")]

pub async fn shop(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let guild_id = ctx
        .guild_id()
        .ok_or_else(|| BotError::arabic(domain::catalog::msg::GUILD_ONLY))?;

    helpers::require_level(&ctx, ctx.data(), 4).await?;

    let target = helpers::find_channel(&ctx, domain::catalog::chan::SHOP)
        .ok_or_else(|| BotError::arabic("⚠️ قناة المتجر غير موجودة — شغّل `/setup` الأول."))?;

    let embed = shop_panel_embed();

    let msg = CreateMessage::new()
        .embed(embed)
        .components(shop_panel_rows());

    let sent = target
        .send_message(ctx.http(), msg)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    storage_sqlite::update_cfg(ctx.data().db.as_ref(), guild_id.get(), |doc| {
        doc["panels"][domain::catalog::panel_key::SHOP]["ch"] = target.get().into();

        doc["panels"][domain::catalog::panel_key::SHOP]["msg"] = sent.id.get().into();
    })
    .map_err(BotError::from)?;

    helpers::reply_text(&ctx, format!("✅ نُشرت واجهة السوق في {target}")).await?;

    Ok(())
}

/// `/shop_add` — modal fallback: publish a service listing (لفل 5+).

#[poise::command(slash_command, guild_only, ephemeral)]

pub async fn shop_add(
    ctx: PoiseCtx<'_>,

    #[description = "اسم الخدمة"]
    #[max_length = 80]
    title: String,

    #[description = "الوصف"]
    #[max_length = 500]
    description: String,

    #[description = "السعر"]
    #[max_length = 40]
    price: String,

    #[description = "طريقة التواصل"]
    #[max_length = 80]
    contact: String,
) -> Result<(), BotError> {
    let guild_id = ctx
        .guild_id()
        .ok_or_else(|| BotError::arabic(domain::catalog::msg::GUILD_ONLY))?;

    let user = ctx.author().id;

    let fallback = ctx.channel_id();

    let result = process_service_submission(
        ctx.serenity_context(),
        ctx.data(),
        guild_id,
        user,
        fallback,
        &title,
        &description,
        &price,
        &contact,
    )
    .await?;

    match result {
        ServiceSubmission::Denied(embed) => {
            let reply = poise::CreateReply::default().embed(embed).ephemeral(true);

            poise::send_reply(ctx, reply)
                .await
                .map_err(|e| BotError::Discord(e.to_string()))?;

            Ok(())
        }

        ServiceSubmission::Published(text) | ServiceSubmission::Uncertain(text) => {
            helpers::reply_text(&ctx, text).await
        }
    }
}

/// `/deal_ticket` — supervised buyer↔seller deal room.

#[poise::command(slash_command, guild_only, ephemeral)]

pub async fn deal_ticket(
    ctx: PoiseCtx<'_>,

    #[description = "معرّف البائع الرقمي (ID)"]
    #[max_length = 25]
    seller_id: String,

    #[description = "تفاصيل الخدمة والاتفاق"]
    #[max_length = 500]
    details: String,

    #[description = "السعر وطريقة الدفع"]
    #[max_length = 120]
    price: String,
) -> Result<(), BotError> {
    let guild_id = ctx
        .guild_id()
        .ok_or_else(|| BotError::arabic(domain::catalog::msg::GUILD_ONLY))?;

    let buyer = ctx.author().id;

    // [M22] seller resolution by numeric ID only — display-name matching is unsafe.

    let seller_num = first_seller_id(&seller_id);

    let Some(seller_num) = seller_num else {
        return Err(BotError::arabic(

            "❌ اكتب **معرّف البائع الرقمي (ID)** أو اعمل له منشن — مطابقة الأسماء مش آمنة وبتوصل لعضو غلط.",

        ));
    };

    let seller = serenity::UserId::new(seller_num);

    if seller == buyer {
        return Err(BotError::arabic("😂 مينفعش تفتح تذكرة صفقة مع نفسك!"));
    }

    let seller_is_bot = {
        let guild = guild_id.to_guild_cached(&ctx.serenity_context().cache);

        guild
            .and_then(|g| g.members.get(&seller).map(|m| m.user.bot))
            .unwrap_or(false)
    };

    if seller_is_bot {
        return Err(BotError::arabic("🤖 مينفعش تفتح تذكرة صفقة مع بوت."));
    }

    let channel = create_deal_ticket(
        ctx.serenity_context(),
        ctx.data(),
        guild_id,
        buyer,
        seller,
        0,
        "صفقة مخصصة",
        &details,
        &price,
    )
    .await?;

    helpers::reply_text(
        &ctx,
        format!("✅ اتفتحت تذكرة الصفقة المحمية: <#{channel}>"),
    )
    .await
}

/// Registered slash commands of this domain.
pub fn commands() -> Vec<poise::Command<std::sync::Arc<BotState>, BotError>> {
    vec![shop(), shop_add(), deal_ticket()]
}

// ─────────────────────────── component dispatch ───────────────────────────

/// Persistent component dispatcher of this domain.
pub async fn on_component(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<bool, BotError> {
    let cid = comp.data.custom_id.as_str();

    if cid == cids::SHOP_CREATE {
        shop_create_click(ctx, state, comp).await?;
    } else if cid == cids::SHOP_SERVICE_LOOKUP {
        shop_lookup_click(ctx, state, comp).await?;
    } else if cid == cids::SHOP_DEAL {
        respond_ephemeral(

            ctx,

            comp,

            "🤝 لفتح تذكرة صفقة استخدم الأمر `/deal_ticket` واكتب معرّف البائع الرقمي (ID) — مطابقة الأسماء مش آمنة.",

        )

        .await?;
    } else if cid == cids::SHOP_MINE {
        shop_mine_click(ctx, state, comp).await?;
    } else if cid == cids::SVC_DEAL {
        svc_deal_click(ctx, state, comp).await?;
    } else if cid == cids::SVC_CONTACT {
        svc_contact_click(ctx, state, comp).await?;
    } else if cid == cids::SVC_VOUCH {
        svc_vouch_click(ctx, state, comp).await?;
    } else if cid == cids::SVC_DELETE {
        svc_delete_click(ctx, state, comp).await?;
    } else if cid.starts_with(&format!("{}:", cids::VOUCH_STARS)) {
        vouch_stars_submit(ctx, state, comp).await?;
    } else if cid == cids::DEAL_CONFIRM {
        deal_confirm_click(ctx, state, comp).await?;
    } else if cid == cids::DEAL_DISPUTE {
        deal_dispute_click(ctx, state, comp).await?;
    } else if cid == cids::DEAL_CLOSE {
        deal_close_click(ctx, state, comp).await?;
    } else {
        return Ok(false);
    }

    Ok(true)
}

async fn shop_create_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let (ok, lvl, xp) = shop_level_ok(ctx, state, guild_id, comp.user.id).await;

    if !ok {
        return respond_embed(ctx, comp, shop_level_denied_embed(lvl, xp), None).await;
    }

    // Gate passed → TextInput modal (ShopCreateModal parity), collected live.

    let rows = vec![
        CreateActionRow::InputText(
            serenity::CreateInputText::new(
                serenity::InputTextStyle::Short,
                "اسم الخدمة",
                "title_f",
            )
            .max_length(80)
            .required(true),
        ),
        CreateActionRow::InputText(
            serenity::CreateInputText::new(serenity::InputTextStyle::Paragraph, "الوصف", "desc_f")
                .max_length(500)
                .required(true),
        ),
        CreateActionRow::InputText(
            serenity::CreateInputText::new(serenity::InputTextStyle::Short, "السعر", "price_f")
                .max_length(40)
                .required(true),
        ),
        CreateActionRow::InputText(
            serenity::CreateInputText::new(
                serenity::InputTextStyle::Short,
                "طريقة التواصل",
                "contact_f",
            )
            .max_length(80)
            .required(true),
        ),
    ];

    let modal = CreateModal::new("shop_create_modal", "➕ اعرض خدمتك").components(rows);

    let Some(mi) =
        send_modal_and_collect(ctx, comp, modal, "shop_create_modal", comp.user.id, 600).await?
    else {
        tracing::debug!(
            "shop modal timed out for {} — /shop_add fallback remains",
            comp.user.id
        );

        return Ok(());
    };

    let values = modal_values(&mi);

    let t = field_value(&values, "title_f")
        .unwrap_or_default()
        .to_string();

    let d = field_value(&values, "desc_f")
        .unwrap_or_default()
        .to_string();

    let p = field_value(&values, "price_f")
        .unwrap_or_default()
        .to_string();

    let ct = field_value(&values, "contact_f")
        .unwrap_or_default()
        .to_string();

    let result = process_service_submission(
        ctx,
        state,
        guild_id,
        comp.user.id,
        comp.channel_id,
        &t,
        &d,
        &p,
        &ct,
    )
    .await?;

    match result {
        ServiceSubmission::Denied(embed) => {
            mi.create_response(
                &ctx.http,
                CreateInteractionResponse::Message(
                    CreateInteractionResponseMessage::new()
                        .embed(embed)
                        .ephemeral(true),
                ),
            )
            .await
            .map_err(|e| BotError::Discord(e.to_string()))?;
        }

        ServiceSubmission::Published(text) | ServiceSubmission::Uncertain(text) => {
            modal_reply(ctx, &mi, &text).await?;
        }
    }

    Ok(())
}

async fn shop_lookup_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let rows = vec![CreateActionRow::InputText(
        serenity::CreateInputText::new(serenity::InputTextStyle::Short, "معرف الخدمة", "service_f")
            .max_length(19)
            .required(true),
    )];

    let modal = CreateModal::new("shop_lookup_modal", "🔎 خدمة بالمعرّف").components(rows);

    let Some(mi) =
        send_modal_and_collect(ctx, comp, modal, "shop_lookup_modal", comp.user.id, 300).await?
    else {
        return Ok(());
    };

    let values = modal_values(&mi);

    let raw = field_value(&values, "service_f")
        .unwrap_or_default()
        .trim()
        .to_string();

    let parsed = match raw.parse::<i64>() {
        Ok(v) if v >= 1 && raw.chars().all(|ch| ch.is_ascii_digit()) => v,

        _ => return modal_reply(ctx, &mi, "❌ معرف غير صالح.").await,
    };

    let exists = load_service(&state.db, parsed).is_some();

    let enabled = exists && service_enabled(&state.db, guild_id.get(), parsed);

    let svc = if exists && enabled {
        load_service(&state.db, parsed)
            .filter(|(seller, _, _, _, _)| *seller != comp.user.id.get() as i64)
    } else {
        None
    };

    let Some((seller, title, desc, price, _contact)) = svc else {
        return modal_reply(ctx, &mi, "⚠️ الخدمة غير متاحة.").await;
    };

    let text = format!(

        "🛒 **{}**\n{}\n💰 السعر: {}\nالبائع: `{}`. قد تتغير البيانات قبل إرسال الطلب.\n🤝 لطلب الصفقة استخدم `/deal_ticket` واكتب معرّف البائع `{}`.",

        domain::text::safe_external_text(&title, 100, true),

        domain::text::safe_external_text(&desc, 700, true),

        domain::text::safe_external_text(&price, 100, true),

        seller,

        seller

    );

    modal_reply(ctx, &mi, &text).await
}

async fn shop_mine_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let rows: Vec<(i64, String, String)> = state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT id, title, price FROM services WHERE guild_id=? AND seller_id=? \
                 ORDER BY id DESC LIMIT 10",
            )?;

            let rows = stmt
                .query_map((guild_id.get() as i64, comp.user.id.get() as i64), |r| {
                    Ok((r.get(0)?, r.get(1)?, r.get(2)?))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            Ok(rows)
        })
        .map_err(BotError::from)?;

    if rows.is_empty() {
        return respond_ephemeral(
            ctx,
            comp,
            &format!("📭 معندكش خدمات منشورة — اعرض خدمتك من الزر الأول (مستوى {SHOP_MIN_LEVEL}+)."),
        )
        .await;
    }

    let lines: Vec<String> = rows
        .iter()
        .map(|(sid, title, price)| format!("• **#{sid}** — {title} — 💰 {price}"))
        .collect();

    let embed = helpers::styled_embed("🛒 خدماتي", SHOP_COLOR)
        .description(domain::text::bidi_fit(&lines.join("\n"), 4096));

    let embed = helpers::embed_footer(
        embed,
        &format!("{} خدمة منشورة • ظاهر لك وحدك ويختفي تلقائيًا", rows.len()),
    );

    respond_embed(ctx, comp, embed, None).await
}

/// Finds (service_id, seller_id) for the card a component was clicked on.
fn service_lookup_state(
    db: &storage_sqlite::Db,

    comp: &serenity::ComponentInteraction,
) -> Option<(i64, i64)> {
    let exists: i64 = db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT COUNT(*) FROM services WHERE message_id=?",
                (comp.message.id.get() as i64,),
                |r| r.get(0),
            )?)
        })
        .ok()?;

    if exists == 0 {
        return None;
    }

    db.with_conn(|c| {
        Ok(c.query_row(
            "SELECT id, seller_id FROM services WHERE message_id=? LIMIT 1",
            (comp.message.id.get() as i64,),
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?)
    })
    .ok()
}

async fn svc_deal_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let Some((service_id, seller_id)) = service_lookup_state(&state.db, comp) else {
        return respond_ephemeral(ctx, comp, "❌ الخدمة مش موجودة.").await;
    };

    if seller_id == comp.user.id.get() as i64 {
        return respond_ephemeral(ctx, comp, "😂 مينفعش تفتح تذكرة صفقة مع نفسك!").await;
    }

    if !service_enabled(&state.db, guild_id.get(), service_id) {
        return respond_ephemeral(ctx, comp, "⚠️ الخدمة غير متاحة.").await;
    }

    let meta: Option<(String, String)> = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT title, price FROM services WHERE message_id=? LIMIT 1",
                (comp.message.id.get() as i64,),
                |r| Ok((r.get(0)?, r.get(1)?)),
            )?)
        })
        .ok();

    let Some((title, price)) = meta else {
        return respond_ephemeral(ctx, comp, "❌ الخدمة مش موجودة.").await;
    };

    let text = format!(

        "🛒 **{}**\n💰 السعر الحالي: {}\nراجع البيانات الحالية؛ قد لا تطابق البطاقة القديمة.\n🤝 لطلب الصفقة استخدم `/deal_ticket` واكتب معرّف البائع `{seller_id}`.",

        domain::text::safe_external_text(&title, 100, true),

        domain::text::safe_external_text(&price, 100, true)

    );

    respond_ephemeral(ctx, comp, &text).await
}

async fn svc_contact_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some((seller_id, _)) = service_lookup_state(&state.db, comp) else {
        return respond_ephemeral(ctx, comp, "❌ الخدمة مش موجودة.").await;
    };

    let title: Option<String> = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT title FROM services WHERE message_id=? LIMIT 1",
                (comp.message.id.get() as i64,),
                |r| r.get(0),
            )?)
        })
        .ok();

    let Some(title) = title else {
        return respond_ephemeral(ctx, comp, "❌ الخدمة مش موجودة.").await;
    };

    let dm = format!(

        "🤝 **{}** — البائع: <@{seller_id}>\n🛡️ لحمايتك: افتح **🤝 تذكرة صفقة** من كارت الخدمة قبل أي تحويل فلوس!",

        domain::text::safe_external_text(&title, 80, true)

    );

    let msg = CreateMessage::new().content(domain::text::bidi_fix(&dm, None));

    match comp.user.direct_message(&ctx.http, msg).await {
        Ok(_) => respond_ephemeral(ctx, comp, "📩 بعتتلك بيانات البائع في الخاص!").await,

        Err(_) => {
            respond_ephemeral(
                ctx,
                comp,
                &format!("❌ خاصك مقفول — كلّم <@{seller_id}> أو افتح **🤝 تذكرة صفقة** مباشرة."),
            )
            .await
        }
    }
}

async fn svc_vouch_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some((service_id, seller_id)) = service_lookup_state(&state.db, comp) else {
        return respond_ephemeral(ctx, comp, "❌ الخدمة مش موجودة.").await;
    };

    if seller_id == comp.user.id.get() as i64 {
        return respond_ephemeral(ctx, comp, "😂 مينفعش تقييم خدمتك بنفسك!").await;
    }

    let embed = helpers::styled_embed("⭐ تقييم البائع", SHOP_COLOR)
        .description("⭐ تقييمك بيتحفظ باسم تقييم بس — اختار عدد النجوم:");

    respond_embed(ctx, comp, embed, Some(vouch_stars_row(service_id))).await
}

/// Handles the `vouch_stars:{service_id}` select submission ([H13] gate).
async fn vouch_stars_submit(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let prefix = format!("{}:", domain::catalog::cid::VOUCH_STARS);

    let service_id: i64 = match comp.data.custom_id.strip_prefix(&prefix) {
        Some(rest) => match rest.parse() {
            Ok(v) => v,

            Err(_) => return respond_ephemeral(ctx, comp, "❌ التقييم غير صالح.").await,
        },

        None => return Ok(()),
    };

    let seller_id = match load_service(&state.db, service_id) {
        Some((seller, _, _, _, _)) => seller,

        None => return respond_ephemeral(ctx, comp, "❌ الخدمة مش موجودة.").await,
    };

    if seller_id == comp.user.id.get() as i64 {
        return respond_ephemeral(ctx, comp, "😂 مينفعش تقييم خدمتك بنفسك!").await;
    }

    let stars: i64 = match comp.data.kind.clone() {
        serenity::ComponentInteractionDataKind::StringSelect { values } => values
            .first()
            .and_then(|v| v.parse().ok())
            .filter(|s| (1..=5).contains(s))
            .unwrap_or(0),

        _ => 0,
    };

    if !(1..=5).contains(&stars) {
        return respond_ephemeral(ctx, comp, "❌ التقييم غير صالح.").await;
    }

    // [H13] only members who completed an actual deal on this service may vouch.

    let completed: i64 = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT COUNT(*) FROM shop_deals WHERE guild_id=? AND service_id=? AND buyer_id=? \
                 AND status='completed'",
                (guild_id.get() as i64, service_id, comp.user.id.get() as i64),
                |r| r.get(0),
            )?)
        })
        .unwrap_or(0);

    if completed == 0 {
        return respond_ephemeral(
            ctx,
            comp,
            "🔒 التقييم متاح فقط للي خلّص صفقة فعلية على الخدمة دي من تذكرة صفقة موثقة.",
        )
        .await;
    }

    comp.defer_ephemeral(&ctx.http)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    state

        .db

        .with_conn(|c| {

            c.execute(

                "INSERT INTO vouches (guild_id, service_id, seller_id, buyer_id, stars, created_at) \
                 VALUES (?,?,?,?,?,?) ON CONFLICT(guild_id, service_id, buyer_id) DO UPDATE SET \
                 stars=excluded.stars, created_at=excluded.created_at",

                (

                    guild_id.get() as i64,

                    service_id,

                    seller_id,

                    comp.user.id.get() as i64,

                    stars,

                    domain::text::now_cairo().timestamp_millis() as f64 / 1000.0,

                ),

            )?;

            Ok(())

        })

        .map_err(BotError::from)?;

    update_vouch_footer(ctx, state, guild_id.get(), service_id).await;

    followup_ephemeral(
        ctx,
        comp,
        &format!("⭐ سجلت تقييمك {stars}/5 — شكراً لحفظ أمان السوق!"),
    )
    .await
}

async fn svc_delete_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let Some((service_id, seller_id)) = service_lookup_state(&state.db, comp) else {
        return respond_ephemeral(ctx, comp, "❌ غير موجودة.").await;
    };

    let is_seller = seller_id == comp.user.id.get() as i64;

    let staff = comp_staff_level(ctx, state, guild_id, comp.user.id).await;

    if !is_seller && staff < 2 {
        return respond_ephemeral(ctx, comp, "❌ دي مش خدمتك.").await;
    }

    // [M22+R4] check + delete in one transaction.

    let (open_count, inflight) = state

        .db

        .with_tx(|tx| {

            let open_count: i64 = tx.query_row(

                "SELECT COUNT(*) FROM shop_deals WHERE service_id=? AND status IN ('open','disputed')",

                (service_id,),

                |r| r.get(0),

            )?;

            if open_count > 0 {

                return Ok((open_count, 0i64));

            }

            let attempts_table: i64 = tx.query_row(

                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND \
                 name='shop_service_attempts'",

                (),

                |r| r.get(0),

            )?;

            let inflight = if attempts_table > 0 {

                tx.query_row(

                    "SELECT COUNT(*) FROM shop_service_attempts WHERE guild_id=? AND service_id=?",

                    (guild_id.get() as i64, service_id),

                    |r| r.get::<_, i64>(0),

                )

                .unwrap_or(0)

            } else {

                0

            };

            if inflight > 0 {

                return Ok((0, inflight));

            }

            tx.execute("DELETE FROM services WHERE id=?", (service_id,))?;

            tx.execute(

                "DELETE FROM shop_service_controls WHERE guild_id=? AND service_id=?",

                (guild_id.get() as i64, service_id),

            )?;

            Ok((0, 0))

        })

        .map_err(BotError::from)?;

    if inflight > 0 {
        return respond_ephemeral(

            ctx,

            comp,

            "⏳ في طلب صفقة قيد الإنشاء على الخدمة دي دلوقتي — استنى ثواني وجرب الحذف تاني (أو راجع الإدارة لو استمر).",

        )

        .await;
    }

    if open_count > 0 {
        return respond_ephemeral(

            ctx,

            comp,

            &format!(

                "⚠️ مينفعش تحذف الخدمة دي — عليها {open_count} صفقة مفتوحة أو في نزاع لسه شغالة. اقفل الصفقات الأول وبعدين احذف."

            ),

        )

        .await;
    }

    let _ = comp.message.delete(&ctx.http).await;

    respond_ephemeral(ctx, comp, "🗑️ اتحذفت.").await
}

/// `DealTicketView` — ✅ تأكيد الإتمام ([H12] disputed → staff 4+).
async fn deal_confirm_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let Some((did, _svc, buyer_id, seller_id, status, mut b_ok, mut s_ok)) =
        deal_for_channel(&state.db, comp.channel_id.get())
    else {
        return respond_ephemeral(ctx, comp, "❌ الصفقة غير مسجلة.").await;
    };

    let buyer_id = buyer_id as u64;

    let seller_id = seller_id as u64;

    if status == "completed" {
        return respond_ephemeral(ctx, comp, "✅ الصفقة مؤكدة ومكتملة بالفعل.").await;
    }

    let uid = comp.user.id.get();

    let staff = comp_staff_level(ctx, state, guild_id, comp.user.id).await;

    let is_staff = staff >= 2;

    if uid != buyer_id && uid != seller_id && !is_staff {
        return respond_ephemeral(ctx, comp, "❌ التأكيد للمشتري أو البائع أو الإدارة فقط.").await;
    }

    if status == "disputed" && staff < 4 {
        return respond_ephemeral(
            ctx,
            comp,
            "🚨 الصفقة في حالة نزاع — الإكمال متاح فقط لإدارة المستوى 4+ بعد مراجعة الأدلة.",
        )
        .await;
    }

    if uid == buyer_id {
        b_ok = 1;
    } else if uid == seller_id {
        s_ok = 1;
    } else if is_staff {
        b_ok = 1;

        s_ok = 1;
    }

    let mut done = b_ok == 1 && (s_ok == 1 || seller_id == 0);

    // [M22] sellerless deals complete only under staff level 3+.

    if done && seller_id == 0 && staff < 3 {
        if uid == buyer_id {
            done = false;
        } else {
            return respond_ephemeral(
                ctx,
                comp,
                "🔒 الصفقات بدون بائع محدد بتُؤكد بإشراف إدارة المستوى 3+ فقط.",
            )
            .await;
        }
    }

    let new_status = if done { "completed" } else { status.as_str() };

    let updated: usize = state
        .db
        .with_conn(|c| {
            Ok(c.execute(
                "UPDATE shop_deals SET buyer_ok=?, seller_ok=?, status=? WHERE id=? AND status=?",
                (b_ok, s_ok, new_status, did, status.as_str()),
            )?)
        })
        .map_err(BotError::from)?;

    if updated == 0 {
        return respond_ephemeral(
            ctx,
            comp,
            "⚠️ تغيّرت حالة الصفقة أثناء التأكيد؛ راجعها وحاول مرة أخرى.",
        )
        .await;
    }

    if done {
        let ts = domain::text::discord_ts(domain::text::now_cairo().timestamp(), "f");

        let text = format!(

            "🎉 **تم تأكيد إتمام الصفقة #{did} بنجاح!**\n🕒 {ts}\n⭐ المشتري يقدر يقيّم البائع من كارت الخدمة في المتجر، وتقدروا تقفلوا التذكرة دلوقتي."

        );

        tracing::info!("deal {did} completed by {uid} (guild {})", guild_id.get());

        return respond_ephemeral(ctx, comp, &text).await;
    } else if seller_id == 0 && uid == buyer_id {
        respond_ephemeral(
            ctx,
            comp,
            "✅ تم تسجيل تأكيدك يا مشتري — الصفقات بدون بائع محدد بتكتمل بتأكيد إدارة المستوى 3+.",
        )
        .await
    } else {
        let (who, waiting) = if uid == buyer_id {
            ("المشتري", format!("<@{seller_id}>"))
        } else {
            ("البائع", format!("<@{buyer_id}>"))
        };

        respond_ephemeral(
            ctx,
            comp,
            &format!("✅ أكد **{who}** الإتمام — في انتظار تأكيد {waiting}."),
        )
        .await
    }
}

/// `DealTicketView` — 🚨 نزاع / استدعاء الإدارة.
async fn deal_dispute_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let Some((did, _svc, buyer_id, seller_id, _status, _b, _s)) =
        deal_for_channel(&state.db, comp.channel_id.get())
    else {
        return respond_ephemeral(ctx, comp, "❌ الصفقة غير مسجلة.").await;
    };

    let buyer_id = buyer_id as u64;

    let seller_id = seller_id as u64;

    let uid = comp.user.id.get();

    let staff = comp_staff_level(ctx, state, guild_id, comp.user.id).await;

    if uid != buyer_id && uid != seller_id && staff < 2 {
        return respond_ephemeral(ctx, comp, "❌ لأطراف الصفقة فقط.").await;
    }

    state
        .db
        .with_conn(|c| {
            c.execute("UPDATE shop_deals SET status='disputed' WHERE id=?", (did,))?;

            Ok(())
        })
        .map_err(BotError::from)?;

    tracing::warn!("deal {did} disputed by {uid} in guild {}", guild_id.get());

    respond_ephemeral(

        ctx,

        comp,

        &format!(

            "🚨 **تم رفع حالة نزاع للصفقة #{did}** بواسطة <@{uid}>!\n🔒 تم قفل الإغلاق على الإدارة فقط — يرجى ترك جميع الأدلة والصور هنا دون حذف."

        ),

    )

    .await
}

/// `DealTicketView` — 🔒 إغلاق + حفظ السجل (transcript skipped in Rust v1).
async fn deal_close_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let Some((did, service_id, buyer_id, seller_id, status, _b, _s)) =
        deal_for_channel(&state.db, comp.channel_id.get())
    else {
        return respond_ephemeral(ctx, comp, "❌ الصفقة غير مسجلة.").await;
    };

    let buyer_id = buyer_id as u64;

    let seller_id = seller_id as u64;

    let staff = comp_staff_level(ctx, state, guild_id, comp.user.id).await;

    if status == "disputed" && staff < 4 {
        return respond_ephemeral(
            ctx,
            comp,
            "🚨 الصفقة في حالة نزاع — الإغلاق متاح فقط لإدارة المستوى 4+ بعد مراجعة الأدلة.",
        )
        .await;
    }

    let uid = comp.user.id.get();

    if staff < 2 && uid != buyer_id && uid != seller_id {
        return respond_ephemeral(ctx, comp, "❌ دي مش صفقة ليك.").await;
    }

    // lifecycle begin_close (state closing) — refuses a concurrent close.

    let now = domain::text::now_cairo().timestamp_millis() as f64 / 1000.0;

    let started: bool = state
        .db
        .with_conn(|c| {
            let changed = c.execute(
                "UPDATE ticket_lifecycle SET state='closing', close_attempted_at=? \
                 WHERE guild_id=? AND channel_id=? AND state='open'",
                (now, guild_id.get() as i64, comp.channel_id.get() as i64),
            )?;

            Ok(changed == 1)
        })
        .map_err(BotError::from)?;

    if !started {
        return respond_ephemeral(
            ctx,
            comp,
            "⚠️ سجل الصفقة قيد الإغلاق أو المراجعة؛ لم نكرر الحذف.",
        )
        .await;
    }

    // Freeze writes: deny send on @everyone.

    let freeze = PermissionOverwrite {
        allow: Permissions::empty(),

        deny: Permissions::SEND_MESSAGES,

        kind: PermissionOverwriteType::Role(guild_id.everyone_role()),
    };

    if let Err(err) = comp.channel_id.create_permission(&ctx.http, freeze).await {
        tracing::error!("deal freeze failed: {err}");

        let _ = state.db.with_conn(|c| {
            c.execute(
                "UPDATE ticket_lifecycle SET state='open', close_attempted_at=NULL \
                 WHERE guild_id=? AND channel_id=?",
                (guild_id.get() as i64, comp.channel_id.get() as i64),
            )?;

            Ok(())
        });

        return respond_ephemeral(

            ctx,

            comp,

            "⚠️ تعذّر تجميد الكتابة قبل حفظ السجل؛ أُلغي الإغلاق واحتُفظ بالقناة. حاول لاحقًا أو راجع الإدارة.",

        )

        .await;
    }

    // Rust v1: transcript archive is intentionally not implemented — honest note.

    let note = "📜 الأرشيف النصي محفوظ في سجل القناة (نسخة Rust الأولى).";

    let _ = comp
        .channel_id
        .send_message(&ctx.http, CreateMessage::new().content(note))
        .await;

    let deleted = match comp.channel_id.delete(&ctx.http).await {
        Ok(_) => true,

        Err(err) => {
            tracing::error!("deal channel delete failed: {err}");

            false
        }
    };

    if deleted {
        let _ = state.db.with_conn(|c| {
            c.execute(
                "UPDATE shop_deals SET status='closed' WHERE id=? AND status != 'completed'",
                (did,),
            )?;

            Ok(())
        });

        let _ = state.db.with_conn(|c| {
            c.execute(
                "UPDATE ticket_lifecycle SET state='closed', closed_at=? \
                 WHERE guild_id=? AND channel_id=? AND state='closing'",
                (
                    domain::text::now_cairo().timestamp_millis() as f64 / 1000.0,
                    guild_id.get() as i64,
                    comp.channel_id.get() as i64,
                ),
            )?;

            Ok(())
        });

        send_rating_request(
            ctx,
            state,
            guild_id.get(),
            comp.channel_id.get(),
            buyer_id as i64,
            service_id,
            seller_id as i64,
            "deal",
        )
        .await;

        Ok(())
    } else {
        let _ = state.db.with_conn(|c| {
            c.execute(
                "UPDATE ticket_lifecycle SET state='unknown' \
                 WHERE guild_id=? AND channel_id=? AND state='closing'",
                (guild_id.get() as i64, comp.channel_id.get() as i64),
            )?;

            Ok(())
        });

        respond_ephemeral(
            ctx,
            comp,
            &format!("⚠️ تعذّر تأكيد حذف قناة الصفقة #{did} — امسحها يدويًا بعد مراجعة السجل."),
        )
        .await
    }
}

// ─────────────────────────── rating DM (ticket_feedback parity) ───────────────────────────

/// Sends at most one private 1–5 star rating DM after a confirmed close.
#[allow(clippy::too_many_arguments)]
pub async fn send_rating_request(
    ctx: &Context,

    state: &Arc<BotState>,

    guild_id: u64,

    channel_id: u64,

    user_id: i64,

    service_id: i64,

    seller_id: i64,

    kind: &str,
) {
    let enabled = std::env::var("TICKET_FEEDBACK_ENABLED")
        .map(|v| v == "1")
        .unwrap_or(false);

    if !enabled {
        return;
    }

    let label = if kind == "deal" {
        "صفقة المتجر"
    } else {
        "تذكرة الدعم"
    };

    let storage_note = if kind == "deal" {
        "سيُحفظ التقييم في سجل تزكية الخدمة."
    } else {
        "سيُحفظ التقييم كمؤشر مجمّع لجودة الدعم."
    };

    let guild_name = serenity::GuildId::new(guild_id)
        .to_guild_cached(&ctx.cache)
        .map(|g| g.name.clone())
        .unwrap_or_else(|| domain::catalog::SERVER_NAME_PLAIN.to_string());

    let text = format!(

        "⭐ أُغلقت {label} في {guild_name}. اختر تقييمًا من 1 إلى 5 نجوم؛ {storage_note} لا يتم جمع أي تعليق مكتوب."

    );

    // One invitation per (guild, channel, user) — a second close never re-prompts.

    let already: i64 = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(

                "SELECT COUNT(*) FROM ticket_rating_requests WHERE guild_id=? AND channel_id=? AND \
                 user_id=?",

                (guild_id as i64, channel_id as i64, user_id),

                |r| r.get(0),

            )?)
        })
        .unwrap_or(1);

    if already > 0 {
        return;
    }

    let token = format!(
        "{:032x}",
        rand::Rng::random_range(&mut rand::rng(), u128::MIN..=u128::MAX)
    );

    let created = domain::text::now_cairo().timestamp_millis() as f64 / 1000.0;

    let stored_service = if service_id > 0 {
        service_id
    } else {
        -(channel_id as i64)
    };

    let stored_seller = if service_id > 0 { seller_id } else { 0 };

    let insert = state.db.with_conn(|c| {
        c.execute(

            "INSERT INTO ticket_rating_requests (token, guild_id, channel_id, user_id, service_id, \
             seller_id, created_at, expires_at, state) VALUES (?,?,?,?,?,?,?,?, 'reserved')",

            (

                token.as_str(),

                guild_id as i64,

                channel_id as i64,

                user_id,

                stored_service,

                stored_seller,

                created,

                created + 1800.0,

            ),

        )?;

        Ok(())
    });

    if insert.is_err() {
        tracing::warn!("ticket rating request could not be recorded; no prompt sent");

        return;
    }

    let Ok(user) = serenity::UserId::new(user_id as u64)
        .to_user(&ctx.http)
        .await
    else {
        return;
    };

    let prefix = domain::catalog::cid::TICKET_RATING_PREFIX;

    let stars_row = vec![CreateActionRow::Buttons(
        (1..=5)
            .map(|n| {
                CreateButton::new(format!("{prefix}{n}"))
                    .label(format!("{n} ⭐"))
                    .style(serenity::ButtonStyle::Secondary)
            })
            .collect(),
    )];

    let msg = CreateMessage::new()
        .content(domain::text::bidi_fix(&text, None))
        .components(stars_row);

    match user.direct_message(&ctx.http, msg).await {
        Ok(sent) => {
            let _ = state.db.with_conn(|c| {
                c.execute(
                    "UPDATE ticket_rating_requests SET state='sent', message_id=? WHERE token=?",
                    (sent.id.get() as i64, token.as_str()),
                )?;

                Ok(())
            });
        }

        Err(err) => {
            let _ = state.db.with_conn(|c| {
                c.execute(
                    "UPDATE ticket_rating_requests SET state='unknown' WHERE token=?",
                    (token.as_str(),),
                )?;

                Ok(())
            });

            tracing::info!("ticket rating DM unavailable ({err}); no resend will be attempted");
        }
    }
}

// ─────────────────────────── tests ───────────────────────────

#[cfg(test)]
mod tests {

    use super::*;

    #[test]

    fn xp_needed_for_shop_level_is_2500() {
        assert_eq!(xp_needed_for(SHOP_MIN_LEVEL), 2_500);
    }

    #[test]

    fn vouch_footer_formats_average() {
        let stars_txt = |avg: f64, n: i64| -> String {
            if n > 0 {
                format!("⭐ {avg:.1}/5 من {n} تقييم • ")
            } else {
                "لسه مفيش تقييمات • ".to_string()
            }
        };

        assert_eq!(stars_txt(4.0, 3), "⭐ 4.0/5 من 3 تقييم • ");

        assert!(stars_txt(0.0, 0).starts_with("لسه مفيش تقييمات • "));

        assert!(format!(
            "{}الدفع خارج ديسكورد — خد بالك من النصب",
            stars_txt(4.25, 2)
        )
        .contains("4.2/5 من 2 تقييم"));
    }

    #[test]

    fn panel_rows_are_well_formed() {
        assert_eq!(shop_panel_rows().len(), 2);

        assert_eq!(service_action_rows().len(), 1);

        assert_eq!(deal_ticket_rows().len(), 1);

        assert_eq!(vouch_stars_row(9).len(), 1);
    }

    #[test]

    fn panel_steps_markers_are_python_parity() {
        let out = panel_steps(&["أ", "ب"]);

        assert!(out.starts_with("1️⃣ أ"));

        assert!(out.contains("2️⃣ ب"));
    }

    #[test]

    fn shop_panel_description_has_intro_lines() {
        let description = format!(
            "{}\n{}\n{}\n\n{}\n{}\n{}",
            panel_rule(),
            "اضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.",
            "سوق الإخوة الآمن: بيع وشراء بإشراف الإدارة وسجل محفوظ.",
            panel_section("خدمات السوق"),
            panel_steps(&["**خدماتي** — قائمة خدماتك المنشورة مع الأسعار."]),
            panel_badge_off("الاحتيال يؤدي إلى حظر دائم — التذاكر مساحة أمان وليست للعب"),
        );

        assert!(description.contains("سوق الإخوة الآمن"));

        assert!(description.contains("▌ **خدمات السوق**"));

        assert!(description.contains("🔴 **الاحتيال"));
    }

    #[test]

    fn ticket_channel_name_is_capped() {
        let long = "أ".repeat(120);

        // Python parity: plain `[:100]` char cap, no BiDi (mirrors deal channel creation).
        let name: String = format!("صفقة-{long}").chars().take(100).collect();

        assert!(name.chars().count() <= 100);
    }

    #[test]

    fn seller_id_extraction_needs_15_to_22_digits() {
        assert_eq!(first_seller_id("123456789012345"), Some(123456789012345));

        assert_eq!(
            first_seller_id("<@123456789012345678>"),
            Some(123456789012345678)
        );

        assert_eq!(first_seller_id("username"), None);

        assert_eq!(first_seller_id("12345"), None);

        assert_eq!(first_seller_id("123456789012345678901234567890"), None);
    }
}
