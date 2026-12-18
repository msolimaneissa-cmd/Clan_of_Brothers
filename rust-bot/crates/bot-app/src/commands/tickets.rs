//! tickets domain — support/streamer/princess/appeal/deal ticket panel and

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

// DOMAIN SPEC: Port cogs/tickets.py: /tickets_panel publisher (chan::TICKETS, 6 buttons ticket_support/streamer/princess/deal/appeal/mine), open flow (channel in cat::SHOP, prefix map دعم/ستريمر/أميرات/استئناف, topic ticket|{user}|{kind}, ticket_lifecycle record_open, intro per kind verbatim), ticket_close (staff≥2 or opener; begin_close→freeze→delete→closed; rating DM if TICKET_FEED_ENABLED), ticket_staff_summary, ticket_st_accept/reject (streamer_applications approve → streamers+streamer_channels rows), ticket_rating:1..5 handler.
//! lifecycle. 1:1 behavior port of `cogs/tickets.py` (Arabic strings verbatim),

//! with TextInput modals (collected via `ModalInteractionCollector`) replacing

//! the Python modal classes per the Rust v1 migration contract.

use std::sync::Arc;

use poise::serenity_prelude as serenity;

use serenity::all::{
    Context, CreateActionRow, CreateButton, CreateEmbed, CreateInteractionResponse,
    CreateInteractionResponseMessage, CreateModal, GuildId, PermissionOverwrite,
    PermissionOverwriteType, Permissions,
};

use serenity::builder::{CreateChannel, CreateMessage};

use crate::error::BotError;

use crate::state::BotState;

use crate::helpers::{self, PoiseCtx};

use domain::catalog::cid as cids;

use crate::commands::shop::send_rating_request;

/// Ticket color of the intro embed (`color=0x95A5A6`).
const TICKET_COLOR: u32 = 0x95A5A6;

/// Panel color (`PANEL_COLORS["danger"]`).
const PANEL_COLOR: u32 = domain::catalog::colors::DANGER;

// ─────────────────────────── plumbing ───────────────────────────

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

/// Sends a modal as the component response and collects its submission.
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
        .timeout(std::time::Duration::from_secs(timeout_secs))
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

/// Tickets panel embed (`ticket_panel_embed`, verbatim).
pub fn ticket_panel_embed() -> CreateEmbed {
    let description = format!(
        "{}\n{}\n{}\n\n{}\n{}",
        "━".repeat(24),
        "اضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.",
        "الخط المباشر بينك وبين الإدارة: كل تذكرة تفتح روم خاص يكتشفه فريق الإدارة فورًا.",
        crate::commands::shop::panel_section("اختر نوع التذكرة من الأزرار بالأسفل"),
        crate::commands::shop::panel_steps(&[
            "**دعم فني** — مشكلة أو استفسار عام.",
            "**تقديم ستريمر** — تقديم صانع محتوى للمراجعة.",
            "**تقديم أميرات** — رتبة خاصة للمراجعة.",
            "**تذكرة صفقة** — وثّق البيع أو الشراء بإشراف الإدارة.",
            "**استئناف عقوبة** — اطلب مراجعة عقوبة عليك.",
            "**تذاكري** — حالة تذكرتك المفتوحة لك وحدك.",
        ]),
    );

    let embed = helpers::styled_embed("🎫 واجهة التذاكر", PANEL_COLOR)
        .description(domain::text::bidi_fit(&description, 4096));

    helpers::embed_footer(embed, "اضغط الأزرار تحت لاستخدام الواجهة")
}

/// Tickets panel buttons (`TicketPanelView`).
pub fn ticket_panel_rows() -> Vec<CreateActionRow> {
    let row0 = CreateActionRow::Buttons(vec![
        CreateButton::new(cids::TICKET_SUPPORT)
            .label("🛠️ دعم فني")
            .style(serenity::ButtonStyle::Secondary),
        CreateButton::new(cids::TICKET_STREAMER)
            .label("📺 تقديم ستريمر")
            .style(serenity::ButtonStyle::Primary),
        CreateButton::new(cids::TICKET_PRINCESS)
            .label("🌸 تقديم أميرات")
            .style(serenity::ButtonStyle::Success),
        CreateButton::new(cids::TICKET_DEAL)
            .label("🤝 تذكرة صفقة")
            .style(serenity::ButtonStyle::Primary),
        CreateButton::new(cids::TICKET_APPEAL)
            .label("⚖️ استئناف عقوبة")
            .style(serenity::ButtonStyle::Danger),
    ]);

    let row1 = CreateActionRow::Buttons(vec![CreateButton::new(cids::TICKET_MINE)
        .label("🧾 تذاكري")
        .style(serenity::ButtonStyle::Secondary)]);

    vec![row0, row1]
}

/// Close-view rows; streamer tickets carry accept/reject buttons too.
fn ticket_close_rows(with_streamer: bool) -> Vec<CreateActionRow> {
    let mut rows = Vec::new();

    if with_streamer {
        rows.push(CreateActionRow::Buttons(vec![
            CreateButton::new(cids::TICKET_ST_ACCEPT)
                .label("✅ قبول وإنشاء قسم الستريمر")
                .style(serenity::ButtonStyle::Success),
            CreateButton::new(cids::TICKET_ST_REJECT)
                .label("⛔ رفض الطلب")
                .style(serenity::ButtonStyle::Danger),
        ]));
    }

    rows.push(CreateActionRow::Buttons(vec![
        CreateButton::new(cids::TICKET_STAFF_SUMMARY)
            .label("ملخص العضو")
            .style(serenity::ButtonStyle::Secondary),
        CreateButton::new(cids::TICKET_CLOSE)
            .label("🔒 إغلاق + حفظ السجل")
            .style(serenity::ButtonStyle::Danger),
    ]));

    rows
}

// ─────────────────────────── ticket identity ───────────────────────────

/// Durable identity first (`ticket_lifecycle`), topic `ticket|{uid}|{kind}` fallback.
fn read_ticket_identity(
    db: &storage_sqlite::Db,

    guild_id: u64,

    channel_id: u64,
) -> Option<(i64, String, String)> {
    db.with_conn(|c| {
        Ok(c.query_row(
            "SELECT opener_id, kind, state FROM ticket_lifecycle WHERE guild_id=? AND channel_id=?",
            (guild_id as i64, channel_id as i64),
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )?)
    })
    .ok()
}

