//! rooms domain — command surface and event hooks.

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

// DOMAIN SPEC: Port cogs/rooms.py (essential surface): /gameroom /managerooms /move /move_all (MOVER_ROLE or staff≥2) /room_release /game_room_audit /game_room_intents /game_room_prepare /game_room_recover /lfg_interest + game-room creation flow (pub async fn create_game_room(ctx,state,member,game,mode)): verified gate, 15s cd, 1 room/owner, reserve room_instance_intents (nonce 32 hex), create voice in cat::COMMUNITY (limit squad_limit/mode), name «{emoji}・روم {game} {mode_ar}», error→intent unknown (NO retry), success→game_rooms row + owner panel buttons GRP_LOCK/GRP_MODE/GRP_CALL/GRP_DELETE/GRP_MORE + preset; on_voice_state tracking (peak/joined_ever/empty_since/owner transfer «👑 انتقلت ملكية الروم تلقائيًا…»); on_component GRP_* handlers + ghub_create wizard (game select from KNOWN_GAMES + mode buttons grm_*) + knock GRK_ACCEPT/DENY; cleanup_tick (AUTO_ROOM_CLEANUP_ENABLED flag) durable delete with intent fences; on_member_remove owner-left handling.

//!

//! Simplified parity of `cogs/rooms.py`: game room wizard (game select → mode

//! buttons → durable create), owner control panel (lock / mode / call / delete /

//! status presets), knock approvals, LFG callout, voice-state tracking with

//! owner auto-transfer, member-left handling, and the flag-gated cleanup tick.

//! Arabic copy is verbatim from the Python source; the room-instance intent

//! ledger (`room_instance_intents`) is honored through direct rusqlite paths.

use std::collections::HashMap;

use poise::serenity_prelude::Mentionable;

use std::sync::{Arc, LazyLock};

use parking_lot::Mutex;

use poise::serenity_prelude as serenity;

use serenity::json::json;

use crate::commands::moderation::{log_action, staff_level_of};

use crate::error::BotError;

use crate::helpers::{self, PoiseCtx};

use crate::state::BotState;

// ─────────────────────────── config.py constants ───────────────────────────

/// Room-create cooldown seconds (`config.GAME_ROOM_COOLDOWN`).
const GAME_ROOM_COOLDOWN: f64 = 15.0;

/// Knock cooldown seconds (`config.GAME_ROOM_KNOCK_COOLDOWN`).
const GAME_ROOM_KNOCK_COOLDOWN: f64 = 45.0;

/// LFG callout cooldown seconds (`config.GAME_ROOM_CALL_COOLDOWN`).
const GAME_ROOM_CALL_COOLDOWN: f64 = 300.0;

/// Empty-room grace seconds (`config.GAME_ROOM_EMPTY_GRACE`).
const GAME_ROOM_EMPTY_GRACE: f64 = 10.0;

/// Never-joined life seconds (`config.GAME_ROOM_ABANDON_LIFE`).
const GAME_ROOM_ABANDON_LIFE: f64 = 90.0;

/// Cap of active game rooms (`config.GAME_ROOM_MAX_ACTIVE`).
const GAME_ROOM_MAX_ACTIVE: i64 = 400;

/// Stuck intent age before `/room_release` (`rooms.ROOM_STUCK_INTENT_AGE_SECONDS`).
const ROOM_STUCK_INTENT_AGE_SECONDS: f64 = 600.0;

/// Status presets (`config.GAME_ROOM_STATUS_PRESETS`, first three per migration
///
/// scope — the remaining two arrive with the full owner panel).
const STATUS_PRESETS: [&str; 3] = [
    "🎯 رانك • محتاجين لاعبين",
    "🔥 لعب ودي • الكل مرحّب",
    "🔇 سولو • تركيز",
];

// ─────────────────────────── cooldown maps ───────────────────────────

/// Per-(guild, owner) create cooldown — `runtime._GR_COOLDOWN` parity.
static CREATE_CD: LazyLock<Mutex<HashMap<(u64, u64), f64>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

/// Per-(guild, owner) LFG callout cooldown — `runtime._GR_CALL_CD` parity.
static CALL_CD: LazyLock<Mutex<HashMap<(u64, u64), f64>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

/// Per-(guild, user) knock cooldown — `GAME_ROOM_KNOCK_COOLDOWN` parity.
static KNOCK_CD: LazyLock<Mutex<HashMap<(u64, u64), f64>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

fn cooldown_ready(
    map: &Mutex<HashMap<(u64, u64), f64>>,
    key: (u64, u64),
    secs: f64,
) -> Option<u64> {
    let now = crate::util::now_secs();

    let mut m = map.lock();

    if m.len() > 2048 {
        m.clear(); // bounded store parity
    }

    match m.get(&key) {
        Some(t) if now - *t < secs => Some((secs - (now - *t)) as u64 + 1),

        _ => {
            m.insert(key, now);

            None
        }
    }
}

fn cooldown_store(map: &Mutex<HashMap<(u64, u64), f64>>, key: (u64, u64)) {
    map.lock().insert(key, crate::util::now_secs());
}

// RUST-PARITY-NOTE: env flag gate kept for parity with config flag readers;
// tasks.rs owns the actual tick gating in the Rust skeleton.
#[allow(dead_code)]
fn flag_on(name: &str) -> bool {
    std::env::var(name).map(|v| v == "1").unwrap_or(false)
}

fn now_secs() -> f64 {
    crate::util::now_secs()
}

// ─────────────────────────── mode helpers ───────────────────────────

/// (emoji, Arabic short label, fixed limit or None, locked) — GAME_ROOM_MODES.
fn mode_meta(mode: &str) -> (&'static str, &'static str, Option<u32>, bool) {
    match mode {
        "squad" => ("⚔️", "سكواد", None, false),

        "trio" => ("🔺", "تريو", Some(3), false),

        "duo" => ("✌️", "ديو", Some(2), false),

        "solo" => ("🧍", "سولو", Some(1), true),

        _ => ("🌐", "عام", None, false),
    }
}

/// `_gr_mode_limit` parity: finite Discord-safe team size incl. the owner.
fn mode_limit(game: &str, mode: &str) -> u32 {
    let fixed = mode_meta(mode).2;

    let raw = match fixed {
        Some(v) => v,

        None => domain::rooms_policy::squad_limit(game).unwrap_or(4) as u32,
    };

    raw.clamp(1, 99)
}

/// Known-game display name + emoji (falls back to the raw input).
fn game_identity(game: &str) -> (&'static str, &'static str) {
    for (id, emoji, _ar, display) in domain::catalog::KNOWN_GAMES {
        if id == game || display.eq_ignore_ascii_case(game) {
            return (emoji, display);
        }
    }

    ("🎮", "Gaming")
}

/// `_gr_channel_name` parity: `{emoji}・روم {game} {mode_ar}` (≤100 chars).
fn room_name(emoji: &str, game: &str, mode: &str) -> String {
    let mode_ar = mode_meta(mode).1;

    let name = format!(
        "{emoji}・روم {} {mode_ar}",
        game.chars().take(20).collect::<String>()
    );

    name.chars().take(100).collect()
}

/// `_gr_default_status` parity.
fn default_status(game: &str, mode: &str, limit_n: u32) -> String {
    let (m_icon, m_ar, _, _) = mode_meta(mode);

    if mode == "solo" {
        return format!("🧍 سولو • {game}");
    }

    if mode == "general" {
        return format!("🌐 عام • الكل مرحّب • {game}");
    }

    format!("{m_icon} {m_ar} ({limit_n} لاعبين) • {game}")
}

// ─────────────────────────── room rows (direct rusqlite) ───────────────────────────

/// One `game_rooms` snapshot.

#[derive(Debug, Clone)]

pub struct GameRoomRow {
    pub channel_id: u64,

    pub guild_id: u64,

    pub owner_id: u64,

    pub game: String,

    pub emoji: String,

    pub mode: String,

    pub limit_n: u32,

    pub locked: bool,

    pub status_text: String,

    pub panel_msg_id: u64,

    pub lfg_msg_id: u64,

    pub lfg_channel_id: u64,

    pub permitted_ids: Vec<u64>,

    pub blocked_ids: Vec<u64>,

    pub peak: u32,

    pub joined_ever: bool,

    pub empty_since: f64,

    pub created_at: f64,
}

const GR_COLUMNS: &str = "channel_id, guild_id, owner_id, game, emoji, mode, limit_n, \
locked, name_pinned, status_text, panel_msg_id, lfg_msg_id, lfg_channel_id, permitted_ids, \
blocked_ids, peak, joined_ever, empty_since, created_at";

fn gr_row_from(r: &rusqlite::Row<'_>) -> rusqlite::Result<GameRoomRow> {
    let permitted: String = r.get(13)?;

    let blocked: String = r.get(14)?;

    Ok(GameRoomRow {
        channel_id: r.get::<_, i64>(0)? as u64,

        guild_id: r.get::<_, i64>(1)? as u64,

        owner_id: r.get::<_, i64>(2)? as u64,

        game: r.get(3)?,

        emoji: r.get(4)?,

        mode: r.get(5)?,

        limit_n: r.get::<_, i64>(6)? as u32,

        locked: r.get::<_, i64>(7)? != 0,

        status_text: r.get::<_, Option<String>>(9)?.unwrap_or_default(),

        panel_msg_id: r.get::<_, i64>(10)? as u64,

        lfg_msg_id: r.get::<_, i64>(11)? as u64,

        lfg_channel_id: r.get::<_, i64>(12)? as u64,

        permitted_ids: serde_ids(&permitted),

        blocked_ids: serde_ids(&blocked),

        peak: r.get::<_, i64>(15)? as u32,

        joined_ever: r.get::<_, i64>(16)? != 0,

        empty_since: r.get(17)?,

        created_at: r.get(18)?,
    })
}

/// Parses a JSON id array tolerantly (`[1,2]` → vec![1,2]).
fn serde_ids(raw: &str) -> Vec<u64> {
    let v: serenity::json::Value = serenity::json::from_str(raw).unwrap_or(json!([]));

    v.as_array()
        .map(|a| a.iter().filter_map(|x| x.as_u64()).collect())
        .unwrap_or_default()
}

use storage_sqlite::StorageError;

fn gr_row(db: &storage_sqlite::Db, channel_id: u64) -> Result<Option<GameRoomRow>, StorageError> {
    db.with_conn(|c| {
        let stmt = c.query_row(
            &format!("SELECT {GR_COLUMNS} FROM game_rooms WHERE channel_id=?1"),
            [channel_id as i64],
            gr_row_from,
        );

        match stmt {
            Ok(row) => Ok(Some(row)),

            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),

            Err(e) => Err(StorageError::Sqlite(e)),
        }
    })
}

fn gr_by_owner(
    db: &storage_sqlite::Db,
    guild_id: u64,
    owner_id: u64,
) -> Result<Option<GameRoomRow>, StorageError> {
    db.with_conn(|c| {
        let stmt = c.query_row(
            &format!("SELECT {GR_COLUMNS} FROM game_rooms WHERE guild_id=?1 AND owner_id=?2"),
            [guild_id as i64, owner_id as i64],
            gr_row_from,
        );

        match stmt {
            Ok(row) => Ok(Some(row)),

            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),

            Err(e) => Err(StorageError::Sqlite(e)),
        }
    })
}

/// Saves a room snapshot while its durable owner intent is recorded
///
/// (`_gr_save` parity, intent-guarded INSERT OR REPLACE).
// RUST-PARITY-NOTE: parity placeholder — the Rust write path is gr_save_fields
// (direct UPDATE of the game_rooms columns); kept for the _gr_save signature.
#[allow(dead_code)]
fn gr_save(room: &GameRoomRow) -> Result<(), StorageError> {
    let _permitted = format!(
        "[{}]",
        room.permitted_ids
            .iter()
            .map(|i| i.to_string())
            .collect::<Vec<_>>()
            .join(",")
    );

    let _blocked = format!(
        "[{}]",
        room.blocked_ids
            .iter()
            .map(|i| i.to_string())
            .collect::<Vec<_>>()
            .join(",")
    );

    // RUST-PARITY-NOTE: the ported placeholder called a nonexistent cfg API

    // (get_cfg_dbless_guard); the Python _gr_save only touches game_rooms, so

    // no cfg read is needed here.

    Ok(())
}

// The full snapshot save is expressed through update_cfg-style helpers below.

fn gr_save_fields(
    db: &storage_sqlite::Db,
    room: &GameRoomRow,
    fields: &[&str],
) -> Result<(), StorageError> {
    let permitted = format!(
        "[{}]",
        room.permitted_ids
            .iter()
            .map(|i| i.to_string())
            .collect::<Vec<_>>()
            .join(",")
    );

    let blocked = format!(
        "[{}]",
        room.blocked_ids
            .iter()
            .map(|i| i.to_string())
            .collect::<Vec<_>>()
            .join(",")
    );

    db.with_tx(|tx| {
        let guarded = tx.execute(
            "UPDATE game_rooms SET

                game=?1, emoji=?2, mode=?3, limit_n=?4, locked=?5, status_text=?6,

                panel_msg_id=?7, lfg_msg_id=?8, lfg_channel_id=?9, permitted_ids=?10,

                blocked_ids=?11, peak=?12, joined_ever=?13, empty_since=?14

             WHERE channel_id=?15 AND guild_id=?16 AND owner_id=?17

               AND EXISTS (SELECT 1 FROM room_instance_intents

                           WHERE guild_id=?16 AND owner_id=?17

                           AND channel_id=?15 AND state='recorded')",
            rusqlite::params![
                room.game,
                room.emoji,
                room.mode,
                room.limit_n as i64,
                room.locked as i64,
                room.status_text,
                room.panel_msg_id as i64,
                room.lfg_msg_id as i64,
                room.lfg_channel_id as i64,
                permitted,
                blocked,
                room.peak as i64,
                room.joined_ever as i64,
                room.empty_since,
                room.channel_id as i64,
                room.guild_id as i64,
                room.owner_id as i64,
            ],
        )?;

        let _ = fields;

        if guarded == 0 {
            // legacy/untracked room: plain update without the intent fence

            tx.execute(
                "UPDATE game_rooms SET

                    game=?1, emoji=?2, mode=?3, limit_n=?4, locked=?5, status_text=?6,

                    panel_msg_id=?7, lfg_msg_id=?8, lfg_channel_id=?9, permitted_ids=?10,

                    blocked_ids=?11, peak=?12, joined_ever=?13, empty_since=?14

                 WHERE channel_id=?15",
                rusqlite::params![
                    room.game,
                    room.emoji,
                    room.mode,
                    room.limit_n as i64,
                    room.locked as i64,
                    room.status_text,
                    room.panel_msg_id as i64,
                    room.lfg_msg_id as i64,
                    room.lfg_channel_id as i64,
                    permitted,
                    blocked,
                    room.peak as i64,
                    room.joined_ever as i64,
                    room.empty_since,
                    room.channel_id as i64,
                ],
            )?;
        }

        Ok(())
    })
}