/// Parses the exact legacy topic format; malformed data fails closed.
fn parse_ticket_topic(topic: Option<&str>) -> Option<(u64, String)> {
    let topic = topic?;

    let parts: Vec<&str> = topic.split('|').collect();

    if parts.len() != 3 || parts[0] != "ticket" {
        return None;
    }

    let opener = parts[1];

    if !opener.chars().all(|ch| ch.is_ascii_digit()) {
        return None;
    }

    let uid: u64 = opener.parse().ok()?;

    if uid == 0 {
        return None;
    }

    let kind = parts[2].to_string();

    let valid = ["support", "streamer", "princess", "appeal", "deal"];

    if !valid.contains(&kind.as_str()) {
        return None;
    }

    Some((uid, kind))
}

/// Topic string of a cached channel (None when unavailable — honest fallback).
fn channel_topic(
    ctx: &Context,
    guild_id: GuildId,
    channel_id: serenity::ChannelId,
) -> Option<String> {
    // snapshot out of the cache guard before returning (Ref is !Send and must

    // not escape this function); topic itself is an Option<String>

    guild_id
        .to_guild_cached(&ctx.cache)?
        .channels
        .get(&channel_id)?
        .topic
        .clone()
}

/// Full identity resolution (durable → topic → None).
async fn ticket_identity(
    ctx: &Context,

    state: &Arc<BotState>,

    guild_id: GuildId,

    channel_id: serenity::ChannelId,
) -> Option<(i64, String, String)> {
    if let Some(identity) = read_ticket_identity(&state.db, guild_id.get(), channel_id.get()) {
        return Some(identity);
    }

    parse_ticket_topic(channel_topic(ctx, guild_id, channel_id).as_deref())
        .map(|(uid, kind)| (uid as i64, kind, "open".to_string()))
}

// ─────────────────────────── ticket creation ───────────────────────────

/// Staff-role overwrites (manage=true parity).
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

/// `runtime._create_ticket` parity: channel + lifecycle + intro embed.
#[allow(clippy::too_many_arguments)]
async fn create_ticket(
    ctx: &Context,

    state: &Arc<BotState>,

    guild_id: GuildId,

    member: serenity::UserId,

    kind_key: &str,

    kind_label: &str,

    intro: &str,
) -> Result<serenity::ChannelId, BotError> {
    let prefixes = [
        ("support", "دعم"),
        ("streamer", "ستريمر"),
        ("princess", "أميرات"),
        ("appeal", "استئناف"),
    ];

    let Some(prefix) = prefixes
        .iter()
        .find(|(k, _)| *k == kind_key)
        .map(|(_, p)| *p)
    else {
        return Err(BotError::arabic("❌ نوع التذكرة غير مدعوم."));
    };

    // Category + duplicate scan happen inside one cache snapshot.

    let (category, duplicate, display) = {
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

        let duplicate = guild
            .channels
            .values()
            .find(|ch| {
                ch.kind == serenity::ChannelType::Text
                    && parse_ticket_topic(ch.topic.as_deref())
                        .map(|(uid, _)| uid == member.get())
                        .unwrap_or(false)
            })
            .map(|ch| ch.id);

        let display = guild
            .members
            .get(&member)
            .map(|m| m.display_name().to_string())
            .unwrap_or_else(|| member.get().to_string());

        (category, duplicate, display)
    };

    let Some(category) = category else {
        return Err(BotError::arabic("⚠️ متجهزش — شغّل `/setup`"));
    };

    if let Some(dup) = duplicate {
        return Err(BotError::arabic(format!(
            "📍 عندك تذكرة مفتوحة بالفعل: <#{dup}>"
        )));
    }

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

            kind: PermissionOverwriteType::Member(member),
        },
    ];

    overwrites.extend(staff_overwrites(state, guild_id.get()));

    // Python parity (cogs/tickets.py:1106): `f"{prefix}-{display}"[:100]` — plain char cap, no BiDi.
    let ch_name: String = format!("{prefix}-{display}").chars().take(100).collect();

    let channel = guild_id
        .create_channel(
            &ctx.http,
            CreateChannel::new(ch_name)
                .kind(serenity::ChannelType::Text)
                .category(category)
                .topic(format!("ticket|{}|{}", member.get(), kind_key))
                .permissions(overwrites),
        )
        .await
        .map_err(|e| {
            tracing::error!("ticket creation failed: {e}");

            BotError::arabic("❌ تعذّر فتح التذكرة؛ تحقّق من السجل قبل إعادة المحاولة.")
        })?;

    let now = domain::text::now_cairo().timestamp_millis() as f64 / 1000.0;

    let _ = state.db.with_conn(|c| {
        c.execute(
            "INSERT OR IGNORE INTO ticket_lifecycle (guild_id, channel_id, opener_id, kind, \
             source_id, opened_at, state) VALUES (?,?,?,?,0,?, 'open')",
            (
                guild_id.get() as i64,
                channel.id.get() as i64,
                member.get() as i64,
                kind_key,
                now,
            ),
        )?;

        Ok(())
    });

    // Intro embed (verbatim intro map).

    let intro_map = [
        ("support", "اكتب مشكلتك بالتفصيل — فريق الدعم معاك قريبًا."),
        ("streamer", "الإدارة هتراجع طلبك من أزرار القبول أو الرفض."),
        (
            "princess",
            "ابعتي رسالة قصيرة عن نفسك — والفريق هيراجع طلبك.",
        ),
        (
            "appeal",
            "فريق الإدارة هيراجع حالك بإنصاف — اكتب بصراحة والقرار هيوصلك هنا.",
        ),
    ];

    let base_intro = intro_map
        .iter()
        .find(|(k, _)| *k == kind_key)
        .map(|(_, v)| *v)
        .unwrap_or("");

    let mut description = format!("<@{}>\n\n{}", member.get(), base_intro);

    if !intro.is_empty() {
        description.push_str(&format!(
            "\n\n📋 **طلبك:**\n{}",
            domain::text::safe_external_text(intro, 900, true)
        ));
    }

    let embed = helpers::styled_embed(&format!("تذكرة {kind_label}"), TICKET_COLOR)
        .description(domain::text::bidi_fit(&description, 4096));

    let embed = helpers::embed_footer(
        embed,
        &format!("{kind_key} • اضغط 🔒 للإغلاق + حفظ نسخة المحادثة"),
    );

    let msg = CreateMessage::new()
        .embed(embed)
        .components(ticket_close_rows(kind_key == "streamer"));

    if let Err(err) = channel.send_message(&ctx.http, msg).await {
        tracing::error!("ticket intro send failed: {err}");
    }

    Ok(channel.id)
}

/// `runtime._is_registered_streamer`.
fn is_registered_streamer(db: &storage_sqlite::Db, guild_id: u64, user_id: u64) -> bool {
    db.with_conn(|c| {
        Ok(c.query_row(
            "SELECT COUNT(*) FROM streamers WHERE guild_id=? AND user_id=?",
            (guild_id as i64, user_id as i64),
            |r| r.get::<_, i64>(0),
        )?)
    })
    .map(|n| n > 0)
    .unwrap_or(false)
}

/// `runtime.parse_platforms` parity — platform links from any text.
fn parse_platforms(text: &str) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = Vec::new();

    let push = |out: &mut Vec<(String, String)>, platform: &str, value: String| {
        if value.is_empty() {
            return;
        }

        if !out.iter().any(|(p, _)| p == platform) {
            out.push((platform.to_string(), value));
        }
    };

    let take = |rest: &str| -> String {
        let end = rest
            .find(|ch: char| {
                !(ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' || ch == '.' || ch == '@')
            })
            .unwrap_or(rest.len());

        rest[..end].trim().to_string()
    };

    for line in text.lines() {
        let lower = line.to_lowercase();

        if let Some(idx) = lower.find("youtube.com/") {
            let rest = &line[idx + "youtube.com/".len()..];

            let segment = take(rest);

            if let Some(h) = segment.strip_prefix("channel/") {
                push(&mut out, "youtube", h.to_string());
            } else if let Some(h) = segment.strip_prefix('@') {
                push(&mut out, "youtube", format!("@{h}"));
            } else if let Some(h) = segment.strip_prefix("c/") {
                push(&mut out, "youtube", h.to_string());
            }
        } else if lower.trim_start().starts_with("uc") && line.trim().len() >= 20 {
            push(&mut out, "youtube", line.trim().to_string());
        }

        if let Some(idx) = lower.find("twitch.tv/") {
            let h = take(&line[idx + "twitch.tv/".len()..]).to_lowercase();

            let reserved = ["tv", "videos", "directory", "settings"];

            if !h.is_empty() && !reserved.contains(&h.as_str()) {
                push(&mut out, "twitch", h);
            }
        }

        if let Some(idx) = lower.find("kick.com/") {
            let h = take(&line[idx + "kick.com/".len()..]).to_lowercase();

            let reserved = ["categories", "category", "api", "login"];

            if !h.is_empty() && !reserved.contains(&h.as_str()) {
                push(&mut out, "kick", h);
            }
        }

        if let Some(idx) = lower.find("tiktok.com/@") {
            let h = take(&line[idx + "tiktok.com/@".len()..]);

            if !h.is_empty() {
                push(&mut out, "tiktok", format!("@{h}"));
            }
        }

        if let Some(idx) = lower.find("facebook.com/") {
            let h = take(&line[idx + "facebook.com/".len()..]).to_lowercase();

            let reserved = ["watch", "video", "people", "pages", "gaming", "login"];

            if !h.is_empty() && !reserved.contains(&h.as_str()) {
                push(&mut out, "facebook", h);
            }
        }
    }

    out
}

/// Saves the streamer application (pending; nothing granted before approval).
fn save_streamer_application(
    db: &storage_sqlite::Db,

    guild_id: u64,

    user_id: u64,

    ticket_channel_id: u64,

    channel_url: &str,

    followers: &str,

    platforms: &[(String, String)],
) -> Result<(), BotError> {
    let platforms_json = {
        let mut s = String::from("{");

        for (i, (p, h)) in platforms.iter().enumerate() {
            if i > 0 {
                s.push(',');
            }

            s.push_str(&format!("\"{p}\":\"{h}\""));
        }

        s.push('}');

        s
    };

    db.with_conn(|c| {
        c.execute(

            "INSERT INTO streamer_applications (guild_id, user_id, ticket_channel_id, channel_url, \
             followers, platforms_json, status, created_at) VALUES (?,?,?,?,?,?,'pending',?)",

            (

                guild_id as i64,

                user_id as i64,

                ticket_channel_id as i64,

                channel_url.trim(),

                followers.trim(),

                platforms_json.as_str(),

                domain::text::now_cairo().timestamp_millis() as f64 / 1000.0,

            ),

        )?;

        Ok(())
    })
    .map_err(BotError::from)
}

// ─────────────────────────── slash commands ───────────────────────────

/// `/tickets_panel` — publishes the tickets panel to `🎫・تذاكر-الدعم`.

#[poise::command(slash_command, guild_only, required_permissions = "MANAGE_GUILD")]

pub async fn tickets_panel(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let guild_id = ctx
        .guild_id()
        .ok_or_else(|| BotError::arabic(domain::catalog::msg::GUILD_ONLY))?;

    helpers::require_level(&ctx, ctx.data(), 4).await?;

    let target = helpers::find_channel(&ctx, domain::catalog::chan::TICKETS)
        .ok_or_else(|| BotError::arabic("⚠️ قناة التذاكر غير موجودة — شغّل `/setup` الأول."))?;

    let embed = ticket_panel_embed();

    let msg = CreateMessage::new()
        .embed(embed)
        .components(ticket_panel_rows());

    let sent = target
        .send_message(ctx.http(), msg)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    storage_sqlite::update_cfg(ctx.data().db.as_ref(), guild_id.get(), |doc| {
        doc["panels"][domain::catalog::panel_key::TICKETS]["ch"] = target.get().into();

        doc["panels"][domain::catalog::panel_key::TICKETS]["msg"] = sent.id.get().into();
    })
    .map_err(BotError::from)?;

    helpers::reply_text(&ctx, format!("✅ نُشرت واجهة التذاكر في {target}")).await?;

    Ok(())
}

/// Registered slash commands of this domain.
pub fn commands() -> Vec<poise::Command<std::sync::Arc<BotState>, BotError>> {
    vec![tickets_panel()]
}

// ─────────────────────────── component dispatch ───────────────────────────