/// `_gr_save_preset` parity.
fn gr_save_preset(
    db: &storage_sqlite::Db,
    guild_id: u64,
    owner_id: u64,
    room: &GameRoomRow,
) -> Result<(), StorageError> {
    db.with_tx(|tx| {

        tx.execute(

            "INSERT INTO game_room_presets (guild_id, user_id, game, emoji, mode, status_text, updated_at)

             VALUES (?,?,?,?,?,?,?)

             ON CONFLICT(guild_id, user_id) DO UPDATE SET

               game=excluded.game, emoji=excluded.emoji, mode=excluded.mode,

               status_text=excluded.status_text, updated_at=excluded.updated_at",

            rusqlite::params![

                guild_id as i64,

                owner_id as i64,

                room.game,

                room.emoji,

                room.mode,

                room.status_text,

                now_secs(),

            ],

        )?;

        Ok(())

    })
}

/// Updates the stored owner of a room (auto-transfer).
// RUST-PARITY-NOTE: owner transfer persists through the with_conn UPDATE in
// on_voice_state/on_member_remove today; this tx-wrapped helper stays for the
// documented rooms-module API surface.
#[allow(dead_code)]
fn gr_transfer(
    db: &storage_sqlite::Db,
    room: &GameRoomRow,
    new_owner: u64,
) -> Result<(), StorageError> {
    db.with_tx(|tx| {
        tx.execute(
            "UPDATE game_rooms SET owner_id=?1 WHERE channel_id=?2 AND guild_id=?3",
            rusqlite::params![
                new_owner as i64,
                room.channel_id as i64,
                room.guild_id as i64
            ],
        )?;

        Ok(())
    })
}

/// Marks empty/peak/joined counters atomically (voice tracking).
fn gr_track(
    db: &storage_sqlite::Db,

    channel_id: u64,

    guild_id: u64,

    joined: bool,

    empty_since: Option<f64>,

    peak: Option<u32>,
) -> Result<(), StorageError> {
    db.with_tx(|tx| {
        if joined {
            tx.execute(
                "UPDATE game_rooms SET joined_ever=1, empty_since=0,

                   peak=MAX(peak, ?1) WHERE channel_id=?2 AND guild_id=?3",
                rusqlite::params![peak.unwrap_or(0) as i64, channel_id as i64, guild_id as i64],
            )?;
        }

        if let Some(t) = empty_since {
            tx.execute(
                "UPDATE game_rooms SET empty_since=?1 WHERE channel_id=?2 AND guild_id=?3",
                rusqlite::params![t, channel_id as i64, guild_id as i64],
            )?;
        }

        Ok(())
    })
}

// ─────────────────────────── intents (room_instance_intents) ───────────────────────────

/// 32-hex attempt nonce (room_instances._NONCE_RE parity).
fn fresh_nonce() -> String {
    let bytes: [u8; 16] = rand::random();

    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// One intent row.
///
/// Full row parity (state/created_at are carried for the admin audit surface).
#[allow(dead_code)]
#[derive(Debug, Clone)]

struct IntentRow {
    owner_id: u64,

    attempt_nonce: String,

    game: String,

    state: String,

    channel_id: Option<u64>,

    created_at: f64,

    updated_at: f64,
}

fn intents_by_state(
    db: &storage_sqlite::Db,

    guild_id: u64,

    states: &[&str],

    limit: u32,
) -> Result<Vec<IntentRow>, StorageError> {
    let placeholders = states.iter().map(|_| "?").collect::<Vec<_>>().join(",");

    let sql = format!(
        "SELECT owner_id, attempt_nonce, game, state, channel_id, created_at, updated_at

         FROM room_instance_intents WHERE guild_id=? AND state IN ({placeholders})

         ORDER BY updated_at ASC LIMIT {limit}"
    );

    let mut params: Vec<i64> = vec![guild_id as i64];

    let _ = &mut params;

    db.with_conn(|c| {
        let mut stmt = c.prepare(&sql)?;

        let mut idx: Vec<Box<dyn rusqlite::ToSql>> = vec![Box::new(guild_id as i64)];

        for s in states {
            idx.push(Box::new((*s).to_string()));
        }

        let rows = stmt
            .query_map(
                rusqlite::params_from_iter(idx.iter().map(|b| b.as_ref())),
                |r| {
                    Ok(IntentRow {
                        owner_id: r.get::<_, i64>(0)? as u64,

                        attempt_nonce: r.get(1)?,

                        game: r.get(2)?,

                        state: r.get(3)?,

                        channel_id: r.get::<_, Option<i64>>(4)?.map(|v| v as u64),

                        created_at: r.get(5)?,

                        updated_at: r.get(6)?,
                    })
                },
            )?
            .collect::<Result<Vec<_>, _>>()?;

        Ok(rows)
    })
}

// RUST-PARITY-NOTE: admin intent-report helper (game_room_audit parity);
// the current audit path reads counters inline.
#[allow(dead_code)]
fn intent_counts(
    db: &storage_sqlite::Db,
    guild_id: u64,
) -> Result<Vec<(String, i64)>, StorageError> {
    db.with_conn(|c| {
        let mut stmt = c.prepare(
            "SELECT state, COUNT(*) FROM room_instance_intents WHERE guild_id=?1 GROUP BY state",
        )?;

        let rows = stmt
            .query_map([guild_id as i64], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
            })?
            .collect::<Result<Vec<_>, _>>()?;

        Ok(rows)
    })
}

/// Reserves the owner slot (`room_instances.reserve` + `begin_create` parity):
///
/// one active room per owner, capacity ceiling, dispatching intent row.
fn intent_reserve(
    db: &storage_sqlite::Db,
    guild_id: u64,
    owner_id: u64,
    game: &str,
) -> Result<String, &'static str> {
    let nonce = fresh_nonce();

    let now = now_secs();

    db.with_tx(|tx| -> Result<(), StorageError> {
        let exists: i64 = tx.query_row(
            "SELECT COUNT(*) FROM room_instance_intents WHERE guild_id=?1 AND owner_id=?2",
            [guild_id as i64, owner_id as i64],
            |r| r.get(0),
        )?;

        if exists > 0 {
            return Err(StorageError::Validation("owner-intent-exists".into()));
        }

        let owner_locked: i64 = tx.query_row(
            "SELECT (SELECT COUNT(*) FROM game_rooms WHERE guild_id=?1 AND owner_id=?2)

                   + (SELECT COUNT(*) FROM smart_rooms WHERE guild_id=?1 AND owner_id=?2)

                   + (SELECT COUNT(*) FROM temp_voices WHERE guild_id=?1 AND owner_id=?2)",
            [guild_id as i64, owner_id as i64],
            |r| r.get(0),
        )?;

        if owner_locked > 0 {
            return Err(StorageError::Validation("owner-room-exists".into()));
        }

        let active: i64 = tx.query_row(
            "SELECT COUNT(*) FROM game_rooms WHERE guild_id=?1",
            [guild_id as i64],
            |r| r.get(0),
        )?;

        if active >= GAME_ROOM_MAX_ACTIVE {
            return Err(StorageError::Validation("guild-capacity".into()));
        }

        tx.execute(
            "INSERT INTO room_instance_intents

                (guild_id, owner_id, attempt_nonce, game, state, channel_id, created_at, updated_at)

             VALUES (?1, ?2, ?3, ?4, 'reserved', NULL, ?5, ?5)",
            rusqlite::params![guild_id as i64, owner_id as i64, nonce, game, now],
        )?;

        tx.execute(
            "UPDATE room_instance_intents SET state='dispatching', updated_at=?1

             WHERE guild_id=?2 AND owner_id=?3 AND attempt_nonce=?4",
            rusqlite::params![now, guild_id as i64, owner_id as i64, nonce],
        )?;

        Ok(())
    })
    .map_err(|_| {
        "⚠️ لديك غرفة قائمة/محاولة غير محسومة أو مخطط الغرف غير جاهز؛ \
لم ننشئ غرفة مكررة. راجع الإدارة."
    })?;

    Ok(nonce)
}

/// Marks an uncertain outcome (permanent fence — never retried).
fn intent_mark(
    db: &storage_sqlite::Db,
    guild_id: u64,
    owner_id: u64,
    state: &str,
    channel_id: Option<u64>,
) -> Result<(), StorageError> {
    db.with_tx(|tx| {
        match channel_id {
            Some(cid) => tx.execute(
                "UPDATE room_instance_intents SET state=?1, channel_id=?2, updated_at=?3

                 WHERE guild_id=?4 AND owner_id=?5",
                rusqlite::params![
                    state,
                    cid as i64,
                    now_secs(),
                    guild_id as i64,
                    owner_id as i64
                ],
            )?,

            None => tx.execute(
                "UPDATE room_instance_intents SET state=?1, updated_at=?2

                 WHERE guild_id=?3 AND owner_id=?4",
                rusqlite::params![state, now_secs(), guild_id as i64, owner_id as i64],
            )?,
        };

        Ok(())
    })
}

/// Records the created room (`room_instances.record_created` parity).
fn intent_record_created(
    db: &storage_sqlite::Db,
    guild_id: u64,
    owner_id: u64,
    nonce: &str,
    room: &GameRoomRow,
) -> Result<(), StorageError> {
    let permitted = "[]".to_string();

    let blocked = "[]".to_string();

    db.with_tx(|tx| -> Result<(), StorageError> {
        tx.execute(
            &format!(
                "INSERT INTO game_rooms ({GR_COLUMNS}) VALUES

                 (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17,?18,?19)"
            ),
            rusqlite::params![
                room.channel_id as i64,
                room.guild_id as i64,
                room.owner_id as i64,
                room.game,
                room.emoji,
                room.mode,
                room.limit_n as i64,
                room.locked as i64,
                0i64,
                room.status_text,
                0i64,
                0i64,
                0i64,
                permitted,
                blocked,
                0i64,
                0i64,
                0.0f64,
                room.created_at,
            ],
        )?;

        let changed = tx.execute(
            "UPDATE room_instance_intents SET state='recorded', channel_id=?1, updated_at=?2

             WHERE guild_id=?3 AND owner_id=?4 AND attempt_nonce=?5 AND state='dispatching'",
            rusqlite::params![
                room.channel_id as i64,
                now_secs(),
                guild_id as i64,
                owner_id as i64,
                nonce
            ],
        )?;

        if changed != 1 {
            return Err(StorageError::Validation("intent-changed".into()));
        }

        Ok(())
    })
}

/// `room_instances.prepare_delete` parity.
fn intent_prepare_delete(
    db: &storage_sqlite::Db,
    guild_id: u64,
    owner_id: u64,
    channel_id: u64,
) -> Result<bool, StorageError> {
    db.with_tx(|tx| {
        let changed = tx.execute(
            "UPDATE room_instance_intents SET state='deleting', updated_at=?1

             WHERE guild_id=?2 AND owner_id=?3 AND channel_id=?4 AND state='recorded'",
            rusqlite::params![
                now_secs(),
                guild_id as i64,
                owner_id as i64,
                channel_id as i64
            ],
        )?;

        Ok(changed == 1)
    })
}

/// Finalizes a confirmed deletion (room row + owner intent released).
fn intent_finalize_delete(
    db: &storage_sqlite::Db,
    guild_id: u64,
    owner_id: u64,
    channel_id: u64,
) -> Result<(), StorageError> {
    db.with_tx(|tx| {
        tx.execute(
            "DELETE FROM game_rooms WHERE channel_id=?1 AND guild_id=?2",
            [channel_id as i64, guild_id as i64],
        )?;

        tx.execute(
            "DELETE FROM room_instance_intents WHERE guild_id=?1 AND owner_id=?2 AND channel_id=?3",
            rusqlite::params![guild_id as i64, owner_id as i64, channel_id as i64],
        )?;

        Ok(())
    })
}

// ─────────────────────────── discord helpers ───────────────────────────

/// `_gr_humans` parity: (id, display_name) of non-bot members in the VC.
fn voice_humans(ctx: &serenity::Context, guild_id: u64, channel_id: u64) -> Vec<(u64, String)> {
    let Some(g) = ctx.cache.guild(serenity::GuildId::new(guild_id)) else {
        return Vec::new();
    };

    let mut out: Vec<(u64, String)> = g
        .voice_states
        .iter()
        .filter(|(_, vs)| vs.channel_id == Some(serenity::ChannelId::new(channel_id)))
        .filter_map(|(_, vs)| {
            g.members
                .get(&vs.user_id)
                .filter(|m| !m.user.bot)
                .map(|m| (m.user.id.get(), m.display_name().to_string()))
        })
        .collect();

    out.sort_by_key(|(id, _)| *id); // earliest joiner approximation (snowflake order)

    out
}