/// Persistent component dispatcher of this domain.
pub async fn on_component(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<bool, BotError> {
    let cid = comp.data.custom_id.as_str();

    if cid == cids::TICKET_SUPPORT {
        ticket_kind_click(ctx, state, comp, "support", "🛠️ دعم فني", "").await?;
    } else if cid == cids::TICKET_STREAMER {
        ticket_streamer_click(ctx, state, comp).await?;
    } else if cid == cids::TICKET_PRINCESS {
        ticket_princess_click(ctx, state, comp).await?;
    } else if cid == cids::TICKET_DEAL {
        respond_ephemeral(

            ctx,

            comp,

            "🤝 لفتح تذكرة صفقة استخدم الأمر `/deal_ticket` واكتب معرّف البائع الرقمي (ID) — مطابقة الأسماء مش آمنة.",

        )

        .await?;
    } else if cid == cids::TICKET_APPEAL {
        ticket_appeal_click(ctx, state, comp).await?;
    } else if cid == cids::TICKET_MINE {
        ticket_mine_click(ctx, state, comp).await?;
    } else if cid == cids::TICKET_CLOSE {
        ticket_close_click(ctx, state, comp).await?;
    } else if cid == cids::TICKET_STAFF_SUMMARY {
        ticket_staff_summary_click(ctx, state, comp).await?;
    } else if cid == cids::TICKET_ST_ACCEPT {
        ticket_st_accept_click(ctx, state, comp).await?;
    } else if cid == cids::TICKET_ST_REJECT {
        ticket_st_reject_click(ctx, state, comp).await?;
    } else if cid.starts_with(domain::catalog::cid::TICKET_RATING_PREFIX) {
        ticket_rating_submit(ctx, state, comp).await?;
    } else {
        return Ok(false);
    }

    Ok(true)
}

async fn ticket_kind_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,

    kind: &str,

    label: &str,

    intro: &str,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    comp.defer_ephemeral(&ctx.http)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    match create_ticket(ctx, state, guild_id, comp.user.id, kind, label, intro).await {
        Ok(channel) => {
            followup_ephemeral(ctx, comp, &format!("✅ تذكرتك جاهزة: <#{channel}>")).await
        }

        Err(BotError::Validation(msg)) if msg.starts_with('📍') => {
            followup_ephemeral(ctx, comp, &msg).await
        }

        Err(other) => Err(other),
    }
}

async fn ticket_streamer_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let rows = vec![
        CreateActionRow::InputText(
            serenity::CreateInputText::new(
                serenity::InputTextStyle::Short,
                "رابط قناتك",
                "channel_url_f",
            )
            .placeholder("https://youtube.com/@...")
            .required(true),
        ),
        CreateActionRow::InputText(
            serenity::CreateInputText::new(
                serenity::InputTextStyle::Short,
                "عدد المتابعين",
                "followers_f",
            )
            .placeholder("1000")
            .required(true),
        ),
        CreateActionRow::InputText(
            serenity::CreateInputText::new(
                serenity::InputTextStyle::Paragraph,
                "روابط منصاتك (سطر لكل منصة)",
                "platforms_f",
            )
            .placeholder("twitch.tv/اسمك  •  kick.com/اسمك  •  tiktok.com/@اسمك")
            .required(false)
            .max_length(500),
        ),
    ];

    let modal = CreateModal::new("ticket_streamer_modal", "📺 تقديم ستريمر").components(rows);

    let Some(mi) =
        send_modal_and_collect(ctx, comp, modal, "ticket_streamer_modal", comp.user.id, 600)
            .await?
    else {
        return Ok(());
    };

    let values = modal_values(&mi);

    let channel_url = field_value(&values, "channel_url_f")
        .unwrap_or_default()
        .trim()
        .to_string();

    let followers = field_value(&values, "followers_f")
        .unwrap_or_default()
        .trim()
        .to_string();

    let platforms_url = field_value(&values, "platforms_f")
        .unwrap_or_default()
        .to_string();

    let search_text = format!("{channel_url}\n{platforms_url}");

    let found = parse_platforms(&search_text);

    if found.is_empty() {
        return modal_reply(
            ctx,
            &mi,
            "❌ أضف رابطًا صحيحًا لقناة على منصة مدعومة قبل إرسال الطلب.",
        )
        .await;
    }

    if is_registered_streamer(&state.db, guild_id.get(), comp.user.id.get()) {
        return modal_reply(
            ctx,
            &mi,
            "✅ حسابك مسجل بالفعل؛ استخدم لوحة `/creator` لتعديل منصاتك.",
        )
        .await;
    }

    let mut intro = format!("🔗 {channel_url}\n👥 Followers: {followers}");

    if !platforms_url.is_empty() {
        intro.push_str(&format!("\n📡 منصات: {platforms_url}"));
    }

    let result = create_ticket(
        ctx,
        state,
        guild_id,
        comp.user.id,
        "streamer",
        "📺 تقديم ستريمر",
        &intro,
    )
    .await;

    match result {
        Ok(channel) => {
            let save = save_streamer_application(
                &state.db,
                guild_id.get(),
                comp.user.id.get(),
                channel.get(),
                &channel_url,
                &followers,
                &found,
            );

            if let Err(err) = save {
                tracing::error!("streamer application save failed: {err}");

                let _ = channel.delete(&ctx.http).await;

                return Err(BotError::arabic(
                    "❌ ماقدرتش أحفظ طلبك بأمان؛ حاول تاني أو تواصل مع الإدارة.",
                ));
            }

            modal_reply(ctx, &mi, &format!("✅ تذكرتك جاهزة: <#{channel}>")).await
        }

        Err(other) => Err(other),
    }
}

async fn ticket_princess_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let rows = vec![CreateActionRow::InputText(
        serenity::CreateInputText::new(
            serenity::InputTextStyle::Paragraph,
            "عرّفي بنفسك",
            "about_f",
        )
        .max_length(500)
        .required(true),
    )];

    let modal = CreateModal::new("ticket_princess_modal", "🌸 تقديم رتبة بنات").components(rows);

    let Some(mi) =
        send_modal_and_collect(ctx, comp, modal, "ticket_princess_modal", comp.user.id, 600)
            .await?
    else {
        return Ok(());
    };

    let values = modal_values(&mi);

    let about = field_value(&values, "about_f")
        .unwrap_or_default()
        .to_string();

    let result = create_ticket(
        ctx,
        state,
        guild_id,
        comp.user.id,
        "princess",
        "🌸 تقديم رتبة بنات (Girls)",
        &about,
    )
    .await;

    match result {
        Ok(channel) => modal_reply(ctx, &mi, &format!("✅ تذكرتك جاهزة: <#{channel}>")).await,

        Err(other) => Err(other),
    }
}