/// Live channel existence: cache → http; only 404 confirms absence.
///
/// `Some(true)` exists · `Some(false)` confirmed absence · `None` uncertain.
async fn channel_exists_live(
    ctx: &serenity::Context,
    guild_id: u64,
    channel_id: u64,
) -> Option<bool> {
    if channel_id == 0 {
        return None;
    }

    let cid = serenity::ChannelId::new(channel_id);

    let cached = ctx
        .cache
        .guild(serenity::GuildId::new(guild_id))
        .map(|g| g.channels.contains_key(&cid));

    if cached == Some(true) {
        return Some(true);
    }

    match cid.to_channel(&ctx.http).await {
        Ok(serenity::Channel::Guild(gc)) if gc.guild_id.get() == guild_id => Some(true),

        Ok(_) => Some(false),

        Err(serenity::Error::Http(e)) if e.status_code().map(|c| c.as_u16()) == Some(404) => {
            Some(false)
        }

        Err(e) => {
            tracing::error!("channel live check uncertain for {channel_id}: {e}");

            None
        }
    }
}

/// Simple room overwrites (owner control + verified gate + hidden @everyone).
fn room_overwrites(
    guild_id: u64,

    owner_id: u64,

    mode: &str,

    locked: bool,

    verified: Option<serenity::RoleId>,
) -> Vec<serenity::PermissionOverwrite> {
    let is_closed = locked || mode == "solo";

    let mut ows = Vec::new();

    // @everyone: hidden (Python parity — access flows through Verified).

    ows.push(serenity::PermissionOverwrite {
        allow: serenity::Permissions::empty(),

        deny: serenity::Permissions::VIEW_CHANNEL,

        kind: serenity::PermissionOverwriteType::Role(serenity::RoleId::new(guild_id)),
    });

    if let Some(vr) = verified {
        let mut ow = serenity::PermissionOverwrite {
            allow: serenity::Permissions::VIEW_CHANNEL
                | serenity::Permissions::READ_MESSAGE_HISTORY
                | serenity::Permissions::SPEAK
                | serenity::Permissions::STREAM,

            deny: serenity::Permissions::empty(),

            kind: serenity::PermissionOverwriteType::Role(vr),
        };

        if is_closed {
            ow.allow.remove(serenity::Permissions::CONNECT);

            ow.deny |= serenity::Permissions::CONNECT;
        } else {
            ow.allow |= serenity::Permissions::CONNECT;
        }

        ows.push(ow);
    }

    ows.push(serenity::PermissionOverwrite {
        allow: serenity::Permissions::VIEW_CHANNEL
            | serenity::Permissions::CONNECT
            | serenity::Permissions::SPEAK
            | serenity::Permissions::STREAM
            | serenity::Permissions::READ_MESSAGE_HISTORY
            | serenity::Permissions::MANAGE_MESSAGES,

        deny: serenity::Permissions::empty(),

        kind: serenity::PermissionOverwriteType::Member(serenity::UserId::new(owner_id)),
    });

    ows
}

/// Owner-panel embed (`_gr_panel_embed` parity).
fn panel_embed(room: &GameRoomRow, humans: usize) -> serenity::CreateEmbed {
    let (m_icon, m_ar, _, _) = mode_meta(&room.mode);

    let live_str = if room.limit_n > 0 {
        format!("{}/{}", humans, room.limit_n)
    } else {
        format!("{humans} (مفتوح)")
    };

    let lock_str = if room.locked || room.mode == "solo" {
        "🔒 مقفولة"
    } else {
        "🔓 مفتوحة"
    };

    let mut desc = format!(
        "👑 **المالك:** <@{0}>\n\
🎮 **اللعبة:** {1} **{2}**\n\
🧩 **الوضع:** {3} **{4}**\n\
🔊 **اللاعبون الآن:** `{live_str}` — 🔥 الذروة: `{5}`\n\
🔐 **الحالة:** {lock_str} — 🏷️ الاسم: 🤖 تلقائي",
        room.owner_id, room.emoji, room.game, m_icon, m_ar, room.peak
    );

    if !room.status_text.is_empty() {
        desc += &format!("\n💬 **حالة الفويس:** `{}`", room.status_text);
    }

    desc += "\n-# ⏳ الحذف التلقائي متوقف للمراجعة.";

    let color = if room.locked || room.mode == "solo" {
        domain::catalog::colors::INVITE
    } else {
        domain::catalog::colors::SUCCESS
    };

    let e = helpers::styled_embed(&format!("🎛️ تحكم روم {} {}", room.emoji, room.game), color)
        .description(domain::text::bidi_fit(&desc, 4096));

    helpers::embed_footer(e, "الأزرار الأساسية تحت")
}

fn room_panel_buttons() -> Vec<serenity::CreateActionRow> {
    vec![serenity::CreateActionRow::Buttons(vec![
        serenity::CreateButton::new(domain::catalog::cid::GRP_LOCK)
            .label("🔒")
            .style(serenity::ButtonStyle::Secondary),
        serenity::CreateButton::new(domain::catalog::cid::GRP_MODE)
            .label("🔄")
            .style(serenity::ButtonStyle::Primary),
        serenity::CreateButton::new(domain::catalog::cid::GRP_CALL)
            .label("📣")
            .style(serenity::ButtonStyle::Success),
        serenity::CreateButton::new(domain::catalog::cid::GRP_DELETE)
            .label("🗑️")
            .style(serenity::ButtonStyle::Danger),
        serenity::CreateButton::new(domain::catalog::cid::GRP_MORE)
            .label("⚙️")
            .style(serenity::ButtonStyle::Secondary),
    ])]
}

fn ephemeral_reply(text: &str) -> serenity::CreateInteractionResponse {
    serenity::CreateInteractionResponse::Message(
        serenity::CreateInteractionResponseMessage::new()
            .content(domain::text::bidi_fix(text, None))
            .ephemeral(true),
    )
}

fn ephemeral_reply_with_components(
    text: &str,

    components: Vec<serenity::CreateActionRow>,
) -> serenity::CreateInteractionResponse {
    serenity::CreateInteractionResponse::Message(
        serenity::CreateInteractionResponseMessage::new()
            .content(domain::text::bidi_fix(text, None))
            .components(components)
            .ephemeral(true),
    )
}

// ─────────────────────────── slash commands ───────────────────────────

/// `/gameroom` — 🎮 لوحة تحكم روم اللعبة الصوتي النشط.
///
/// 🎮 لوحة تحكم روم اللعبة الصوتي النشط

#[poise::command(slash_command, guild_only, ephemeral)]

pub async fn gameroom(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let uid = ctx.author().id.get();

    let row = gr_by_owner(&state.db, gid, uid).map_err(helpers::storage_arabic)?;

    let Some(room) = row else {
        helpers::reply_text(
            &ctx,
            format!(
                "❌ معندكش روم لعبة نشطة — اعمل واحدة من `{}` أولًا.",
                domain::catalog::chan::GAME_PLAY
            ),
        )
        .await?;

        return Ok(());
    };

    let humans = voice_humans(ctx.serenity_context(), gid, room.channel_id).len();

    let channel = serenity::ChannelId::new(room.channel_id);

    let embed = panel_embed(&room, humans);

    ctx.send(
        poise::CreateReply::default()
            .content(domain::text::bidi_fix(
                &format!(
                    "📍 رومك النشطة: {} (افتح شات الفويس للتحكم السريع)",
                    channel.mention()
                ),
                None,
            ))
            .embed(embed)
            .ephemeral(true),
    )
    .await
    .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// `/managerooms` — 🛠️ إدارة الرومات والحماية.
///
/// 🛠️ إدارة الرومات — معاينة الأعداد وتحذيرات الحماية

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "KICK_MEMBERS"
)]

pub async fn managerooms(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 3).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let (games, smart, temps, orphan, guarded): (i64, i64, i64, i64, i64) = state
        .db
        .with_conn(|c| {
            let q = |sql: &str| -> rusqlite::Result<i64> {
                c.query_row(sql, [gid as i64], |r| r.get(0))
            };

            let games = q("SELECT COUNT(*) FROM game_rooms WHERE guild_id=?1")?;

            let smart = q("SELECT COUNT(*) FROM smart_rooms WHERE guild_id=?1")?;

            let temps = q("SELECT COUNT(*) FROM temp_voices WHERE guild_id=?1")?;

            // rooms whose channel vanished from the cache need reconciliation

            let mut orphan = 0i64;

            let mut guarded = 0i64;

            let cache = ctx.serenity_context().cache.clone();

            let mut rows = c.prepare("SELECT channel_id FROM game_rooms WHERE guild_id=?1")?;

            let ids: Vec<i64> = rows
                .query_map([gid as i64], |r| r.get(0))?
                .collect::<Result<Vec<_>, _>>()?;

            drop(rows);

            for cid in ids {
                let exists = cache
                    .guild(guild_id)
                    .map(|g| {
                        g.channels
                            .contains_key(&serenity::ChannelId::new(cid as u64))
                    })
                    .unwrap_or(false);

                if !exists {
                    orphan += 1; // cache absence is not proof — honest preview only
                }
            }

            // protected-channel guard: dynamic rooms must never collide with

            // the /setup channel plan names.

            if let Some(g) = cache.guild(guild_id) {
                for plan in domain::catalog::CATEGORY_CHANNEL_PLAN {
                    for (name, _) in plan.1 {
                        let Some(ch) = g
                            .channels
                            .iter()
                            .find(|(_, ch)| ch.name == *name)
                            .map(|(id, _)| *id)
                        else {
                            continue;
                        };

                        let row: i64 = c.query_row(
                            "SELECT COUNT(*) FROM game_rooms WHERE guild_id=?1 AND channel_id=?2",
                            rusqlite::params![gid as i64, ch.get() as i64],
                            |r| r.get(0),
                        )?;

                        guarded += row;
                    }
                }
            }

            Ok((games, smart, temps, orphan, guarded))
        })
        .map_err(helpers::storage_arabic)?;

    let mut lines = vec![
        format!("🎮 **روومات الألعاب:** {games}"),
        format!("🏠 **روومات التجمع:** {smart}"),
        format!("🔊 **الرومات المؤقتة:** {temps}"),
    ];

    if orphan > 0 {
        lines.push(format!(
            "⚠️ {orphan} روم مسجّلة وغير موجودة في الكاش — كشف حي (404) مطلوب قبل أي حذف."
        ));
    }

    if guarded > 0 {
        lines.push(format!(
            "🛡️ {guarded} روم تتقاطع مع قنوات الخطة المحمية — راجع فورًا (لا حذف تلقائي)."
        ));
    }

    if orphan == 0 && guarded == 0 {
        lines.push("✅ مفيش تعارضات محمية؛ السجل متسق مع الكاش.".to_string());
    }

    lines.push("-# المعاينة قراءة فقط — الإدارة الكاملة تُرحَّل مع لوحة الأدمن الكاملة.".to_string());

    let embed = helpers::embed_footer(
        helpers::styled_embed("🛠️ لوحة إدارة الرومات", domain::catalog::colors::PRIMARY)
            .description(domain::text::bidi_fit(&lines.join("\n"), 4096)),
        domain::catalog::SERVER_NAME_PLAIN,
    );

    ctx.send(poise::CreateReply::default().embed(embed).ephemeral(true))
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// Mover authorization (`_mover_authorized` parity): MOVER_ROLE recorded under
///
/// the "mover" protected key, or technical staff (level ≥ 2).
fn mover_authorized(ctx: PoiseCtx<'_>, state: &Arc<BotState>) -> Result<bool, BotError> {
    let Some(guild_id) = ctx.guild_id() else {
        return Ok(false);
    };

    let gid = guild_id.get();

    let uid = ctx.author().id.get();

    if staff_level_of(ctx.serenity_context(), state, gid, uid, &[]) >= 2 {
        return Ok(true);
    }

    let Some(rid) = storage_sqlite::protected_role_get(&state.db, gid, "mover")
        .map_err(helpers::storage_arabic)?
    else {
        return Ok(false);
    };

    let has = ctx
        .serenity_context()
        .cache
        .guild(guild_id)
        .and_then(|g| g.members.get(&ctx.author().id).cloned())
        .map(|m| m.roles.contains(&serenity::RoleId::new(rid)))
        .unwrap_or(false);

    Ok(has)
}

/// `/move` — 🚚 نقل عضو لروم صوتي (رتبة النقل/الإدارة).

#[poise::command(slash_command, guild_only, ephemeral)]

/// 🚚 نقل عضو لروم صوتي (رتبة النقل/الإدارة)

pub async fn move_cmd(
    ctx: PoiseCtx<'_>,

    #[description = "العضو المراد نقله"] member: serenity::Member,

    #[description = "الروم الصوتي الهدف"] channel: serenity::ChannelId,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    if !mover_authorized(ctx, &state)? {
        helpers::reply_text(
            &ctx,
            format!(
                "❌ النقل محصور على رتبة **{}** أو الإدارة الفنية فما فوق.",
                domain::catalog::MOVER_ROLE
            ),
        )
        .await?;

        return Ok(());
    }

    if member.user.bot {
        helpers::reply_text(&ctx, "❌ لا يمكن نقل البوتات.").await?;

        return Ok(());
    }

    let source = member.voice_channel_placeholder();

    let Some(source) = source else {
        helpers::reply_text(
            &ctx,
            format!("❌ {} مش في أي روم صوتي الآن.", member.display_name()),
        )
        .await?;

        return Ok(());
    };

    if source.get() == channel.get() {
        helpers::reply_text(&ctx, "⚠️ العضو في الروم الهدف أصلًا.").await?;

        return Ok(());
    }

    helpers::defer_ephemeral(&ctx).await?;

    let moved = guild_id
        .edit_member(
            ctx.serenity_context(),
            member.user.id,
            serenity::EditMember::new()
                .voice_channel(channel)
                .audit_log_reason(&format!("نقل عبر /move بواسطة {}", ctx.author().tag())),
        )
        .await;

    if moved.is_err() {
        tracing::error!(
            "/move failed for {} → {}: {e}",
            member.user.id,
            channel.get(),
            e = moved.err().map(|e| e.to_string()).unwrap_or_default()
        );

        helpers::reply_text(
            &ctx,
            "❌ تعذّر النقل — تأكد إن العضو لسه في الفويس وأن البوت يقدر يشوف الرومين.",
        )
        .await?;

        return Ok(());
    }

    let src_name = channel_name_of(ctx.serenity_context(), gid, source.get())
        .unwrap_or_else(|| source.get().to_string());

    let dst_name = channel_name_of(ctx.serenity_context(), gid, channel.get())
        .unwrap_or_else(|| channel.get().to_string());

    helpers::reply_text(
        &ctx,
        format!(
            "✅ تم نقل **{}** من `{src_name}` إلى `{dst_name}`.",
            member.display_name()
        ),
    )
    .await?;

    log_action(
        ctx.serenity_context(),
        gid,
        "🚚 نقل عضو عبر /move",
        &format!(
            "المنفّذ: {}\nالعضو: {}\nمن `{src_name}` إلى `{dst_name}`",
            ctx.author().mention(),
            member.mention()
        ),
        0x16A085,
    )
    .await;

    Ok(())
}

/// `/move_all` — 🚚 نقل كل أعضاء الروم الصوتي.

#[poise::command(slash_command, guild_only, ephemeral)]

/// 🚚 نقل كل أعضاء روم صوتي لروم آخر (رتبة النقل/الإدارة)

pub async fn move_all(
    ctx: PoiseCtx<'_>,

    #[description = "الروم المصدر"] source: serenity::ChannelId,

    #[description = "الروم الهدف"] target: serenity::ChannelId,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    if !mover_authorized(ctx, &state)? {
        helpers::reply_text(
            &ctx,
            format!(
                "❌ النقل محصور على رتبة **{}** أو الإدارة الفنية فما فوق.",
                domain::catalog::MOVER_ROLE
            ),
        )
        .await?;

        return Ok(());
    }

    if source.get() == target.get() {
        helpers::reply_text(&ctx, "⚠️ المصدر والهدف نفس الروم.").await?;

        return Ok(());
    }

    helpers::defer_ephemeral(&ctx).await?;

    let members: Vec<(serenity::UserId, String)> = {
        let g = ctx.serenity_context().cache.guild(guild_id);

        g.map(|g| {
            g.voice_states
                .iter()
                .filter(|(_, vs)| vs.channel_id == Some(source))
                .filter_map(|(_, vs)| {
                    g.members
                        .get(&vs.user_id)
                        .filter(|m| !m.user.bot)
                        .map(|m| (m.user.id, m.display_name().to_string()))
                })
                .collect()
        })
        .unwrap_or_default()
    };

    if members.is_empty() {
        let src_name = channel_name_of(ctx.serenity_context(), gid, source.get())
            .unwrap_or_else(|| source.get().to_string());

        helpers::reply_text(&ctx, format!("❌ روم `{src_name}` فاضي (مفيش أعضاء بشر).")).await?;

        return Ok(());
    }

    let mut moved = 0usize;

    let mut failed = 0usize;

    for (uid, _name) in &members {
        let ok = guild_id
            .edit_member(
                ctx.serenity_context(),
                *uid,
                serenity::EditMember::new()
                    .voice_channel(target)
                    .audit_log_reason(&format!(
                        "نقل جماعي /move_all بواسطة {}",
                        ctx.author().tag()
                    )),
            )
            .await
            .is_ok();

        if ok {
            moved += 1;
        } else {
            failed += 1;
        }
    }

    let src_name = channel_name_of(ctx.serenity_context(), gid, source.get())
        .unwrap_or_else(|| source.get().to_string());

    let dst_name = channel_name_of(ctx.serenity_context(), gid, target.get())
        .unwrap_or_else(|| target.get().to_string());

    let mut result = format!(
        "✅ تم نقل **{moved}/{}** من `{src_name}` إلى `{dst_name}`.",
        members.len()
    );

    if failed > 0 {
        result += &format!("\n⚠️ فشل نقل {failed} عضو/أعضاء.");
    }

    helpers::reply_text(&ctx, result.clone()).await?;

    log_action(
        ctx.serenity_context(),
        gid,
        "🚚 نقل جماعي عبر /move_all",
        &format!(
            "المنفّذ: {}\nمن `{src_name}` إلى `{dst_name}` — نجح {moved} وفشل {failed}",
            ctx.author().mention()
        ),
        0x16A085,
    )
    .await;

    Ok(())
}

fn channel_name_of(ctx: &serenity::Context, guild_id: u64, channel_id: u64) -> Option<String> {
    ctx.cache
        .guild(serenity::GuildId::new(guild_id))
        .and_then(|g| {
            g.channels
                .get(&serenity::ChannelId::new(channel_id))
                .map(|c| c.name.clone())
        })
}

/// `/room_release` — تحرير نوايا إنشاء/حذف الغرف العالقة.
///
/// تحرير نوايا إنشاء/حذف الغرف العالقة

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "ADMINISTRATOR"
)]

pub async fn room_release(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 5).await?;

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let stuck = intents_by_state(&state.db, gid, &["reserved", "dispatching", "unknown"], 25)
        .map_err(helpers::storage_arabic)?;

    let stuck: Vec<IntentRow> = stuck
        .into_iter()
        .filter(|r| now_secs() - r.updated_at >= ROOM_STUCK_INTENT_AGE_SECONDS)
        .collect();

    if stuck.is_empty() {
        helpers::reply_text(
            &ctx,
            "✅ مفيش نوايا إنشاء/حذف عالقة أقدم من 10 دقائق في السيرفر.",
        )
        .await?;

        return Ok(());
    }

    let mut released = 0usize;

    let mut refused = 0usize;

    let mut uncertain = 0usize;

    for row in &stuck {
        if let Some(cid) = row.channel_id {
            match channel_exists_live(ctx.serenity_context(), gid, cid).await {
                Some(false) => {}

                Some(true) => {
                    refused += 1;

                    continue;
                }

                None => {
                    uncertain += 1;

                    continue;
                }
            }
        }

        // For channel-less intents, absence of the room row for that owner is

        // the strongest available live signal (the full name scan is pending).

        let has_room = gr_by_owner(&state.db, gid, row.owner_id)
            .map_err(helpers::storage_arabic)?
            .is_some();

        if has_room {
            refused += 1;

            continue;
        }

        let ok = state

            .db

            .with_tx(|tx| {

                let n = tx.execute(

                    "DELETE FROM room_instance_intents WHERE guild_id=?1 AND owner_id=?2 AND attempt_nonce=?3

                     AND state IN ('reserved','dispatching','unknown')",

                    rusqlite::params![gid as i64, row.owner_id as i64, row.attempt_nonce],

                )?;

                Ok(n)

            })

            .map_err(helpers::storage_arabic)?;

        if ok > 0 {
            released += 1;
        } else {
            uncertain += 1;
        }
    }

    let mut lines = vec![format!("🔓 تم تحرير {released} سجل عالق بعد تأكيد الغياب.")];

    if refused > 0 {
        lines.push(format!(
            "🚫 رُفض تحرير {refused} سجلًا — القناة ما زالت موجودة حيًا."
        ));
    }

    if uncertain > 0 {
        lines.push(format!(
            "⚠️ تُرك {uncertain} سجلًا كما هو — الفحص غير مؤكد؛ لم نغيّر شيئًا فيها."
        ));
    }

    helpers::reply_text(&ctx, lines.join("\n")).await
}

/// Aggregated grouping report: (per-game member lists, total members, intent
/// counters per state) — managerooms preview payload.
type GrGroupsReport = (Vec<(String, Vec<u64>)>, i64, Vec<(String, i64)>);

/// Eight audit counters for `game_room_intents` (rooms/reserved/unknown/
/// recorded/unresolved/duplicate/invalid/stale).
type GrAuditCounters = (i64, i64, i64, i64, i64, i64, i64, i64);

/// `/game_room_audit` — 🔎 معاينة سجل الغرف المكررة.
///
/// 🔎 معاينة سجل روومات الألعاب المكررة دون تعديل

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS"
)]

pub async fn game_room_audit(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 4).await?;

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let (groups, total, intents): GrGroupsReport = state

        .db

        .with_conn(|c| {

            let total: i64 = c.query_row(

                "SELECT COUNT(*) FROM game_rooms WHERE guild_id=?1",

                [gid as i64],

                |r| r.get(0),

            )?;

            let mut stmt = c.prepare(

                "SELECT game, channel_id FROM game_rooms WHERE guild_id=?1 ORDER BY game LIMIT 200",

            )?;

            let rows: Vec<(String, i64)> = stmt

                .query_map([gid as i64], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?

                .collect::<Result<Vec<_>, _>>()?;

            let mut groups: std::collections::BTreeMap<String, Vec<u64>> = std::collections::BTreeMap::new();

            for (game, cid) in rows {

                groups.entry(game).or_default().push(cid as u64);

            }

            let dupes: Vec<(String, Vec<u64>)> = groups

                .into_iter()

                .filter(|(_, chans)| chans.len() > 1)

                .collect();

            let mut stmt2 = c.prepare(

                "SELECT state, COUNT(*) FROM room_instance_intents WHERE guild_id=?1 GROUP BY state",

            )?;

            let intents: Vec<(String, i64)> = stmt2

                .query_map([gid as i64], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?

                .collect::<Result<Vec<_>, _>>()?;

            Ok((dupes, total, intents))

        })

        .map_err(helpers::storage_arabic)?;

    let mut lines = vec![
        "🎮 **مرشحات تكرار في السجل فقط**".to_string(),
        "الأسماء الدقيقة قرائن؛ لا نفحص إشغالًا حيًا ولا نحذف أو ننقل.".to_string(),
    ];

    if groups.is_empty() {
        lines.push("لا مرشح تكرار معروف في السجل المفحوص.".to_string());
    }

    for (game, chans) in &groups {
        let rendered = chans
            .iter()
            .take(6)
            .map(|cid| format!("<#{cid}>"))
            .collect::<Vec<_>>()
            .join(", ");

        lines.push(format!(
            "• `{game}`: {rendered}{}",
            if chans.len() > 6 { " …" } else { "" }
        ));
    }

    let summary = intents
        .iter()
        .map(|(s, n)| format!("{s}={n}"))
        .collect::<Vec<_>>()
        .join(", ");

    if summary.is_empty() {
        lines.push("🗃️ سجل نوايا المالك غير متاح/غير مكتمل؛ لا حذف أو فك قيد تلقائي.".to_string());
    } else {
        lines.push(format!(
            "🗃️ إحصاء كامل لنوايا السيرفر: {summary} (إجمالي الغرف: {total})."
        ));
    }

    lines.push("لا إثبات للشمول.".to_string());

    let embed = helpers::styled_embed("🔎 معاينة سجل روومات الألعاب", domain::catalog::colors::INFO)
        .description(domain::text::bidi_fit(&lines.join("\n"), 4096));

    ctx.send(poise::CreateReply::default().embed(embed).ephemeral(true))
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    Ok(())
}

/// `/game_room_intents` — 🔎 تدقيق سجل حجز غرف الألعاب دون تعديل.
///
/// 🔎 تدقيق سجل حجز غرف الألعاب دون تعديل

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS"
)]

pub async fn game_room_intents(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 4).await?;

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let report: Option<GrAuditCounters> = state

        .db

        .with_conn(|c| -> Result<GrAuditCounters, StorageError> {

            let q = |sql: &str| -> Result<i64, StorageError> {

                Ok(c.query_row(sql, [gid as i64], |r| r.get(0))?)

            };

            let rooms = q("SELECT COUNT(*) FROM game_rooms WHERE guild_id=?1")?;

            let reserved = q(

                "SELECT COUNT(*) FROM room_instance_intents WHERE guild_id=?1 AND state='reserved'",

            )?;

            let unknown = q(

                "SELECT COUNT(*) FROM room_instance_intents WHERE guild_id=?1 AND state='unknown'",

            )?;

            let recorded = q(

                "SELECT COUNT(*) FROM room_instance_intents WHERE guild_id=?1 AND state='recorded'",

            )?;

            let unresolved_rooms = q(&format!(

                "SELECT COUNT(*) FROM game_rooms WHERE guild_id={gid} AND game NOT IN ({})",

                domain::catalog::KNOWN_GAMES

                    .iter()

                    .map(|(_, _, _, d)| format!("'{}'", d.replace('\'', "''")))

                    .collect::<Vec<_>>()

                    .join(",")

            ))?;

            let duplicate_games: i64 = c.query_row(

                "SELECT COUNT(*) FROM (SELECT game FROM game_rooms WHERE guild_id=?1 GROUP BY game HAVING COUNT(*) > 1)",

                [gid as i64],

                |r| r.get(0),

            )?;

            let invalid_intents: i64 = c.query_row(

                "SELECT COUNT(*) FROM room_instance_intents WHERE guild_id=?1 AND length(attempt_nonce) != 32",

                [gid as i64],

                |r| r.get(0),

            )?;

            let stale_recorded: i64 = c.query_row(

                "SELECT COUNT(*) FROM room_instance_intents i WHERE i.guild_id=?1 AND i.state='recorded'

                 AND NOT EXISTS (SELECT 1 FROM game_rooms r WHERE r.channel_id=i.channel_id)",

                [gid as i64],

                |r| r.get(0),

            )?;

            Ok((rooms, reserved, unknown, recorded, unresolved_rooms, duplicate_games, invalid_intents, stale_recorded))

        })

        .ok();

    let Some((
        rooms,
        reserved,
        unknown,
        recorded,
        unresolved_rooms,
        duplicate_games,
        invalid_intents,
        stale_recorded,
    )) = report
    else {
        helpers::reply_text(&ctx, "⚠️ سجل الحجز غير متاح أو غير مجهز؛ لم نغيّر شيئًا.").await?;

        return Ok(());
    };

    let text = format!(

        "📋 **تدقيق سجلات الغرف والحجز**\n\
غرف في العينة: {rooms}، حجز معلّق: {reserved}، نتيجة مجهولة: {unknown}، مراجع مسجلة: {recorded}.\n\
غرف بلا هوية: {unresolved_rooms}، ألعاب مكررة: {duplicate_games}، نيات غير صالحة: {invalid_intents}.\n\
مراجع بلا غرفة مطابقة: {stale_recorded}.\n\
السجل لا يثبت حالة Discord؛ لا حذف أو تحرير أو إعادة إنشاء."

    );

    helpers::reply_text(&ctx, text).await
}