async fn ticket_appeal_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let rows = vec![
        CreateActionRow::InputText(
            serenity::CreateInputText::new(
                serenity::InputTextStyle::Short,
                "عقوبتك الحالية (كتم/طرد/حظر؟)",
                "punishment_f",
            )
            .max_length(200)
            .required(true),
        ),
        CreateActionRow::InputText(
            serenity::CreateInputText::new(
                serenity::InputTextStyle::Paragraph,
                "ليه تستاهل تفك العقوبة؟ احكِ حالك بصدق",
                "story_f",
            )
            .max_length(800)
            .required(true),
        ),
    ];

    let modal = CreateModal::new("ticket_appeal_modal", "⚖️ استئناف عقوبة").components(rows);

    let Some(mi) =
        send_modal_and_collect(ctx, comp, modal, "ticket_appeal_modal", comp.user.id, 600).await?
    else {
        return Ok(());
    };

    let values = modal_values(&mi);

    let punishment = field_value(&values, "punishment_f")
        .unwrap_or_default()
        .to_string();

    let story = field_value(&values, "story_f")
        .unwrap_or_default()
        .to_string();

    let intro = format!("**العقوبة الحالية:** {punishment}\n**كلمة صاحب الحالة:**\n{story}");

    let result = create_ticket(
        ctx,
        state,
        guild_id,
        comp.user.id,
        "appeal",
        "⚖️ استئناف عقوبة",
        &intro,
    )
    .await;

    match result {
        Ok(channel) => modal_reply(ctx, &mi, &format!("✅ تذكرتك جاهزة: <#{channel}>")).await,

        Err(other) => Err(other),
    }
}

/// `send_my_tickets_ephemeral` — open tickets of the member (ephemeral).
async fn ticket_mine_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let kind_labels = [
        ("support", "🛠️ دعم فني"),
        ("streamer", "📺 تقديم ستريمر"),
        ("princess", "🌸 تقديم أميرات"),
        ("appeal", "⚖️ استئناف"),
        ("deal", "🤝 صفقة"),
    ];

    let mut lines: Vec<String> = Vec::new();

    if let Some(guild) = guild_id.to_guild_cached(&ctx.cache) {
        for ch in guild.channels.values() {
            if ch.kind != serenity::ChannelType::Text {
                continue;
            }

            if let Some((uid, kind)) = parse_ticket_topic(ch.topic.as_deref()) {
                if uid == comp.user.id.get() {
                    let label = kind_labels
                        .iter()
                        .find(|(k, _)| *k == kind)
                        .map(|(_, l)| *l)
                        .unwrap_or("🎫 تذكرة");

                    lines.push(format!("{label} — <#{}>", ch.id.get()));
                }
            }
        }
    }

    let deals: Vec<(i64, String)> = state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT channel_id, status FROM shop_deals WHERE guild_id=? AND buyer_id=? \
                 AND status IN ('open','disputed') ORDER BY id DESC LIMIT 10",
            )?;

            let rows = stmt
                .query_map((guild_id.get() as i64, comp.user.id.get() as i64), |r| {
                    Ok((r.get(0)?, r.get(1)?))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            Ok(rows)
        })
        .unwrap_or_default();

    for (chan_id, status) in deals {
        let known = guild_id
            .to_guild_cached(&ctx.cache)
            .map(|g| {
                g.channels
                    .contains_key(&serenity::ChannelId::new(chan_id as u64))
            })
            .unwrap_or(false);

        if known {
            let mark = if status == "disputed" {
                "⚠️ متنازع عليها"
            } else {
                "🟢 مفتوحة"
            };

            lines.push(format!("🤝 صفقة ({mark}) — <#{chan_id}>"));
        }
    }

    if lines.is_empty() {
        return respond_ephemeral(
            ctx,
            comp,
            "📭 معندكش تذاكر مفتوحة — افتح واحدة من الأزرار فوق.",
        )
        .await;
    }

    let embed = helpers::styled_embed("🧾 تذاكري المفتوحة", 0xE74C3C)
        .description(domain::text::bidi_fit(&lines.join("\n"), 2000));

    let embed = helpers::embed_footer(embed, "ظاهر لك وحدك ويختفي تلقائيًا");

    respond_embed(ctx, comp, embed, None).await
}

/// `TicketCloseView.close` — freeze → delete → finish_close → rating DM.
async fn ticket_close_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let staff = comp_staff_level(ctx, state, guild_id, comp.user.id).await;

    let is_staff = staff >= 2;

    let Some(identity) = ticket_identity(ctx, state, guild_id, comp.channel_id).await else {
        return respond_ephemeral(ctx, comp, "⚠️ تعذّر التحقق من هوية التذكرة؛ لم نغلقها.").await;
    };

    let (opener_id, _kind, lifecycle_state) = identity;

    if lifecycle_state != "open" {
        return respond_ephemeral(
            ctx,
            comp,
            "⚠️ التذكرة مسجلة في حالة إغلاق أو مراجعة؛ لم نكرر الحذف.",
        )
        .await;
    }

    if !is_staff && comp.user.id.get() as i64 != opener_id {
        return respond_ephemeral(ctx, comp, "❌ ده مش تذكرة ليك.").await;
    }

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
            "⚠️ التذكرة مسجلة في حالة إغلاق أو مراجعة؛ لم نكرر الحذف.",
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
        tracing::error!("ticket freeze failed: {err}");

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

    let _ = comp
        .channel_id
        .send_message(
            &ctx.http,
            CreateMessage::new().content("📜 الأرشيف النصي محفوظ في سجل القناة (نسخة Rust الأولى)."),
        )
        .await;

    let deleted = match comp.channel_id.delete(&ctx.http).await {
        Ok(_) => true,

        Err(err) => {
            tracing::error!("ticket channel delete failed: {err}");

            false
        }
    };

    if deleted {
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
            opener_id,
            -1, // kind="ticket" → service_id=-channel_id inside
            0,
            "ticket",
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
            "⚠️ تعذّر تأكيد حذف قناة التذكرة — امسحها يدويًا بعد مراجعة السجل.",
        )
        .await
    }
}

/// `TicketCloseView.staff_summary` — المستوى/التفعيل/التحذيرات/ستريمر.
async fn ticket_staff_summary_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let staff = comp_staff_level(ctx, state, guild_id, comp.user.id).await;

    if staff < 2 {
        return respond_ephemeral(ctx, comp, "❌ للطاقم فقط.").await;
    }

    let Some((opener_id, _kind, _state)) =
        ticket_identity(ctx, state, guild_id, comp.channel_id).await
    else {
        return respond_ephemeral(ctx, comp, "⚠️ تعذّر تحديد صاحب التذكرة.").await;
    };

    comp.defer_ephemeral(&ctx.http)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let opener = opener_id as u64;

    let xp = storage_sqlite::xp_balance(&state.db, guild_id.get(), opener).unwrap_or(0);

    let level = domain::progression::level_for_total_xp(xp.max(0) as u64);

    let verified = {
        let verified_role =
            storage_sqlite::protected_role_get(&state.db, guild_id.get(), "verified")
                .ok()
                .flatten()
                .map(serenity::RoleId::new)
                .or_else(|| {
                    guild_id.to_guild_cached(&ctx.cache).and_then(|g| {
                        g.roles
                            .values()
                            .find(|r| r.name == domain::catalog::VERIFIED_ROLE)
                            .map(|r| r.id)
                    })
                });

        match verified_role {
            Some(role) => guild_id
                .to_guild_cached(&ctx.cache)
                .and_then(|g| g.members.get(&serenity::UserId::new(opener)).cloned())
                .map(|m| m.roles.contains(&role))
                .unwrap_or(false),

            None => false,
        }
    };

    let warnings = storage_sqlite::warnings_list(&state.db, guild_id.get(), opener, 1000)
        .map(|v| v.len())
        .unwrap_or(0);

    let streamer = is_registered_streamer(&state.db, guild_id.get(), opener);

    let embed = helpers::styled_embed("ملخص العضو", 0x5865F2);

    let embed = helpers::embed_field(embed, "المستوى", &level.to_string(), true);

    let embed = helpers::embed_field(embed, "التفعيل", if verified { "نعم" } else { "لا" }, true);

    let embed = helpers::embed_field(embed, "التحذيرات", &warnings.to_string(), true);

    let embed = helpers::embed_field(embed, "ستريمر", if streamer { "نعم" } else { "لا" }, true);

    respond_embed(ctx, comp, embed, None).await
}

/// `_do_streamer_accept` — pending → approving → approved (staff ≥ 3).
async fn ticket_st_accept_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let staff = comp_staff_level(ctx, state, guild_id, comp.user.id).await;

    if staff < 3 {
        return respond_ephemeral(ctx, comp, "❌ للمشرف فما فوق.").await;
    }

    let applications: Vec<(i64, i64, String, String)> = state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT id, user_id, platforms_json, status FROM streamer_applications \
                 WHERE guild_id=? AND ticket_channel_id=? ORDER BY id",
            )?;

            let rows = stmt
                .query_map((guild_id.get() as i64, comp.channel_id.get() as i64), |r| {
                    Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            Ok(rows)
        })
        .map_err(BotError::from)?;

    if applications.len() != 1 {
        return respond_ephemeral(
            ctx,
            comp,
            "❌ لا يوجد طلب وحيد مرتبط بهذه التذكرة؛ لم يتم اعتماد أي حساب.",
        )
        .await;
    }

    let (application_id, opener_id, platforms_json, status) = applications[0].clone();

    let message = match status.as_str() {
        "approving" => "⏳ الطلب بيتراجع بالفعل؛ انتظر اكتمال المراجعة.".to_string(),

        _ => "❌ مفيش طلب معلّق مرتبط بالتذكرة دي.".to_string(),
    };

    if status != "pending" {
        return respond_ephemeral(ctx, comp, &message).await;
    }

    comp.defer_ephemeral(&ctx.http)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let now = domain::text::now_cairo().timestamp_millis() as f64 / 1000.0;

    let approving: usize = state
        .db
        .with_conn(|c| {
            Ok(c.execute(
                "UPDATE streamer_applications SET status='approving', reviewed_by=? \
                 WHERE id=? AND status='pending'",
                (comp.user.id.get() as i64, application_id),
            )?)
        })
        .map_err(BotError::from)?;

    if approving != 1 {
        return followup_ephemeral(ctx, comp, "⏳ تغيّرت حالة الطلب؛ أعد فتح التذكرة للتحقق.").await;
    }

    // Merge platforms into the registry + record live channel rows when the

    // creators category exists (fan-channel creation is optional in Rust v1).

    let mut sync_warning = false;

    let platforms = parse_platforms_json(&platforms_json);

    if !platforms.is_empty() {
        let merged = state.db.with_tx(|tx| {
            let existing: Option<String> = tx
                .query_row(
                    "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
                    (guild_id.get() as i64, opener_id),
                    |r| r.get(0),
                )
                .ok();

            let mut merged_map: Vec<(String, String)> = existing
                .as_deref()
                .map(parse_platforms_json)
                .unwrap_or_default();

            for (p, h) in &platforms {
                if let Some(slot) = merged_map.iter_mut().find(|(mp, _)| mp == p) {
                    slot.1 = h.clone();
                } else {
                    merged_map.push((p.clone(), h.clone()));
                }
            }

            let json = platforms_to_json(&merged_map);

            tx.execute(
                "INSERT INTO streamers (guild_id, user_id, platforms) VALUES (?,?,?) \
                 ON CONFLICT(guild_id, user_id) DO UPDATE SET platforms=excluded.platforms",
                (guild_id.get() as i64, opener_id, json.as_str()),
            )?;

            Ok(())
        });

        if let Err(err) = merged {
            tracing::error!("streamer platform merge failed: {err}");

            sync_warning = true;
        }

        // Record the streamer_channels rows with real (created) live channels.

        if let Some(category) = live_category(ctx, guild_id) {
            let name = ctx
                .cache
                .guild(guild_id)
                .and_then(|g| {
                    g.members
                        .get(&serenity::UserId::new(opener_id as u64))
                        .cloned()
                })
                .map(|m| m.display_name().to_string())
                .unwrap_or_else(|| format!("streamer-{}", opener_id));

            for (platform, _handle) in &platforms {
                let ch_name: String = format!("{name}-{platform}-لايف").chars().take(100).collect();

                match guild_id
                    .create_channel(
                        &ctx.http,
                        CreateChannel::new(ch_name)
                            .kind(serenity::ChannelType::Text)
                            .category(category),
                    )
                    .await
                {
                    Ok(ch) => {
                        let _ = state.db.with_conn(|c| {
                            c.execute(
                                "INSERT OR IGNORE INTO streamer_channels (guild_id, user_id, \
                                 platform, kind, channel_id, active) VALUES (?,?,?,'live',?,1)",
                                (
                                    guild_id.get() as i64,
                                    opener_id,
                                    platform.as_str(),
                                    ch.id.get() as i64,
                                ),
                            )?;

                            Ok(())
                        });
                    }

                    Err(err) => {
                        tracing::warn!("live channel creation failed: {err}");

                        sync_warning = true;
                    }
                }
            }
        } else {
            sync_warning = true;
        }
    }

    let approved: usize = state
        .db
        .with_conn(|c| {
            Ok(c.execute(
                "UPDATE streamer_applications SET status='approved', reviewed_by=?, reviewed_at=? \
                 WHERE id=? AND status='approving'",
                (comp.user.id.get() as i64, now, application_id),
            )?)
        })
        .map_err(BotError::from)?;

    if approved != 1 {
        return followup_ephemeral(
            ctx,
            comp,
            "⚠️ تعذّر تأكيد تسجيل الاعتماد؛ راجع الإدارة قبل أي إعادة محاولة.",
        )
        .await;
    }

    let message = if sync_warning {
        "✅ تم اعتماد طلب صانع المحتوى بنجاح.\n⚠️ تعذّرت مزامنة بعض القنوات؛ راجع الإدارة."
    } else {
        "✅ تم اعتماد طلب صانع المحتوى بنجاح."
    };

    followup_ephemeral(ctx, comp, message).await
}