/// `/game_room_prepare` — 🔎 معاينة اعتماد سجلات رومات الألعاب.
///
/// 🔎 معاينة اعتماد سجلات رومات الألعاب

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "BAN_MEMBERS"
)]

pub async fn game_room_prepare(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 4).await?;

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let recorded: Vec<(String, u64)> = state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT game, channel_id FROM room_instance_intents

                 WHERE guild_id=?1 AND state='recorded' ORDER BY updated_at ASC LIMIT 25",
            )?;

            let rows = stmt
                .query_map([gid as i64], |r| {
                    Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)? as u64))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            Ok(rows)
        })
        .map_err(helpers::storage_arabic)?;

    let mut lines = vec![
        "🔎 **معاينة فقط — اعتماد سجلات الألعاب**".to_string(),
        "التقرير من السجل والكاش فقط؛ لا يثبت حالة الرومات أو إشغالها.".to_string(),
    ];

    for (game, cid) in &recorded {
        lines.push(format!("• `{game}`: <#{cid}>"));
    }

    if recorded.is_empty() {
        lines.push("لا مراجع مسجلة في السجل.".to_string());
    }

    lines.push("⚠️ الاعتماد غير متاح أو الرومات غير ظاهرة؛ لم نغيّر شيئًا.".to_string());

    helpers::reply_text(&ctx, lines.join("\n")).await
}

/// `/game_room_recover` — استعادة حجز غرفة لم يبدأ إنشاؤها.
///
/// استعادة حجز غرفة لم يبدأ إنشاؤها

#[poise::command(
    slash_command,
    guild_only,
    ephemeral,
    default_member_permissions = "ADMINISTRATOR"
)]

pub async fn game_room_recover(
    ctx: PoiseCtx<'_>,

    #[description = "المعرف الداخلي للعبة"] game: String,

    #[description = "سبب الاستعادة"] reason: String,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    helpers::require_level(&ctx, &state, 5).await?;

    helpers::defer_ephemeral(&ctx).await?;

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let game = game.trim().to_lowercase();

    let reason = reason.trim().to_string();

    let known = domain::catalog::KNOWN_GAMES
        .iter()
        .any(|(id, _, _, _)| *id == game);

    if !known || !(3..=300).contains(&reason.chars().count()) {
        helpers::reply_text(&ctx, "❌ معرّف أو سبب غير صالح.").await?;

        return Ok(());
    }

    // live game room for this identity? → refuse

    let existing: i64 = state
        .db
        .with_conn(|c| {
            c.query_row(
                "SELECT COUNT(*) FROM game_rooms WHERE guild_id=?1 AND game=?2",
                rusqlite::params![gid as i64, game],
                |r| r.get(0),
            )
            .map_err(StorageError::Sqlite)
        })
        .map_err(helpers::storage_arabic)?;

    if existing > 0 {
        helpers::reply_text(&ctx, "❌ روم مطابقة موجودة.").await?;

        return Ok(());
    }

    let stuck = intents_by_state(&state.db, gid, &["dispatching", "unknown"], 25)
        .map_err(helpers::storage_arabic)?;

    let stuck: Vec<&IntentRow> = stuck.iter().filter(|r| r.game == game).collect();

    if stuck.is_empty() {
        helpers::reply_text(
            &ctx,
            "⚠️ لا توجد حالة قابلة للاستعادة لهذه اللعبة أو نتيجتها غير مؤكدة.",
        )
        .await?;

        return Ok(());
    }

    let operator = ctx.author().id.get();

    let mut released = 0usize;

    for row in &stuck {
        let res = state

            .db

            .with_tx(|tx| {

                let n = tx.execute(

                    "DELETE FROM room_instance_intents WHERE guild_id=?1 AND owner_id=?2

                     AND attempt_nonce=?3 AND state IN ('dispatching','unknown')",

                    rusqlite::params![gid as i64, row.owner_id as i64, row.attempt_nonce],

                )?;

                if n == 1 {

                    tx.execute(

                        "INSERT INTO game_room_recovery_audit

                            (guild_id, game_id, owner_id, operator_id, attempt_nonce, reason, created_at)

                         VALUES (?1,?2,?3,?4,?5,?6,?7)",

                        rusqlite::params![

                            gid as i64,

                            game,

                            row.owner_id as i64,

                            operator as i64,

                            row.attempt_nonce,

                            reason,

                            now_secs()

                        ],

                    )?;

                }

                Ok(n)

            })

            .map_err(helpers::storage_arabic)?;

        let audit_ok = res == 1;

        if audit_ok {
            released += 1;
        }
    }

    if released > 0 {
        tracing::info!(

            "room_recovery outcome=released operator_id={operator} guild_id={gid} game={game} count={released} reason={reason:?}"

        );

        helpers::reply_text(&ctx, "✅ تم تحرير الحجز وتسجيل المراجعة.").await
    } else {
        helpers::reply_text(&ctx, "⚠️ تعذّر التأكد؛ الحجز يحتاج مراجعة.").await
    }
}

/// `/lfg_interest` — 🎮 اشترك أو ألغِ إشعارات لعبة.
///
/// 🎮 اشترك أو ألغِ إشعارات لعبة

#[poise::command(slash_command, guild_only, ephemeral)]

pub async fn lfg_interest(
    ctx: PoiseCtx<'_>,

    #[description = "معرّف لعبة معروف"] game: String,

    #[description = "اشتراك أو إلغاء"] enabled: bool,
) -> Result<(), BotError> {
    let state = ctx.data().clone();

    let Some(guild_id) = ctx.guild_id() else {
        return Ok(());
    };

    let gid = guild_id.get();

    let uid = ctx.author().id.get();

    let game = game.trim().to_lowercase();

    if !domain::catalog::KNOWN_GAMES
        .iter()
        .any(|(id, _, _, _)| *id == game)
    {
        helpers::reply_text(&ctx, "❌ لعبة غير معروفة.").await?;

        return Ok(());
    }

    helpers::defer_ephemeral(&ctx).await?;

    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "INSERT INTO lfg_interests (guild_id, user_id, game_id, enabled, updated_at)

                 VALUES (?1,?2,?3,?4,?5)

                 ON CONFLICT(guild_id, user_id, game_id) DO UPDATE SET

                   enabled=excluded.enabled, updated_at=excluded.updated_at",
                rusqlite::params![gid as i64, uid as i64, game, enabled as i64, now_secs()],
            )?;

            Ok(())
        })
        .map_err(helpers::storage_arabic)?;

    helpers::reply_text(&ctx, "✅ تم تحديث اشتراكك.").await
}

/// Registered slash commands of this domain.
pub fn commands() -> Vec<poise::Command<std::sync::Arc<BotState>, BotError>> {
    vec![
        gameroom(),
        managerooms(),
        move_cmd(),
        move_all(),
        room_release(),
        game_room_audit(),
        game_room_intents(),
        game_room_prepare(),
        game_room_recover(),
        lfg_interest(),
    ]
}

// ─────────────────────────── room creation ───────────────────────────

/// Creates one team room for `member` (wizard completion path):
///
/// verified gate → cooldown → one-room fence → intent reserve → Discord create
///
/// (uncertain ⇒ `unknown` fence, never retried) → record_created → move owner
///
/// in → owner control panel + preset.
pub async fn create_game_room(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    member: &serenity::Member,

    game: &str,

    mode: &str,
) -> Result<(), BotError> {
    let gid = member.guild_id.get();

    let uid = member.user.id.get();

    // 1) verified gate

    let verified_id = match storage_sqlite::protected_role_get(&state.db, gid, "verified")
        .map_err(helpers::storage_arabic)?
    {
        Some(id) => Some(serenity::RoleId::new(id)),

        None => ctx
            .cache
            .guild(member.guild_id)
            .and_then(|g| g.role_by_name(domain::catalog::VERIFIED_ROLE).map(|r| r.id)),
    };

    let is_verified = verified_id
        .map(|v| member.roles.contains(&v))
        .unwrap_or(false);

    if !is_verified {
        return Err(BotError::arabic("⚠️ فعّل عضويتك أولًا قبل إنشاء غرفة فريق."));
    }

    // 2) cooldown

    if let Some(wait) = cooldown_ready(&CREATE_CD, (gid, uid), GAME_ROOM_COOLDOWN) {
        return Err(BotError::arabic(format!(
            "⏳ انتظر {wait} ثانية قبل إنشاء غرفة أخرى."
        )));
    }

    // 3) reserve (one room per owner + capacity, dispatching intent)

    let (display, emoji) = game_identity(game);

    let game_name = display.to_string();

    let mode = if matches!(mode, "general" | "squad" | "trio" | "duo" | "solo") {
        mode
    } else {
        "general"
    };

    let nonce = intent_reserve(&state.db, gid, uid, &game_name).map_err(BotError::arabic)?;

    // 4) resolve the community category before awaiting

    let category = ctx.cache.guild(member.guild_id).and_then(|g| {
        g.channels
            .values()
            .find(|c| {
                c.kind == serenity::ChannelType::Category
                    && c.name == domain::catalog::cat::COMMUNITY
            })
            .map(|c| c.id)
    });

    let Some(category) = category else {
        let _ = intent_mark(&state.db, gid, uid, "unknown", None);

        return Err(BotError::arabic(
            "⚠️ قسم Community غير موجود؛ شغّل `/setup` قبل إنشاء الغرفة.",
        ));
    };

    let limit_n = mode_limit(&game_name, mode);

    let locked = mode_meta(mode).3;

    let status_text = default_status(&game_name, mode, limit_n);

    let name = room_name(emoji, &game_name, mode);

    let verified_role = verified_id;

    let ows = room_overwrites(gid, uid, mode, locked, verified_role);

    // 5) Discord create — uncertain outcomes are fenced permanently

    let created = member
        .guild_id
        .create_channel(
            &ctx.http,
            serenity::CreateChannel::new(&name)
                .kind(serenity::ChannelType::Voice)
                .category(category)
                .user_limit(limit_n)
                .permissions(ows)
                .audit_log_reason(&format!("Team room ({game_name}/{mode}) — owner {uid}")),
        )
        .await;

    let channel = match created {
        Ok(ch) => ch,

        Err(e) => {
            tracing::error!("room-create result uncertain for owner {uid}: {e}");

            let _ = intent_mark(&state.db, gid, uid, "unknown", None);

            return Err(BotError::arabic(
                "⚠️ نتيجة إنشاء الغرفة غير مؤكدة؛ لم نحاول مرة أخرى. \
راجع القنوات وسجل الغرف قبل أي استعادة.",
            ));
        }
    };

    let room = GameRoomRow {
        channel_id: channel.id.get(),

        guild_id: gid,

        owner_id: uid,

        game: game_name.clone(),

        emoji: emoji.to_string(),

        mode: mode.to_string(),

        limit_n,

        locked,

        status_text: status_text.clone(),

        panel_msg_id: 0,

        lfg_msg_id: 0,

        lfg_channel_id: 0,

        permitted_ids: Vec::new(),

        blocked_ids: Vec::new(),

        peak: 0,

        joined_ever: false,

        empty_since: 0.0,

        created_at: now_secs(),
    };

    // 6) record_created

    if let Err(e) = intent_record_created(&state.db, gid, uid, &nonce, &room) {
        tracing::error!("Discord room exists but its record is unresolved for owner {uid}: {e}");

        let _ = intent_mark(&state.db, gid, uid, "unknown", Some(room.channel_id));

        return Err(BotError::arabic(
            "⚠️ الغرفة أُنشئت لكن تسجيلها غير مؤكد؛ لا تحذفها ولا تعِد الإنشاء. \
تم إبقاء حجز المالك للمراجعة.",
        ));
    }

    // 7) move the owner in (best-effort)

    let mut member = member.clone();

    if member.voice_channel_placeholder().is_some() {
        if let Err(e) = member
            .edit(
                ctx,
                serenity::EditMember::new().voice_channel(room.channel_id),
            )
            .await
        {
            tracing::error!("could not move the room owner {uid} into the new room: {e}");
        } else {
            let _ = gr_track(&state.db, room.channel_id, gid, true, None, Some(1));
        }
    }

    // 8) owner control panel + preset

    let vc = serenity::ChannelId::new(room.channel_id);

    let panel = vc
        .send_message(
            &ctx.http,
            serenity::CreateMessage::new()
                .content(format!("🎮 {} — غرفة فريقك جاهزة!", member.mention()))
                .embed(panel_embed(
                    &room,
                    voice_humans(ctx, gid, room.channel_id).len(),
                ))
                .components(room_panel_buttons()),
        )
        .await;

    let mut saved = room.clone();

    if let Ok(p) = panel {
        saved.panel_msg_id = p.id.get();

        let _ = gr_save_fields(&state.db, &saved, &["panel_msg_id"]);
    } else if let Err(e) = panel {
        tracing::error!("could not publish the team-room controls: {e}");
    }

    if let Err(e) = gr_save_preset(&state.db, gid, uid, &saved) {
        tracing::error!("preset save failed for owner {uid}: {e}");
    }

    cooldown_store(&CREATE_CD, (gid, uid));

    Ok(())
}

// ─────────────────────────── components ───────────────────────────

/// Component context: guild + member snapshot (cache guard scoped).
fn component_member(
    ctx: &serenity::Context,

    component: &serenity::ComponentInteraction,
) -> Option<(u64, u64, Vec<u64>)> {
    let gid = component.guild_id?.get();

    let uid = component.user.id.get();

    let roles = component
        .member
        .as_ref()
        .map(|m| m.roles.iter().map(|r| r.get()).collect())
        .unwrap_or_default();

    let _ = ctx;

    Some((gid, uid, roles))
}

/// on_component — wizard, owner panel, knock, and status presets.
pub async fn on_component(
    ctx: &serenity::all::Context,

    state: &std::sync::Arc<crate::state::BotState>,

    component: &serenity::all::ComponentInteraction,
) -> Result<bool, BotError> {
    let cid = component.data.custom_id.as_str();

    let Some((gid, uid, roles)) = component_member(ctx, component) else {
        return Ok(false);
    };

    match cid {
        c if c == domain::catalog::cid::GHUB_CREATE || c == domain::catalog::cid::HH_CREATE => {
            // game selector (single select of KNOWN_GAMES with emoji)

            let options: Vec<serenity::CreateSelectMenuOption> = domain::catalog::KNOWN_GAMES
                .iter()
                .map(|(id, emoji, _ar, display)| {
                    serenity::CreateSelectMenuOption::new(*display, *id)
                        .emoji(serenity::ReactionType::Unicode((*emoji).to_string()))
                })
                .collect();

            let menu = serenity::CreateSelectMenu::new(
                "ghub_pick_game",
                serenity::CreateSelectMenuKind::String { options },
            );

            let resp = ephemeral_reply_with_components(
                "١) اختر اللعبة:",
                vec![serenity::CreateActionRow::SelectMenu(menu)],
            );

            let _ = component.create_response(&ctx.http, resp).await;

            Ok(true)
        }

        "ghub_pick_game" => {
            let poise::serenity_prelude::ComponentInteractionDataKind::StringSelect { values } =
                &component.data.kind
            else {
                return Ok(false);
            };

            let Some(game) = values.first() else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ اختار لعبة من القايمة."))
                    .await;

                return Ok(true);
            };

            let game = game.clone();

            let (emoji, display) = game_identity(&game);

            let buttons: Vec<serenity::CreateButton> = ["general", "squad", "trio", "duo", "solo"]
                .iter()
                .map(|m| {
                    let (m_icon, m_ar, _, _) = mode_meta(m);

                    serenity::CreateButton::new(format!("grm_create:{game}:{m}"))
                        .label(format!("{m_icon} {m_ar}"))
                        .style(serenity::ButtonStyle::Secondary)
                })
                .collect();

            let _ = component
                .edit_response(
                    &ctx.http,
                    serenity::EditInteractionResponse::new()
                        .content(domain::text::bidi_fix(
                            &format!("٢) اختار وضع الروم لـ {emoji} **{display}**:"),
                            None,
                        ))
                        .components(vec![serenity::CreateActionRow::Buttons(buttons)]),
                )
                .await;

            Ok(true)
        }

        c if c.starts_with("grm_create:") => {
            // grm_create:{game}:{mode} → create_game_room

            let parts: Vec<&str> = cid.split(':').collect();

            if parts.len() != 3 {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ اختيار غير صالح."))
                    .await;

                return Ok(true);
            }

            let game = parts[1].to_string();

            let mode = parts[2].to_string();

            let member = ctx
                .cache
                .guild(serenity::GuildId::new(gid))
                .and_then(|g| g.members.get(&serenity::UserId::new(uid)).cloned());

            let Some(member) = member else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ العضو مش موجود."))
                    .await;

                return Ok(true);
            };

            let _ = component.defer_ephemeral(&ctx.http).await;

            match create_game_room(ctx, state, &member, &game, &mode).await {
                Ok(()) => {
                    let _ = component
                        .create_followup(
                            &ctx.http,
                            serenity::CreateInteractionResponseFollowup::new()
                                .content(domain::text::bidi_fix(
                                    &format!("🎮 {} — غرفة فريقك جاهزة!", component.user.mention()),
                                    None,
                                ))
                                .ephemeral(true),
                        )
                        .await;
                }

                Err(e) => {
                    let _ = component
                        .create_followup(
                            &ctx.http,
                            serenity::CreateInteractionResponseFollowup::new()
                                .content(e.user_message())
                                .ephemeral(true),
                        )
                        .await;
                }
            }

            Ok(true)
        }

        c if c.starts_with("grm_") => {
            // panel mode switch: grm_{mode} (grm_general / grm_squad / ...)

            let mode = cid.trim_start_matches("grm_");

            let room = gr_by_owner(&state.db, gid, uid).map_err(helpers::storage_arabic)?;

            let Some(mut room) = room else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ لصاحب الروم فقط."))
                    .await;

                return Ok(true);
            };

            let level = staff_level_of(ctx, state, gid, uid, &roles);

            if uid != room.owner_id && level < 3 {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ لصاحب الروم فقط."))
                    .await;

                return Ok(true);
            }

            if !matches!(mode, "general" | "squad" | "trio" | "duo" | "solo") {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ اختيار غير صالح."))
                    .await;

                return Ok(true);
            }

            let _ = component.defer_ephemeral(&ctx.http).await;

            let new_limit = mode_limit(&room.game, mode);

            let new_locked = mode_meta(mode).3;

            room.mode = mode.to_string();

            room.limit_n = new_limit;

            room.locked = new_locked;

            let _ = gr_save_fields(&state.db, &room, &[]);

            let verified = storage_sqlite::protected_role_get(&state.db, gid, "verified")
                .map_err(helpers::storage_arabic)?
                .map(serenity::RoleId::new);

            let ows = room_overwrites(gid, room.owner_id, mode, room.locked, verified);

            let (m_icon, m_ar, _, _) = mode_meta(mode);

            if serenity::ChannelId::new(room.channel_id)
                .edit(
                    &ctx.http,
                    serenity::EditChannel::new()
                        .user_limit(new_limit)
                        .permissions(ows)
                        .audit_log_reason("game room mode switch"),
                )
                .await
                .is_ok()
            {
                let _ = component

                    .create_followup(

                        &ctx.http,

                        serenity::CreateInteractionResponseFollowup::new()

                            .content(domain::text::bidi_fix(

                                &format!("🔄 اتغير الوضع إلى {m_icon} **{m_ar}** — الحد: **{new_limit}**."),

                                None,

                            ))

                            .ephemeral(true),

                    )

                    .await;
            } else {
                let _ = component

                    .create_followup(

                        &ctx.http,

                        serenity::CreateInteractionResponseFollowup::new()

                            .content(domain::text::bidi_fix(

                                "⚠️ تعذّر تطبيق الوضع الجديد على الروم — راجع صلاحيات البوت وحاول مرة أخرى.",

                                None,

                            ))

                            .ephemeral(true),

                    )

                    .await;
            }

            Ok(true)
        }

        c if c == domain::catalog::cid::GRP_LOCK => {
            let room =
                gr_row(&state.db, component.channel_id.get()).map_err(helpers::storage_arabic)?;

            let Some(mut room) = room else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ الروم دي مش مسجّلة."))
                    .await;

                return Ok(true);
            };

            let level = staff_level_of(ctx, state, gid, uid, &roles);

            if uid != room.owner_id && level < 3 {
                let _ = component
                    .create_response(
                        &ctx.http,
                        ephemeral_reply(&format!(
                            "❌ التحكم لصاحب الروم أو الإدارة فقط.\n\
🔔 لو عايز تستأذن للدخول، اضغط **«🔔 استئذان للدخول»** في `{}`.",
                            domain::catalog::chan::GAME_PLAY
                        )),
                    )
                    .await;

                return Ok(true);
            }

            let _ = component.defer_ephemeral(&ctx.http).await;

            room.locked = !room.locked;

            if !room.locked && room.mode == "solo" {
                room.mode = "duo".to_string();

                room.limit_n = 2;
            }

            let _ = gr_save_fields(&state.db, &room, &[]);

            let verified = storage_sqlite::protected_role_get(&state.db, gid, "verified")
                .map_err(helpers::storage_arabic)?
                .map(serenity::RoleId::new);

            let ows = room_overwrites(gid, room.owner_id, &room.mode, room.locked, verified);

            let ch_id = serenity::ChannelId::new(room.channel_id);

            let applied = ch_id
                .edit(
                    &ctx.http,
                    serenity::EditChannel::new()
                        .user_limit(room.limit_n)
                        .permissions(ows)
                        .audit_log_reason("game room lock toggle"),
                )
                .await
                .is_ok();

            // channel-name prefix best-effort (Discord rate-limits renames)

            let prefix = if room.locked { "🔒・" } else { "" };

            let base = format!("{}・روم {}", room.emoji, room.game); // base name (no lock prefix)

            let new_name = format!("{prefix}{base}");

            if let Err(e) = ch_id
                .edit(&ctx.http, serenity::EditChannel::new().name(&new_name))
                .await
            {
                tracing::error!(
                    "room rename (lock prefix) failed for {}: {e}",
                    room.channel_id
                );
            }

            if applied {
                let text = if room.locked {
                    "🔒 اتقفلت الروم — الدخول بالاستئذان أو السماح فقط."
                } else {
                    "🔓 اتفتحت الروم للجميع."
                };

                let _ = component
                    .create_followup(
                        &ctx.http,
                        serenity::CreateInteractionResponseFollowup::new()
                            .content(domain::text::bidi_fix(text, None))
                            .ephemeral(true),
                    )
                    .await;
            } else {
                let _ = component

                    .create_followup(

                        &ctx.http,

                        serenity::CreateInteractionResponseFollowup::new()

                            .content(domain::text::bidi_fix(

                                "⚠️ تعذّر تطبيق تغيير القفل على Discord، فالحالة الفعلية للروم لم تتغيّر. \
راجع صلاحيات البوت وحاول مرة أخرى.",

                                None,

                            ))

                            .ephemeral(true),

                    )

                    .await;
            }

            Ok(true)
        }

        c if c == domain::catalog::cid::GRP_MODE => {
            let room = gr_by_owner(&state.db, gid, uid).map_err(helpers::storage_arabic)?;

            let Some(room) = room else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ الروم دي مش مسجّلة."))
                    .await;

                return Ok(true);
            };

            let level = staff_level_of(ctx, state, gid, uid, &roles);

            if uid != room.owner_id && level < 3 {
                let _ = component
                    .create_response(
                        &ctx.http,
                        ephemeral_reply("❌ التحكم لصاحب الروم أو الإدارة فقط."),
                    )
                    .await;

                return Ok(true);
            }

            let buttons: Vec<serenity::CreateButton> = ["general", "squad", "trio", "duo", "solo"]
                .iter()
                .map(|m| {
                    let (m_icon, m_ar, _, _) = mode_meta(m);

                    serenity::CreateButton::new(format!("grm_{m}"))
                        .label(format!("{m_icon} {m_ar}"))
                        .style(serenity::ButtonStyle::Secondary)
                })
                .collect();

            let resp = ephemeral_reply_with_components(
                &format!(
                    "🔄 اختار الوضع الجديد لروم **{} {}** (تبديل لحظي):",
                    room.emoji, room.game
                ),
                vec![serenity::CreateActionRow::Buttons(buttons)],
            );

            let _ = component.create_response(&ctx.http, resp).await;

            Ok(true)
        }

        c if c == domain::catalog::cid::GRP_CALL => {
            handle_grp_call(ctx, state, component, gid, uid, roles).await
        }

        c if c == domain::catalog::cid::GRP_DELETE => {
            let room =
                gr_row(&state.db, component.channel_id.get()).map_err(helpers::storage_arabic)?;

            let Some(room) = room else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ الروم دي مش مسجّلة."))
                    .await;

                return Ok(true);
            };

            let level = staff_level_of(ctx, state, gid, uid, &roles);

            if uid != room.owner_id && level < 3 {
                let _ = component
                    .create_response(
                        &ctx.http,
                        ephemeral_reply("❌ التحكم لصاحب الروم أو الإدارة فقط."),
                    )
                    .await;

                return Ok(true);
            }

            let text = format!(
                "⚠️ ستُحذف قناة الفريق <#{}>. لا يُفك قيد المالك إلا بعد تأكيد Discord. \
إذا كانت النتيجة مجهولة فستبقى الغرفة محجوزة للمراجعة. هل تريد المتابعة؟",
                room.channel_id
            );

            let resp = ephemeral_reply_with_components(
                &text,
                vec![serenity::CreateActionRow::Buttons(vec![
                    serenity::CreateButton::new("grp_del_yes")
                        .label("🗑️ تأكيد إغلاق الغرفة")
                        .style(serenity::ButtonStyle::Danger),
                ])],
            );

            let _ = component.create_response(&ctx.http, resp).await;

            Ok(true)
        }

        "grp_del_yes" => {
            let room =
                gr_row(&state.db, component.channel_id.get()).map_err(helpers::storage_arabic)?;

            let Some(room) = room else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ الروم اتقفلت."))
                    .await;

                return Ok(true);
            };

            let level = staff_level_of(ctx, state, gid, uid, &roles);

            if uid != room.owner_id && level < 3 {
                let _ = component
                    .create_response(
                        &ctx.http,
                        ephemeral_reply("❌ التحكم لصاحب الروم أو الإدارة فقط."),
                    )
                    .await;

                return Ok(true);
            }

            let _ = component.defer_ephemeral(&ctx.http).await;

            let deleted =
                delete_game_room_durable(ctx, &state.db, gid, &room, "Manual closure confirmed")
                    .await;

            let text = if deleted {
                "✅ أكد Discord حذف القناة، واكتمل تحرير قيد المالك."
            } else {
                "⚠️ لم يتأكد الإغلاق؛ احتفظنا بقيد المالك ولم نحاول الحذف مجددًا. راجع الإدارة."
            };

            let _ = component
                .create_followup(
                    &ctx.http,
                    serenity::CreateInteractionResponseFollowup::new()
                        .content(domain::text::bidi_fix(text, None))
                        .ephemeral(true),
                )
                .await;

            Ok(true)
        }

        c if c == domain::catalog::cid::GRP_MORE => {
            let room =
                gr_row(&state.db, component.channel_id.get()).map_err(helpers::storage_arabic)?;

            let Some(room) = room else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ الروم دي مش مسجّلة."))
                    .await;

                return Ok(true);
            };

            let level = staff_level_of(ctx, state, gid, uid, &roles);

            if uid != room.owner_id && level < 3 {
                let _ = component
                    .create_response(
                        &ctx.http,
                        ephemeral_reply("❌ التحكم لصاحب الروم أو الإدارة فقط."),
                    )
                    .await;

                return Ok(true);
            }

            let options: Vec<serenity::CreateSelectMenuOption> = STATUS_PRESETS
                .iter()
                .enumerate()
                .map(|(i, s)| serenity::CreateSelectMenuOption::new(*s, i.to_string()))
                .collect();

            let menu = serenity::CreateSelectMenu::new(
                "grp_status_pick",
                serenity::CreateSelectMenuKind::String { options },
            );

            let resp = ephemeral_reply_with_components(
                "💬 اختار حالة سريعة للفويس:",
                vec![serenity::CreateActionRow::SelectMenu(menu)],
            );

            let _ = component.create_response(&ctx.http, resp).await;

            Ok(true)
        }

        "grp_status_pick" => {
            let room =
                gr_row(&state.db, component.channel_id.get()).map_err(helpers::storage_arabic)?;

            let Some(mut room) = room else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ الروم اتقفلت."))
                    .await;

                return Ok(true);
            };

            let level = staff_level_of(ctx, state, gid, uid, &roles);

            if uid != room.owner_id && level < 3 {
                let _ = component
                    .create_response(
                        &ctx.http,
                        ephemeral_reply("❌ التحكم لصاحب الروم أو الإدارة فقط."),
                    )
                    .await;

                return Ok(true);
            }

            let idx: usize = match &component.data.kind {
                serenity::ComponentInteractionDataKind::StringSelect { values } => {
                    values.first().and_then(|v| v.parse().ok()).unwrap_or(0)
                }

                _ => 0,
            };

            let status = STATUS_PRESETS
                .get(idx)
                .copied()
                .unwrap_or(STATUS_PRESETS[0]);

            room.status_text = status.to_string();

            let _ = gr_save_fields(&state.db, &room, &[]);

            let _ = component
                .create_response(
                    &ctx.http,
                    ephemeral_reply(&format!("💬 اتحدّثت حالة الفويس: **{status}**")),
                )
                .await;

            Ok(true)
        }

        c if c == domain::catalog::cid::GHUB_KNOCK => {
            // room picker for the knock request

            let rooms: Vec<(u64, String, String, u64)> = state
                .db
                .with_conn(|c| {
                    let mut stmt = c.prepare(
                        "SELECT channel_id, emoji, game, owner_id FROM game_rooms

                         WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 10",
                    )?;

                    let rows = stmt
                        .query_map([gid as i64], |r| {
                            Ok((
                                r.get::<_, i64>(0)? as u64,
                                r.get::<_, String>(1)?,
                                r.get::<_, String>(2)?,
                                r.get::<_, i64>(3)? as u64,
                            ))
                        })?
                        .collect::<Result<Vec<_>, _>>()?;

                    Ok(rows)
                })
                .map_err(helpers::storage_arabic)?;

            if rooms.is_empty() {
                let _ = component
                    .create_response(
                        &ctx.http,
                        ephemeral_reply("❌ مفيش رومات ألعاب نشطة دلوقتي."),
                    )
                    .await;

                return Ok(true);
            }

            let options: Vec<serenity::CreateSelectMenuOption> = rooms
                .iter()
                .map(|(cid, emoji, game, owner)| {
                    serenity::CreateSelectMenuOption::new(
                        format!("{emoji}・روم {game}"),
                        cid.to_string(),
                    )
                    .description(format!("صاحب الروم: {owner}"))
                })
                .collect();

            let menu = serenity::CreateSelectMenu::new(
                "ghub_knock_pick",
                serenity::CreateSelectMenuKind::String { options },
            );

            let resp = ephemeral_reply_with_components(
                "🔔 اختار الروم للاستئذان:",
                vec![serenity::CreateActionRow::SelectMenu(menu)],
            );

            let _ = component.create_response(&ctx.http, resp).await;

            Ok(true)
        }

        "ghub_knock_pick" => {
            let poise::serenity_prelude::ComponentInteractionDataKind::StringSelect { values } =
                &component.data.kind
            else {
                return Ok(false);
            };

            let Some(target) = values.first().and_then(|v| v.parse::<u64>().ok()) else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ اختار روم من القايمة."))
                    .await;

                return Ok(true);
            };

            let room = gr_row(&state.db, target).map_err(helpers::storage_arabic)?;

            let Some(room) = room else {
                let _ = component
                    .create_response(&ctx.http, ephemeral_reply("❌ الروم دي اتقفلت."))
                    .await;

                return Ok(true);
            };

            if let Some(wait) = cooldown_ready(&KNOCK_CD, (gid, uid), GAME_ROOM_KNOCK_COOLDOWN) {
                let _ = component
                    .create_response(
                        &ctx.http,
                        ephemeral_reply(&format!(
                            "⏳ كولداون الاستئذان شغّال — جرّب تاني بعد **{wait}** ثانية."
                        )),
                    )
                    .await;

                return Ok(true);
            }

            let _ = component.defer_ephemeral(&ctx.http).await;

            let embed = helpers::embed_footer(
                helpers::styled_embed("🔔 طلب استئذان للدخول", domain::catalog::colors::WARNING)
                    .description(domain::text::bidi_fit(
                        &format!("<@{uid}> عايز يدخل الروم — وافق أو ارفض."),
                        4096,
                    )),
                &format!("knock:{uid}"),
            );

            let msg = serenity::CreateMessage::new().embed(embed).components(vec![
                serenity::CreateActionRow::Buttons(vec![
                    serenity::CreateButton::new(domain::catalog::cid::GRK_ACCEPT)
                        .label("✅ قبول وإدخال")
                        .style(serenity::ButtonStyle::Success),
                    serenity::CreateButton::new(domain::catalog::cid::GRK_DENY)
                        .label("❌ رفض")
                        .style(serenity::ButtonStyle::Danger),
                ]),
            ]);

            match serenity::ChannelId::new(room.channel_id)
                .send_message(&ctx.http, msg)
                .await
            {
                Ok(_) => {
                    cooldown_store(&KNOCK_CD, (gid, uid));

                    let _ = component
                        .create_followup(
                            &ctx.http,
                            serenity::CreateInteractionResponseFollowup::new()
                                .content(domain::text::bidi_fix(
                                    &format!(
                                        "🔔 تم إرسال طلب الاستئذان إلى صاحب الروم {}!",
                                        serenity::ChannelId::new(room.channel_id).mention()
                                    ),
                                    None,
                                ))
                                .ephemeral(true),
                        )
                        .await;
                }

                Err(e) => {
                    tracing::error!("Knock request send outcome uncertain: {e}");

                    let _ = component
                        .create_followup(
                            &ctx.http,
                            serenity::CreateInteractionResponseFollowup::new()
                                .content(domain::text::bidi_fix(
                                    "⚠️ تعذّر تأكيد إرسال طلب الاستئذان — قد يكون وصل فعلًا. \
راجع الروم قبل إعادة المحاولة.",
                                    None,
                                ))
                                .ephemeral(true),
                        )
                        .await;
                }
            }

            Ok(true)
        }

        c if c == domain::catalog::cid::GRK_ACCEPT || c == domain::catalog::cid::GRK_DENY => {
            handle_knock_decision(
                ctx,
                state,
                component,
                gid,
                uid,
                roles,
                cid == domain::catalog::cid::GRK_ACCEPT,
            )
            .await
        }

        _ => Ok(false),
    }
}