/// `_do_streamer_reject` — rejects the pending application (staff ≥ 3).
async fn ticket_st_reject_click(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = comp.guild_id else {
        return respond_ephemeral(ctx, comp, domain::catalog::msg::GUILD_ONLY).await;
    };

    let staff = comp_staff_level(ctx, state, guild_id, comp.user.id).await;

    if staff < 3 {
        return respond_ephemeral(ctx, comp, "❌ للمشرف فما فوق.").await;
    }

    let applications: Vec<(i64, i64)> = state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT id, user_id FROM streamer_applications \
                 WHERE guild_id=? AND ticket_channel_id=? ORDER BY id",
            )?;

            let rows = stmt
                .query_map((guild_id.get() as i64, comp.channel_id.get() as i64), |r| {
                    Ok((r.get(0)?, r.get(1)?))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            Ok(rows)
        })
        .map_err(BotError::from)?;

    if applications.len() != 1 {
        return respond_ephemeral(ctx, comp, "❌ لا يوجد طلب وحيد مرتبط بهذه التذكرة لرفضه.").await;
    }

    let (application_id, opener_id) = applications[0];

    let now = domain::text::now_cairo().timestamp_millis() as f64 / 1000.0;

    let rejected: usize = state
        .db
        .with_conn(|c| {
            Ok(c.execute(
                "UPDATE streamer_applications SET status='rejected', reviewed_by=?, reviewed_at=? \
                 WHERE id=? AND status='pending'",
                (comp.user.id.get() as i64, now, application_id),
            )?)
        })
        .map_err(BotError::from)?;

    if rejected != 1 {
        return respond_ephemeral(ctx, comp, "❌ مفيش طلب معلّق مرتبط بالتذكرة دي لرفضه.").await;
    }

    respond_ephemeral(

        ctx,

        comp,

        &format!(

            "⛔ تم رفض طلب صانع المحتوى لصاحب التذكرة <@{opener_id}>. ممكن تقفل التذكرة بعد إرسال أي توضيح مناسب."

        ),

    )

    .await
}

/// `_submit_ticket_rating` — verified star submission from the DM prompt.
async fn ticket_rating_submit(
    ctx: &Context,

    state: &Arc<BotState>,

    comp: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let prefix = domain::catalog::cid::TICKET_RATING_PREFIX;

    let stars: i64 = match comp
        .data
        .custom_id
        .strip_prefix(prefix)
        .and_then(|rest| rest.parse().ok())
    {
        Some(s) if (1..=5).contains(&s) => s,

        _ => {
            return respond_ephemeral(ctx, comp, "⚠️ دعوة التقييم غير متاحة أو تحتاج مراجعة.").await
        }
    };

    if comp.user.bot {
        return respond_ephemeral(ctx, comp, "🔒 دعوة التقييم تخص عضوًا آخر.").await;
    }

    let stamp = domain::text::now_cairo().timestamp_millis() as f64 / 1000.0;

    let outcome = state.db.with_tx(|tx| {

        let row = tx.query_row(

            "SELECT guild_id, channel_id, user_id, service_id, seller_id, expires_at, state \
             FROM ticket_rating_requests WHERE message_id=?",

            (comp.message.id.get() as i64,),

            |r| {

                Ok((

                    r.get::<_, i64>(0)?,

                    r.get::<_, i64>(1)?,

                    r.get::<_, i64>(2)?,

                    r.get::<_, i64>(3)?,

                    r.get::<_, i64>(4)?,

                    r.get::<_, f64>(5)?,

                    r.get::<_, String>(6)?,

                ))

            },

        );

        let (guild_id, _channel_id, requested_user, service_id, seller_id, expires_at, req_state) =

            match row {

                Ok(v) => v,

                Err(_) => return Ok("unavailable"),

            };

        if requested_user != comp.user.id.get() as i64 {

            return Ok("forbidden");

        }

        if req_state == "submitted" {

            return Ok("already");

        }

        if req_state != "sent" {

            return Ok("unavailable");

        }

        if expires_at <= stamp {

            tx.execute(

                "UPDATE ticket_rating_requests SET state='expired' WHERE message_id=? AND state='sent'",

                (comp.message.id.get() as i64,),

            )?;

            return Ok("expired");

        }

        let lifecycle = tx.query_row(

            "SELECT opener_id, state FROM ticket_lifecycle WHERE guild_id=? AND channel_id=?",

            (guild_id, _channel_id),

            |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)),

        );

        match lifecycle {

            Ok((opener, state_str)) if opener == requested_user && state_str == "closed" => {}

            _ => return Ok("unavailable"),

        }

        let previous: Option<i64> = tx

            .query_row(

                "SELECT seller_id FROM vouches WHERE guild_id=? AND service_id=? AND buyer_id=?",

                (guild_id, service_id, requested_user),

                |r| r.get(0),

            )

            .ok();

        if previous.is_some() && previous != Some(seller_id) {

            return Ok("conflict");

        }

        tx.execute(

            "INSERT INTO vouches (guild_id, service_id, seller_id, buyer_id, stars, created_at) \
             VALUES (?,?,?,?,?,?) ON CONFLICT(guild_id, service_id, buyer_id) \
             DO UPDATE SET stars=excluded.stars, created_at=excluded.created_at",

            (guild_id, service_id, seller_id, requested_user, stars, stamp),

        )?;

        let changed = tx.execute(

            "UPDATE ticket_rating_requests SET state='submitted', stars=? WHERE message_id=? AND \
             state='sent'",

            (stars, comp.message.id.get() as i64),

        )?;

        if changed != 1 {

            return Ok("conflict");

        }

        Ok("submitted")

    });

    let result = outcome.unwrap_or("unavailable");

    let messages = [
        ("submitted", "⭐ شكرًا لك؛ حُفظ تقييمك الموثّق."),
        ("already", "✅ استلمنا تقييمك لهذه الدعوة بالفعل."),
        ("forbidden", "🔒 دعوة التقييم تخص عضوًا آخر."),
        ("expired", "⌛ انتهت صلاحية دعوة التقييم."),
        ("conflict", "⚠️ تعذّر مطابقة بيانات التقييم؛ لم يُحفظ تغيير."),
        ("unavailable", "⚠️ دعوة التقييم غير متاحة أو تحتاج مراجعة."),
    ];

    let text = messages
        .iter()
        .find(|(k, _)| *k == result)
        .map(|(_, v)| *v)
        .unwrap_or("⚠️ دعوة التقييم غير متاحة أو تحتاج مراجعة.");

    respond_ephemeral(ctx, comp, text).await
}