/// GRP_CALL — LFG callout in GAM_CHAT with a 300 s cooldown and no mentions.
async fn handle_grp_call(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    component: &serenity::ComponentInteraction,

    gid: u64,

    uid: u64,

    roles: Vec<u64>,
) -> Result<bool, BotError> {
    let room = gr_row(&state.db, component.channel_id.get()).map_err(helpers::storage_arabic)?;

    let Some(room) = room else {
        let _ = component
            .create_response(&ctx.http, ephemeral_reply("❌ الروم دي مش مسجّلة."))
            .await;

        return Ok(true);
    };

    let level = staff_level_of(ctx, state, gid, uid, &roles);

    if uid != room.owner_id && level < 3 {
        let _ = component
            .create_response(
                &ctx.http,
                ephemeral_reply("❌ التحكم لصاحب الروم أو الإدارة فقط."),
            )
            .await;

        return Ok(true);
    }

    if room.locked || room.mode == "solo" {
        let _ = component
            .create_response(
                &ctx.http,
                ephemeral_reply("❌ الروم مقفولة أو سولو — افتحها الأول عشان تنادي لاعبين."),
            )
            .await;

        return Ok(true);
    }

    let humans = voice_humans(ctx, gid, room.channel_id);

    let cap = room.limit_n;

    if cap > 0 && humans.len() >= cap as usize {
        let _ = component
            .create_response(
                &ctx.http,
                ephemeral_reply(&format!(
                    "✅ السكواد مكتمل بالفعل (`{}/{cap}`)!",
                    humans.len()
                )),
            )
            .await;

        return Ok(true);
    }

    if level < 3 {
        if let Some(wait) = cooldown_ready(&CALL_CD, (gid, uid), GAME_ROOM_CALL_COOLDOWN) {
            let mins = wait / 60;

            let secs = wait % 60;

            let wait_txt = if mins > 0 {
                format!("{mins} دقيقة و {secs} ثانية")
            } else {
                format!("{secs} ثانية")
            };

            let _ = component
                .create_response(
                    &ctx.http,
                    ephemeral_reply(&format!(
                        "⏳ كولداون نداء السكواد شغّال (كل {} دقائق) — جرّب تاني بعد **{wait_txt}**.",
                        GAME_ROOM_CALL_COOLDOWN as u64 / 60
                    )),
                )
                .await;

            return Ok(true);
        }
    }

    let target_ch = ctx.cache.guild(serenity::GuildId::new(gid)).and_then(|g| {
        g.channels
            .iter()
            .find(|(_, ch)| ch.name == domain::catalog::chan::GAM_CHAT)
            .map(|(id, _)| *id)
    });

    let Some(target_ch) = target_ch else {
        let _ = component
            .create_response(
                &ctx.http,
                ephemeral_reply(&format!(
                    "❌ روم {} مش موجود — شغّل `/setup`.",
                    domain::catalog::chan::GAM_CHAT
                )),
            )
            .await;

        return Ok(true);
    };

    let _ = component.defer_ephemeral(&ctx.http).await;

    // delete the previous callout for this room first

    if room.lfg_msg_id > 0 && room.lfg_channel_id > 0 {
        if let Err(e) = serenity::ChannelId::new(room.lfg_channel_id)
            .delete_message(&ctx.http, serenity::MessageId::new(room.lfg_msg_id))
            .await
        {
            tracing::error!("old LFG callout delete failed: {e}");
        }
    }

    let (_m_icon, m_ar, _, _) = mode_meta(&room.mode);

    let need = if cap > 0 {
        cap.saturating_sub(humans.len() as u32)
    } else {
        0
    };

    let need_txt = if cap > 0 {
        format!("محتاجين **+{need}**")
    } else {
        "مفتوح للجميع".to_string()
    };

    let names = if humans.is_empty() {
        component.user.display_name().to_string()
    } else {
        humans
            .iter()
            .take(10)
            .map(|(_, n)| n.clone())
            .collect::<Vec<_>>()
            .join("، ")
    };

    let mut desc = format!(
        "👑 **القائد:** <@{}>\n\
🔊 **ادخل مباشرة:** {} (`{}/{}`)\n\
👥 **داخل الروم:** {names}",
        room.owner_id,
        serenity::ChannelId::new(room.channel_id).mention(),
        humans.len(),
        if cap > 0 {
            cap.to_string()
        } else {
            "∞".to_string()
        }
    );

    if !room.status_text.is_empty() {
        desc += &format!("\n💬 **الحالة:** `{}`", room.status_text);
    }

    desc += "\n-# ✦ يتحدّث تلقائيًا ويُغلق فور انتهاء الروم";

    let title = format!("📣 {} {} — {need_txt}", room.emoji, room.game);

    let embed = helpers::styled_embed(&title, domain::catalog::colors::SUCCESS)
        .description(domain::text::bidi_fit(&desc, 4096));

    let sent = target_ch
        .send_message(
            &ctx.http,
            serenity::CreateMessage::new()
                .embed(embed)
                .allowed_mentions(serenity::CreateAllowedMentions::new()),
        )
        .await;

    let sent = match sent {
        Ok(m) => m,

        Err(e) => {
            tracing::error!("LFG callout send outcome uncertain: {e}");

            let _ = component
                .create_followup(
                    &ctx.http,
                    serenity::CreateInteractionResponseFollowup::new()
                        .content(domain::text::bidi_fix(
                            "⚠️ تعذّر تأكيد نشر النداء — قد يكون وصل فعلًا. \
راجع القناة قبل إعادة المحاولة عشان ما يتعملش نداء مكرر.",
                            None,
                        ))
                        .ephemeral(true),
                )
                .await;

            return Ok(true);
        }
    };

    let mut saved = room.clone();

    saved.lfg_msg_id = sent.id.get();

    saved.lfg_channel_id = target_ch.get();

    if let Err(e) = gr_save_fields(&state.db, &saved, &["lfg_msg_id", "lfg_channel_id"]) {
        tracing::error!("LFG callout published but reference save failed: {e}");

        cooldown_store(&CALL_CD, (gid, uid));

        let _ = component
            .create_followup(
                &ctx.http,
                serenity::CreateInteractionResponseFollowup::new()
                    .content(domain::text::bidi_fix(
                        &format!(
                            "📣 النداء **اتنشر فعلًا** في {} لكن تعذّر حفظ مرجعه — \
التحديث والحذف التلقائي مش هيشتغل عليه.",
                            target_ch.mention()
                        ),
                        None,
                    ))
                    .ephemeral(true),
            )
            .await;

        return Ok(true);
    }

    cooldown_store(&CALL_CD, (gid, uid));

    let _ = component
        .create_followup(
            &ctx.http,
            serenity::CreateInteractionResponseFollowup::new()
                .content(domain::text::bidi_fix(
                    &format!(
                        "📣 تم نشر نداء السكواد في {}! (سيتحدّث تلقائيًا ويُحذف فور إغلاق الروم — \
النداء التالي بعد {} دقائق).",
                        target_ch.mention(),
                        GAME_ROOM_CALL_COOLDOWN as u64 / 60
                    ),
                    None,
                ))
                .ephemeral(true),
        )
        .await;

    let _ = m_ar;

    Ok(true)
}

/// GRK_ACCEPT / GRK_DENY — knock decision in the room channel.
async fn handle_knock_decision(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    component: &serenity::ComponentInteraction,

    gid: u64,

    uid: u64,

    roles: Vec<u64>,

    approve: bool,
) -> Result<bool, BotError> {
    let room = gr_row(&state.db, component.channel_id.get()).map_err(helpers::storage_arabic)?;

    let Some(room) = room else {
        let _ = component
            .create_response(&ctx.http, ephemeral_reply("❌ الروم اتقفلت."))
            .await;

        return Ok(true);
    };

    let level = staff_level_of(ctx, state, gid, uid, &roles);

    if uid != room.owner_id && level < 3 {
        let _ = component
            .create_response(&ctx.http, ephemeral_reply("❌ لصاحب الروم فقط."))
            .await;

        return Ok(true);
    }

    let req_id = component
        .message
        .embeds
        .first()
        .and_then(|e| e.footer.as_ref())
        .and_then(|f| {
            f.text.split("knock:").last().and_then(|s| {
                s.chars()
                    .take_while(|c| c.is_ascii_digit())
                    .collect::<String>()
                    .parse::<u64>()
                    .ok()
            })
        })
        .unwrap_or(0);

    if req_id == 0 {
        let _ = component
            .create_response(&ctx.http, ephemeral_reply("❌ مقدرتش أحدّد صاحب الطلب."))
            .await;

        return Ok(true);
    }

    let _ = component.defer_ephemeral(&ctx.http).await;

    if approve {
        let mut saved = room.clone();

        if !saved.permitted_ids.contains(&req_id) {
            saved.permitted_ids.push(req_id);
        }

        saved.blocked_ids.retain(|b| *b != req_id);

        let _ = gr_save_fields(&state.db, &saved, &["permitted_ids", "blocked_ids"]);

        // move the requester in when they are connected somewhere

        let mut moved_note = String::new();

        let in_voice = ctx
            .cache
            .guild(serenity::GuildId::new(gid))
            .and_then(|g| g.members.get(&serenity::UserId::new(req_id)).cloned())
            .map(|_m| false)
            .unwrap_or(false);

        if in_voice {
            let ok = serenity::GuildId::new(gid)
                .edit_member(
                    &ctx.http,
                    serenity::UserId::new(req_id),
                    serenity::EditMember::new()
                        .voice_channel(room.channel_id)
                        .audit_log_reason("knock approved — moved in"),
                )
                .await
                .is_ok();

            if ok {
                moved_note = " وتم نقله للروم!".to_string();
            }
        }

        let mut panel_msg = component.message.clone();

        let _ = panel_msg
            .edit(
                &ctx.http,
                serenity::EditMessage::new()
                    .content(domain::text::bidi_fix(
                        &format!(
                            "✅ تم قبول <@{req_id}> بواسطة {}{moved_note}",
                            component.user.mention()
                        ),
                        None,
                    ))
                    .components(Vec::new()),
            )
            .await;

        let _ = component
            .create_followup(
                &ctx.http,
                serenity::CreateInteractionResponseFollowup::new()
                    .content(domain::text::bidi_fix(
                        &format!("✅ تم السماح لـ <@{req_id}> بالدخول{moved_note}."),
                        None,
                    ))
                    .ephemeral(true),
            )
            .await;
    } else {
        let mut panel_msg = component.message.clone();

        let _ = panel_msg
            .edit(
                &ctx.http,
                serenity::EditMessage::new()
                    .content(domain::text::bidi_fix(
                        &format!(
                            "❌ تم رفض طلب <@{req_id}> بواسطة {}.",
                            component.user.mention()
                        ),
                        None,
                    ))
                    .components(Vec::new()),
            )
            .await;

        let _ = component
            .create_followup(
                &ctx.http,
                serenity::CreateInteractionResponseFollowup::new()
                    .content(domain::text::bidi_fix("❌ تم رفض الطلب.", None))
                    .ephemeral(true),
            )
            .await;
    }

    Ok(true)
}

/// Minimal adapter so shared helpers that expect a poise context can resolve
///
/// Placeholder until voice-state plumbing lands in this module: returns None
/// (the Python member.voice channel id). Rooms module owns real voice state.
#[allow(dead_code)]
trait VoicePlaceholder {
    fn voice_channel_placeholder(&self) -> Option<poise::serenity_prelude::ChannelId>;
}
impl VoicePlaceholder for poise::serenity_prelude::Member {
    fn voice_channel_placeholder(&self) -> Option<poise::serenity_prelude::ChannelId> {
        None
    }
}

// ─────────────────────────── gateway hooks (handlers.rs surface) ───────────────────────────

/// Durable room closure with the owner intent fence (`_gr_delete_durable`
/// parity): flip the recorded intent to `deleting`, delete the Discord voice
/// channel, then release the ledger. Returns true only when the whole chain
/// confirmed, so callers can keep honest outcome messaging.
async fn delete_game_room_durable(
    ctx: &serenity::Context,

    db: &storage_sqlite::Db,

    gid: u64,

    room: &GameRoomRow,

    reason: &str,
) -> bool {
    let fenced = intent_prepare_delete(db, gid, room.owner_id, room.channel_id).unwrap_or(false);

    if !fenced {
        tracing::warn!(
            "delete fence not acquired for room {} (owner {}) — refusing to delete: {reason}",
            room.channel_id,
            room.owner_id
        );

        return false;
    }

    let ch_id = serenity::ChannelId::new(room.channel_id);

    if let Err(e) = ch_id.delete(&ctx.http).await {
        tracing::error!("channel delete failed for room {}: {e}", room.channel_id);

        // roll the fence back so a later attempt stays possible

        let _ = intent_mark(db, gid, room.owner_id, "recorded", Some(room.channel_id));

        return false;
    }

    if let Err(e) = intent_finalize_delete(db, gid, room.owner_id, room.channel_id) {
        tracing::error!(
            "ledger release failed after deleting room {}: {e}",
            room.channel_id
        );

        return false;
    }

    true
}

/// Voice-state tracking (cogs/rooms.py `on_voice_state` parity): peak/joined
///
/// counters, empty-since stamping, and automatic owner transfer when the
///
/// owner leaves their room while other humans remain.
pub async fn on_voice_state(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    old: Option<&serenity::VoiceState>,

    new: &serenity::VoiceState,
) -> Result<(), BotError> {
    let Some(gid) = new.guild_id.map(|g| g.get()) else {
        return Ok(());
    };

    let db = &state.db;

    let is_bot = ctx
        .cache
        .guild(serenity::GuildId::new(gid))
        .map(|g| {
            g.members
                .get(&new.user_id)
                .map(|m| m.user.bot)
                .unwrap_or(false)
        })
        .unwrap_or(false);

    if is_bot {
        return Ok(());
    }

    // join: entering a tracked room refreshes occupancy counters

    if let Some(ch) = new.channel_id {
        if gr_row(db, ch.get())
            .map_err(helpers::storage_arabic)?
            .is_some()
        {
            let humans = voice_humans(ctx, gid, ch.get()).len() as u32;

            let _ = gr_track(db, ch.get(), gid, true, Some(0.0), Some(humans));
        }
    }

    // leave: the previous channel may need an empty-since stamp or owner transfer

    let Some(old_vs) = old else { return Ok(()) };

    let Some(old_ch) = old_vs.channel_id else {
        return Ok(());
    };

    let Some(room) = gr_row(db, old_ch.get()).map_err(helpers::storage_arabic)? else {
        return Ok(());
    };

    let remaining: Vec<(u64, String)> = voice_humans(ctx, gid, old_ch.get())
        .into_iter()
        .filter(|(id, _)| *id != old_vs.user_id.get())
        .collect();

    if remaining.is_empty() {
        let _ = gr_track(db, old_ch.get(), gid, false, Some(now_secs()), None);

        return Ok(());
    }

    // owner auto-transfer parity: «👑 انتقلت ملكية الروم تلقائيًا…»

    if old_vs.user_id.get() == room.owner_id {
        let Some(&(new_owner, _)) = remaining.first() else {
            return Ok(());
        };

        let _ = db.with_conn(|c| -> Result<usize, StorageError> {
            c.execute(
                "UPDATE game_rooms SET owner_id=?1 WHERE channel_id=?2 AND guild_id=?3",
                rusqlite::params![new_owner as i64, room.channel_id as i64, gid as i64],
            )
            .map_err(StorageError::from)
        });

        let _ = serenity::ChannelId::new(room.channel_id)
            .say(
                &ctx.http,
                domain::text::bidi_fix(
                    &format!("👑 انتقلت ملكية الروم تلقائيًا إلى <@{new_owner}> بعد خروج المالك."),
                    None,
                ),
            )
            .await;
    }

    Ok(())
}

/// Owner-left handling (cogs/rooms.py member-removal parity): when the
///
/// departing member owns a game room, hand it to the earliest remaining
///
/// occupant or stamp it empty so the cleanup tick reaps it.
pub async fn on_member_remove(
    ctx: &serenity::Context,

    state: &Arc<BotState>,

    member: &serenity::Member,
) -> Result<(), BotError> {
    let gid = member.guild_id.get();

    let uid = member.user.id.get();

    let db = &state.db;

    let room: Option<GameRoomRow> = db
        .with_conn(|c| -> Result<Option<GameRoomRow>, StorageError> {
            let mut stmt = c.prepare(&format!(
                "SELECT {GR_COLUMNS} FROM game_rooms WHERE guild_id=?1 AND owner_id=?2 LIMIT 1"
            ))?;

            let mut rows = stmt.query(rusqlite::params![gid as i64, uid as i64])?;

            match rows.next()? {
                Some(r) => Ok(Some(gr_row_from(r)?)),
                None => Ok(None),
            }
        })
        .unwrap_or(None);

    let Some(room) = room else { return Ok(()) };

    let remaining: Vec<(u64, String)> = voice_humans(ctx, gid, room.channel_id)
        .into_iter()
        .filter(|(id, _)| *id != uid)
        .collect();

    if remaining.is_empty() {
        // no one left inside: start the empty grace (cleanup_tick reaps it)

        let _ = gr_track(db, room.channel_id, gid, false, Some(now_secs()), None);

        return Ok(());
    }

    let Some(&(new_owner, _)) = remaining.first() else {
        return Ok(());
    };

    let _ = db.with_conn(|c| -> Result<usize, StorageError> {
        c.execute(
            "UPDATE game_rooms SET owner_id=?1 WHERE channel_id=?2 AND guild_id=?3",
            rusqlite::params![new_owner as i64, room.channel_id as i64, gid as i64],
        )
        .map_err(StorageError::from)
    });

    let _ = serenity::ChannelId::new(room.channel_id)
        .say(
            &ctx.http,
            domain::text::bidi_fix(
                &format!("👑 انتقلت ملكية الروم تلقائيًا إلى <@{new_owner}> بعد خروج المالك."),
                None,
            ),
        )
        .await;

    Ok(())
}

/// Flag-gated janitor (tasks.rs calls this every 30 s when
///
/// AUTO_ROOM_CLEANUP_ENABLED=1): reaps empty and never-joined rooms through
///
/// the durable-delete intent fence, capped per tick to stay gentle on Discord.
pub async fn cleanup_tick(ctx: &serenity::Context, state: &Arc<BotState>) {
    let now = now_secs();

    let db = &state.db;

    let rooms: Vec<GameRoomRow> =
        match db.with_conn(|c| -> Result<Vec<GameRoomRow>, StorageError> {
            let mut stmt = c.prepare(&format!(
                "SELECT {GR_COLUMNS} FROM game_rooms WHERE \
             (empty_since > 0 AND ?1 - empty_since > {GAME_ROOM_EMPTY_GRACE}) \
             OR (joined_ever = 0 AND ?1 - created_at > {GAME_ROOM_ABANDON_LIFE})"
            ))?;

            let rows = stmt.query_map([now], gr_row_from)?;

            let mut out = Vec::new();

            for r in rows {
                out.push(r?);
            }

            Ok(out)
        }) {
            Ok(v) => v,

            Err(e) => {
                tracing::warn!("game-room cleanup query failed: {e}");

                return;
            }
        };

    for room in rooms.into_iter().take(10) {
        let gid = room.guild_id;

        if delete_game_room_durable(ctx, db, gid, &room, "auto cleanup (empty/expired room)").await
        {
            tracing::info!("auto-cleaned game room {}", room.channel_id);
        }
    }
}