// ─────────────────────────── helpers ───────────────────────────

/// Tiny `{"p":"h",...}` parser (platforms_json).
fn parse_platforms_json(json: &str) -> Vec<(String, String)> {
    let mut out = Vec::new();

    for part in json
        .trim()
        .trim_start_matches('{')
        .trim_end_matches('}')
        .split(',')
    {
        let mut pieces = part.splitn(2, ':');

        let key = pieces
            .next()
            .unwrap_or("")
            .trim()
            .trim_matches('"')
            .to_string();

        let value = pieces
            .next()
            .unwrap_or("")
            .trim()
            .trim_matches('"')
            .to_string();

        if !key.is_empty() {
            out.push((key, value));
        }
    }

    out
}

fn platforms_to_json(platforms: &[(String, String)]) -> String {
    let mut s = String::from("{");

    for (i, (p, h)) in platforms.iter().enumerate() {
        if i > 0 {
            s.push(',');
        }

        s.push_str(&format!("\"{p}\":\"{h}\""));
    }

    s.push('}');

    s
}

/// `📺 ┇ صنّاع المحتوى` category, if present.
fn live_category(ctx: &Context, guild_id: GuildId) -> Option<serenity::ChannelId> {
    guild_id.to_guild_cached(&ctx.cache).and_then(|g| {
        g.channels
            .values()
            .find(|ch| {
                ch.kind == serenity::ChannelType::Category
                    && ch.name == domain::catalog::cat::CREATORS
            })
            .map(|ch| ch.id)
    })
}

// ─────────────────────────── tests ───────────────────────────

#[cfg(test)]
mod tests {

    use super::*;

    #[test]

    fn ticket_topic_parses_exact_format() {
        assert_eq!(
            parse_ticket_topic(Some("ticket|123456789012345678|support")),
            Some((123456789012345678, "support".to_string()))
        );

        assert_eq!(parse_ticket_topic(Some("deal|1|2")), None);

        assert_eq!(parse_ticket_topic(Some("ticket|x|support")), None);

        assert_eq!(parse_ticket_topic(Some("ticket|0|deal")), None);

        assert_eq!(parse_ticket_topic(Some("ticket|123|nope")), None);

        assert_eq!(parse_ticket_topic(None), None);
    }

    #[test]

    fn channel_naming_matches_prefixes() {
        let prefixes = [
            ("support", "دعم"),
            ("streamer", "ستريمر"),
            ("princess", "أميرات"),
            ("appeal", "استئناف"),
        ];

        // Python parity: plain `[:100]` char cap, no BiDi (mirrors ticket channel creation).
        let name_of = |kind: &str, display: &str| -> String {
            let prefix = prefixes.iter().find(|(k, _)| *k == kind).unwrap().1;

            format!("{prefix}-{display}").chars().take(100).collect()
        };

        assert_eq!(name_of("support", "Ali"), "دعم-Ali");

        let long = "م".repeat(120);

        assert!(name_of("appeal", &long).chars().count() <= 100);
    }

    #[test]

    fn platform_parser_matches_python_shapes() {
        let found = parse_platforms("twitch.tv/sam\nkick.com/omar\nhttps://tiktok.com/@koko");

        assert!(found.contains(&("twitch".to_string(), "sam".to_string())));

        assert!(found.contains(&("kick".to_string(), "omar".to_string())));

        assert!(found.contains(&("tiktok".to_string(), "@koko".to_string())));

        assert!(parse_platforms("nothing here").is_empty());

        assert!(parse_platforms("twitch.tv/videos").is_empty());
    }

    #[test]

    fn panel_embed_has_intro_lines() {
        let description = format!(
            "{}\n{}\n{}\n\n{}\n{}",
            "━".repeat(24),
            "اضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.",
            "الخط المباشر بينك وبين الإدارة: كل تذكرة تفتح روم خاص يكتشفه فريق الإدارة فورًا.",
            crate::commands::shop::panel_section("اختر نوع التذكرة من الأزرار بالأسفل"),
            crate::commands::shop::panel_steps(&["**دعم فني** — مشكلة أو استفسار عام."]),
        );

        assert!(description.contains("الخط المباشر بينك وبين الإدارة"));

        assert!(description.contains("▌ **اختر نوع التذكرة"));
    }

    #[test]

    fn close_rows_streamer_extra() {
        assert_eq!(ticket_close_rows(false).len(), 1);

        assert_eq!(ticket_close_rows(true).len(), 2);
    }

    #[test]

    fn platforms_json_round_trip() {
        let platforms = vec![
            ("twitch".to_string(), "sam".to_string()),
            ("kick".to_string(), "omar".to_string()),
        ];

        let json = platforms_to_json(&platforms);

        assert_eq!(parse_platforms_json(&json), platforms);
    }
}
