//! Typed repositories over the shared SQLite file.
//!
//! Every write runs in a single `BEGIN IMMEDIATE` transaction (parity with
//! the Python `db/*` modules), every ambiguous outcome is fenced (never
//! blindly retried), and the `xp_wipe_epochs` epoch guard applies to every
//! XP-affecting write exactly as `db/xp.py` does.

use crate::db::{Db, StorageError};
use chrono::Datelike;
use rusqlite::OptionalExtension;
use serde_json::{json, Value};

/// Maximum snowflake in a wipe epoch fence computation.
// Port of db/wipe.py's epoch fence constant; wired into wipe commands in phase 2.
#[allow(dead_code)]
const WIPE_CUTOFF_GUARD: i64 = 0;

/// Extracts a guild-scoped wipe table list (tables with a `guild_id`
/// column), mirroring `db/wipe.py` auto-enumeration.
pub fn guild_scoped_tables(conn: &rusqlite::Connection) -> Result<Vec<String>, StorageError> {
    let tables: Vec<String> = {
        let mut stmt = conn.prepare(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
        )?;
        let rows = stmt
            .query_map([], |r| r.get::<_, String>(0))?
            .collect::<Result<Vec<_>, _>>()?;
        rows
    };
    let mut out = Vec::new();
    for t in tables {
        if t == "xp_wipe_epochs" {
            continue;
        }
        let has_guild: bool = {
            let mut stmt = conn.prepare(&format!("PRAGMA table_info(\"{t}\")"))?;
            let cols: Vec<String> = stmt
                .query_map([], |r| r.get::<_, String>(1))?
                .filter_map(|r| r.ok())
                .collect();
            cols.iter().any(|c| c == "guild_id")
        };
        if has_guild {
            out.push(t);
        }
    }
    Ok(out)
}

// ═══════════════════════════ guild_cfg ═══════════════════════════

/// Reads the guild configuration JSON document (default `{}`).
pub fn get_cfg(db: &Db, guild_id: u64) -> Result<Value, StorageError> {
    db.with_conn(|c| {
        let raw: Option<String> = c
            .query_row(
                "SELECT data FROM guild_cfg WHERE guild_id=?1",
                [guild_id as i64],
                |r| r.get(0),
            )
            .optional()?;
        Ok(raw
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_else(|| json!({})))
    })
}

/// Saves the whole config document (read-modify-write under one tx).
pub fn update_cfg(
    db: &Db,
    guild_id: u64,
    f: impl FnOnce(&mut Value),
) -> Result<Value, StorageError> {
    db.with_tx(|tx| {
        let raw: Option<String> = tx
            .query_row(
                "SELECT data FROM guild_cfg WHERE guild_id=?1",
                [guild_id as i64],
                |r| r.get(0),
            )
            .optional()?;
        let mut doc: Value = raw
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_else(|| json!({}));
        f(&mut doc);
        let text = serde_json::to_string(&doc)
            .map_err(|e| StorageError::Validation(format!("cfg json: {e}")))?;
        tx.execute(
            "INSERT INTO guild_cfg (guild_id, data) VALUES (?1, ?2)
             ON CONFLICT(guild_id) DO UPDATE SET data=excluded.data",
            rusqlite::params![guild_id as i64, text],
        )?;
        Ok(doc)
    })
}

// ═══════════════════════════ XP core ═══════════════════════════

/// Cairo period keys for an XP adjustment (month `%Y-%m`, week `%G-W%V`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PeriodKeys {
    pub month: String,
    pub week: String,
}

/// Result of an XP adjustment.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum XpOutcome {
    Applied {
        new_total: i64,
    },
    /// Negative delta larger than the balance — rejected, nothing changed.
    Insufficient,
    /// The interaction predates the wipe epoch fence.
    StaleEpoch,
}

/// Atomic XP adjustment with period ledgers + wipe epoch guard
/// (port of `db/xp.adjust_locked`).
pub fn xp_adjust(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    interaction_id: u64,
    delta: i64,
    periods: &PeriodKeys,
) -> Result<XpOutcome, StorageError> {
    db.with_tx(|tx| {
        // wipe epoch guard
        let cutoff: Option<i64> = tx
            .query_row(
                "SELECT cutoff_snowflake FROM xp_wipe_epochs WHERE guild_id=?1",
                [guild_id as i64],
                |r| r.get(0),
            )
            .optional()?;
        if let Some(cutoff) = cutoff {
            if interaction_id > 0 && (interaction_id as i64) <= cutoff {
                return Ok(XpOutcome::StaleEpoch);
            }
        }
        // main balance
        let current: i64 = tx
            .query_row(
                "SELECT xp FROM xp WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or(0);
        if delta < 0 && current + delta < 0 {
            return Ok(XpOutcome::Insufficient);
        }
        let new_total = current + delta;
        tx.execute(
            "INSERT INTO xp (guild_id, user_id, xp) VALUES (?1, ?2, ?3)
             ON CONFLICT(guild_id, user_id) DO UPDATE SET xp=excluded.xp",
            rusqlite::params![guild_id as i64, user_id as i64, new_total],
        )?;
        // period ledgers: symmetric deltas clamp at zero, positive upserts.
        // Columns: xp_month.month / xp_week.week; values come from `periods`.
        for (table, col) in [("xp_month", "month"), ("xp_week", "week")] {
            let key_value = key_value_for(col, periods);
            if delta >= 0 {
                tx.execute(
                    &format!(
                        "INSERT INTO {table} (guild_id, user_id, {col}, xp) VALUES (?1, ?2, ?3, ?4)
                         ON CONFLICT(guild_id, user_id, {col}) DO UPDATE SET xp=xp+excluded.xp"
                    ),
                    rusqlite::params![guild_id as i64, user_id as i64, key_value, delta],
                )?;
            } else {
                tx.execute(
                    &format!(
                        "UPDATE {table} SET xp=MAX(xp+?4, 0) WHERE guild_id=?1 AND user_id=?2 AND {col}=?3"
                    ),
                    rusqlite::params![guild_id as i64, user_id as i64, key_value, delta],
                )?;
            }
        }
        Ok(XpOutcome::Applied { new_total })
    })
}

/// Returns the period key matching the SQL column name.
fn key_value_for<'a>(col: &str, periods: &'a PeriodKeys) -> &'a str {
    if col == "month" {
        &periods.month
    } else {
        &periods.week
    }
}

/// Cairo-day floor for wipe epoch bookkeeping (parity with db/wipe.py); wired in phase 2.
#[allow(dead_code)]
fn now_millis_snowflake_floor(_interaction: u64) -> i64 {
    WIPE_CUTOFF_GUARD
}

/// Reads a member's total XP.
pub fn xp_balance(db: &Db, guild_id: u64, user_id: u64) -> Result<i64, StorageError> {
    db.with_conn(|c| {
        Ok(c.query_row(
            "SELECT xp FROM xp WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, user_id as i64],
            |r| r.get(0),
        )
        .optional()?
        .unwrap_or(0))
    })
}

/// A leaderboard row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LeaderRow {
    pub user_id: u64,
    pub xp: i64,
}

/// Top members for `xp` / `xp_month` / `xp_week` by key.
pub fn leaderboard(
    db: &Db,
    guild_id: u64,
    period: LeaderboardPeriod,
    key: &str,
    limit: u32,
) -> Result<Vec<LeaderRow>, StorageError> {
    let table = match period {
        LeaderboardPeriod::All => "xp",
        LeaderboardPeriod::Month => "xp_month",
        LeaderboardPeriod::Week => "xp_week",
    };
    let all_time = matches!(period, LeaderboardPeriod::All);
    let col = match period {
        LeaderboardPeriod::Month => "month",
        _ => "week",
    };
    let sql = if all_time {
        "SELECT user_id, xp FROM xp WHERE guild_id=?1 ORDER BY xp DESC LIMIT ?2".to_string()
    } else {
        format!("SELECT user_id, xp FROM {table} WHERE guild_id=?1 AND {col}=?3 ORDER BY xp DESC LIMIT ?2")
    };
    db.with_conn(|c| {
        let mut stmt = c.prepare(&sql)?;
        let rows = if all_time {
            let r = stmt
                .query_map(rusqlite::params![guild_id as i64, limit], |row| {
                    Ok(LeaderRow {
                        user_id: row.get::<_, i64>(0)? as u64,
                        xp: row.get(1)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            r
        } else {
            let r = stmt
                .query_map(rusqlite::params![guild_id as i64, limit, key], |row| {
                    Ok(LeaderRow {
                        user_id: row.get::<_, i64>(0)? as u64,
                        xp: row.get(1)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            r
        };
        Ok(rows)
    })
}

/// Leaderboard period selector.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LeaderboardPeriod {
    All,
    Month,
    Week,
}

/// Member's rank (COUNT of members with strictly more XP + 1).
pub fn xp_rank(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    period: LeaderboardPeriod,
    key: &str,
) -> Result<u64, StorageError> {
    let (table, col) = match period {
        LeaderboardPeriod::All => ("xp", None),
        LeaderboardPeriod::Month => ("xp_month", Some("month")),
        LeaderboardPeriod::Week => ("xp_week", Some("week")),
    };
    db.with_conn(|c| {
        let mine = if let Some(col) = col {
            let sql =
                format!("SELECT xp FROM {table} WHERE guild_id=?1 AND user_id=?2 AND {col}=?3");
            c.query_row(
                &sql,
                rusqlite::params![guild_id as i64, user_id as i64, key],
                |r| r.get::<_, i64>(0),
            )
            .optional()?
        } else {
            c.query_row(
                "SELECT xp FROM xp WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
                |r| r.get::<_, i64>(0),
            )
            .optional()?
        }
        .unwrap_or(0);
        let above = if let Some(col) = col {
            let sql =
                format!("SELECT COUNT(*) FROM {table} WHERE guild_id=?1 AND {col}=?2 AND xp > ?3");
            c.query_row(&sql, rusqlite::params![guild_id as i64, key, mine], |r| {
                r.get::<_, i64>(0)
            })?
        } else {
            c.query_row(
                "SELECT COUNT(*) FROM xp WHERE guild_id=?1 AND xp > ?2",
                rusqlite::params![guild_id as i64, mine],
                |r| r.get::<_, i64>(0),
            )?
        };
        Ok((above + 1) as u64)
    })
}

// ═══════════════════════════ daily streak ═══════════════════════════

/// `/daily` claim outcome (port of `db/daily.claim`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DailyClaim {
    Already {
        streak: u64,
        total: u64,
    },
    Claimed {
        streak: u64,
        xp: u64,
        total: u64,
        shield_used: bool,
    },
    /// Host clock rolled back behind the stored claim.
    ClockRollback,
}

/// Streak continuation rule: consecutive day → +1; one-day gap → shield
/// consumption when available; otherwise reset to 1.
pub fn next_streak(
    last_claim: &str,
    streak: u64,
    shield: u64,
    today: &str,
    yesterday: &str,
    two_days_ago: &str,
) -> (u64, bool) {
    if last_claim == today {
        return (streak.max(1), false);
    }
    if last_claim == yesterday {
        return (streak.max(1) + 1, false);
    }
    if last_claim == two_days_ago && shield > 0 {
        return (streak.max(1) + 1, true);
    }
    (1, false)
}

/// Atomic `/daily` claim (base + step×(streak-1), capped; Cairo day keys).
// 10 args mirror the Python daily-claim transaction's inputs 1:1 (parity over refactor).
#[allow(clippy::too_many_arguments)]
pub fn daily_claim(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    today: &str,
    yesterday: &str,
    two_days_ago: &str,
    base: u64,
    step: u64,
    max: u64,
    reward_interaction: u64,
) -> Result<DailyClaim, StorageError> {
    db.with_tx(|tx| {
        let row: Option<(String, u64, u64)> = tx
            .query_row(
                "SELECT last_claim, streak, total FROM daily_streak WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
                |r| Ok((r.get(0)?, r.get::<_, i64>(1)? as u64, r.get::<_, i64>(2)? as u64)),
            )
            .optional()?;
        let (last_claim, streak, total) = row.unwrap_or_default();
        if last_claim == today {
            return Ok(DailyClaim::Already { streak, total });
        }
        if !last_claim.is_empty() && last_claim.as_str() > today {
            return Ok(DailyClaim::ClockRollback);
        }
        let shield: u64 = tx
            .query_row(
                "SELECT streak_shield FROM user_cosmetics WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
                |r| r.get::<_, i64>(0).map(|v| v.max(0) as u64),
            )
            .optional()?
            .unwrap_or(0);
        let (new_streak, shield_used) =
            next_streak(&last_claim, streak, shield, today, yesterday, two_days_ago);
        let xp = base
            .saturating_add(step.saturating_mul(new_streak.saturating_sub(1)))
            .min(max);
        tx.execute(
            "INSERT INTO daily_streak (guild_id, user_id, last_claim, streak, total)
             VALUES (?1, ?2, ?3, ?4, ?5)
             ON CONFLICT(guild_id, user_id) DO UPDATE SET last_claim=excluded.last_claim,
             streak=excluded.streak, total=excluded.total",
            rusqlite::params![
                guild_id as i64,
                user_id as i64,
                today,
                new_streak as i64,
                (total + xp) as i64
            ],
        )?;
        if shield_used {
            tx.execute(
                "UPDATE user_cosmetics SET streak_shield=streak_shield-1 WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
            )?;
        }
        // XP write inside the same transaction (epoch-guarded)
        let cutoff: Option<i64> = tx
            .query_row(
                "SELECT cutoff_snowflake FROM xp_wipe_epochs WHERE guild_id=?1",
                [guild_id as i64],
                |r| r.get(0),
            )
            .optional()?;
        if let Some(c) = cutoff {
            if reward_interaction > 0 && reward_interaction as i64 <= c {
                return Ok(DailyClaim::ClockRollback);
            }
        }
        let month = month_key_of(today);
        let week = week_key_of(today);
        let cur: i64 = tx
            .query_row(
                "SELECT xp FROM xp WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or(0);
        let new_total = cur + xp as i64;
        tx.execute(
            "INSERT INTO xp (guild_id, user_id, xp) VALUES (?1, ?2, ?3)
             ON CONFLICT(guild_id, user_id) DO UPDATE SET xp=excluded.xp",
            rusqlite::params![guild_id as i64, user_id as i64, new_total],
        )?;
        tx.execute(
            "INSERT INTO xp_month (guild_id, user_id, month, xp) VALUES (?1, ?2, ?3, ?4)
             ON CONFLICT(guild_id, user_id, month) DO UPDATE SET xp=xp+excluded.xp",
            rusqlite::params![guild_id as i64, user_id as i64, month, xp as i64],
        )?;
        tx.execute(
            "INSERT INTO xp_week (guild_id, user_id, week, xp) VALUES (?1, ?2, ?3, ?4)
             ON CONFLICT(guild_id, user_id, week) DO UPDATE SET xp=xp+excluded.xp",
            rusqlite::params![guild_id as i64, user_id as i64, week, xp as i64],
        )?;
        Ok(DailyClaim::Claimed { streak: new_streak, xp, total: total + xp, shield_used })
    })
}

/// `%Y-%m` month key from a `%Y-%m-%d` day key.
pub fn month_key_of(day: &str) -> String {
    day.chars().take(7).collect()
}

/// `%G-W%V` ISO week key from a `%Y-%m-%d` day key (Cairo-local weeks).
pub fn week_key_of(day: &str) -> String {
    if let Ok(d) = chrono::NaiveDate::parse_from_str(day, "%Y-%m-%d") {
        let iso = d.iso_week();
        let iso_year = if d.month() == 12 && iso.week() == 1 {
            d.year() + 1
        } else if d.month() == 1 && iso.week() >= 52 {
            d.year() - 1
        } else {
            d.year()
        };
        format!("{iso_year}-W{:02}", iso.week())
    } else {
        day.chars().take(7).collect()
    }
}

// ═══════════════════════════ daily quests ═══════════════════════════

/// Marks one of the three daily quest slots (idempotent upsert).
/// Slots: 1 = participate, 2 = voice with brothers, 3 = clan spirit.
pub fn quest_mark(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    day: &str,
    slot: u8,
) -> Result<bool, StorageError> {
    let col = match slot {
        1 => "q1_done",
        2 => "q2_done",
        3 => "q3_done",
        _ => return Err(StorageError::Validation("quest slot must be 1..3".into())),
    };
    db.with_tx(|tx| {
        let changed = tx.execute(
            &format!(
                "INSERT INTO daily_quests (guild_id, user_id, day_key, {col}) VALUES (?1, ?2, ?3, 1)
                 ON CONFLICT(guild_id, user_id, day_key) DO UPDATE SET {col}=1
                 WHERE {col}=0"
            ),
            rusqlite::params![guild_id as i64, user_id as i64, day],
        )?;
        Ok(changed > 0)
    })
}

/// Quest state for one member/day.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct QuestState {
    pub q1: bool,
    pub q2: bool,
    pub q3: bool,
    pub bonus_claimed: bool,
}

/// Reads quest state.
pub fn quest_state(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    day: &str,
) -> Result<QuestState, StorageError> {
    db.with_conn(|c| {
        let row: Option<(i64, i64, i64, i64)> = c
            .query_row(
                "SELECT q1_done, q2_done, q3_done, bonus_claimed FROM daily_quests
                 WHERE guild_id=?1 AND user_id=?2 AND day_key=?3",
                rusqlite::params![guild_id as i64, user_id as i64, day],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()?;
        Ok(match row {
            Some((q1, q2, q3, b)) => QuestState {
                q1: q1 == 1,
                q2: q2 == 1,
                q3: q3 == 1,
                bonus_claimed: b == 1,
            },
            None => QuestState {
                q1: false,
                q2: false,
                q3: false,
                bonus_claimed: false,
            },
        })
    })
}

/// Claim result of the +150 completion bonus.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum QuestBonus {
    Granted,
    Incomplete,
    Already,
}

/// Atomically claims the completion bonus (+150 XP) when all 3 are done.
pub fn quest_claim_bonus(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    day: &str,
    bonus_xp: i64,
    reward_interaction: u64,
) -> Result<QuestBonus, StorageError> {
    db.with_tx(|tx| {
        let state: Option<(i64, i64, i64, i64)> = tx
            .query_row(
                "SELECT q1_done, q2_done, q3_done, bonus_claimed FROM daily_quests
                 WHERE guild_id=?1 AND user_id=?2 AND day_key=?3",
                rusqlite::params![guild_id as i64, user_id as i64, day],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()?;
        let Some((q1, q2, q3, b)) = state else {
            return Ok(QuestBonus::Incomplete);
        };
        if b == 1 {
            return Ok(QuestBonus::Already);
        }
        if !(q1 == 1 && q2 == 1 && q3 == 1) {
            return Ok(QuestBonus::Incomplete);
        }
        let cutoff: Option<i64> = tx
            .query_row(
                "SELECT cutoff_snowflake FROM xp_wipe_epochs WHERE guild_id=?1",
                [guild_id as i64],
                |r| r.get(0),
            )
            .optional()?;
        if let Some(c) = cutoff {
            if reward_interaction > 0 && reward_interaction as i64 <= c {
                return Ok(QuestBonus::Already);
            }
        }
        tx.execute(
            "UPDATE daily_quests SET bonus_claimed=1 WHERE guild_id=?1 AND user_id=?2 AND day_key=?3",
            rusqlite::params![guild_id as i64, user_id as i64, day],
        )?;
        let cur: i64 = tx
            .query_row(
                "SELECT xp FROM xp WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or(0);
        let new_total = cur + bonus_xp;
        tx.execute(
            "INSERT INTO xp (guild_id, user_id, xp) VALUES (?1, ?2, ?3)
             ON CONFLICT(guild_id, user_id) DO UPDATE SET xp=excluded.xp",
            rusqlite::params![guild_id as i64, user_id as i64, new_total],
        )?;
        let month = month_key_of(day);
        let week = week_key_of(day);
        tx.execute(
            "INSERT INTO xp_month (guild_id, user_id, month, xp) VALUES (?1, ?2, ?3, ?4)
             ON CONFLICT(guild_id, user_id, month) DO UPDATE SET xp=xp+excluded.xp",
            rusqlite::params![guild_id as i64, user_id as i64, month, bonus_xp],
        )?;
        tx.execute(
            "INSERT INTO xp_week (guild_id, user_id, week, xp) VALUES (?1, ?2, ?3, ?4)
             ON CONFLICT(guild_id, user_id, week) DO UPDATE SET xp=xp+excluded.xp",
            rusqlite::params![guild_id as i64, user_id as i64, week, bonus_xp],
        )?;
        Ok(QuestBonus::Granted)
    })
}

// ═══════════════════════════ gifts & receipts ═══════════════════════════

/// Gift transfer outcome (port of `db/gifts.transfer`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GiftOutcome {
    Sent {
        tax: i64,
        net: i64,
        sender_total: i64,
    },
    Replay,
    DailyLimit {
        remaining: i64,
    },
    Insufficient {
        balance: i64,
    },
    StaleEpoch,
    Conflict,
}

/// Atomic XP gift with 5% economy tax, idempotent by interaction id.
#[allow(clippy::too_many_arguments)]
pub fn gift_transfer(
    db: &Db,
    guild_id: u64,
    interaction_id: u64,
    sender: u64,
    recipient: u64,
    amount: i64,
    tax_rate_bps: i64,
    daily_limit: i64,
    day: &str,
    periods: &PeriodKeys,
) -> Result<GiftOutcome, StorageError> {
    db.with_tx(|tx| {
        // idempotency / conflict
        let existing: Option<(i64, i64, i64)> = tx
            .query_row(
                "SELECT sender_id, recipient_id, amount FROM gift_transfers WHERE guild_id=?1 AND interaction_id=?2",
                rusqlite::params![guild_id as i64, interaction_id as i64],
                |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?, r.get::<_, i64>(2)?)),
            )
            .optional()
            .map_err(StorageError::sql)?;
        if let Some((s, r_, a)) = existing {
            return if s == sender as i64 && r_ == recipient as i64 && a == amount {
                Ok(GiftOutcome::Replay)
            } else {
                Ok(GiftOutcome::Conflict)
            };
        }
        // wipe epoch guard
        let cutoff: Option<i64> = tx
            .query_row(
                "SELECT cutoff_snowflake FROM xp_wipe_epochs WHERE guild_id=?1",
                [guild_id as i64],
                |r| r.get(0),
            )
            .optional()?;
        if let Some(c) = cutoff {
            if interaction_id > 0 && (interaction_id as i64) <= c {
                return Ok(GiftOutcome::StaleEpoch);
            }
        }
        // daily cap
        let used: i64 = tx
            .query_row(
                "SELECT amount FROM gift_daily WHERE guild_id=?1 AND user_id=?2 AND day_key=?3",
                rusqlite::params![guild_id as i64, sender as i64, day],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or(0);
        if used + amount > daily_limit {
            return Ok(GiftOutcome::DailyLimit { remaining: (daily_limit - used).max(0) });
        }
        // balance
        let balance: i64 = tx
            .query_row(
                "SELECT xp FROM xp WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, sender as i64],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or(0);
        if balance < amount {
            return Ok(GiftOutcome::Insufficient { balance });
        }
        let tax = ((amount * tax_rate_bps).div_euclid(10_000)).max(1);
        let net = amount - tax;
        let sender_total = balance - amount;
        tx.execute(
            "UPDATE xp SET xp=?3 WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, sender as i64, sender_total],
        )?;
        let recip: i64 = tx
            .query_row(
                "SELECT xp FROM xp WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, recipient as i64],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or(0);
        tx.execute(
            "INSERT INTO xp (guild_id, user_id, xp) VALUES (?1, ?2, ?3)
             ON CONFLICT(guild_id, user_id) DO UPDATE SET xp=excluded.xp",
            rusqlite::params![guild_id as i64, recipient as i64, recip + net],
        )?;
        // period ledgers (sender negative, recipient positive)
        for (table, col) in [("xp_month", "month"), ("xp_week", "week")] {
            let kv = key_value_for(col, periods);
            tx.execute(
                &format!("UPDATE {table} SET xp=MAX(xp-?2,0) WHERE guild_id=?1 AND user_id=?3 AND {col}=?4"),
                rusqlite::params![guild_id as i64, amount, sender as i64, kv],
            )?;
            tx.execute(
                &format!("UPDATE {table} SET xp=xp+?2 WHERE guild_id=?1 AND user_id=?3 AND {col}=?4"),
                rusqlite::params![guild_id as i64, net, recipient as i64, kv],
            )?;
        }
        // ledgers
        tx.execute(
            "INSERT INTO gift_daily (guild_id, user_id, day_key, amount) VALUES (?1, ?2, ?3, ?4)
             ON CONFLICT(guild_id, user_id, day_key) DO UPDATE SET amount=amount+excluded.amount",
            rusqlite::params![guild_id as i64, sender as i64, day, amount],
        )?;
        tx.execute(
            "INSERT INTO gift_transfers (guild_id, interaction_id, sender_id, recipient_id, amount, net, day_key)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            rusqlite::params![
                guild_id as i64,
                interaction_id as i64,
                sender as i64,
                recipient as i64,
                amount,
                net,
                day
            ],
        )?;
        Ok(GiftOutcome::Sent { tax, net, sender_total })
    })
}

/// One receipt row (`db/receipts.recent`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReceiptRow {
    pub kind: &'static str, // "sent" | "received" | "purchase"
    pub other_id: u64,
    pub amount: i64,
}

/// Recent receipts for a member (gifts + cosmetics purchases).
pub fn receipts_recent(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    limit: u32,
) -> Result<Vec<ReceiptRow>, StorageError> {
    db.with_conn(|c| {
        let mut stmt = c.prepare(
            "SELECT interaction_id, sender_id, recipient_id, amount, net FROM gift_transfers
             WHERE guild_id=?1 AND (sender_id=?2 OR recipient_id=?2)
             UNION ALL
             SELECT interaction_id, user_id, 0, price, price FROM cosmetic_purchase_receipts
             WHERE guild_id=?1 AND user_id=?2
             ORDER BY 1 DESC LIMIT ?3",
        )?;
        let rows = stmt
            .query_map(
                rusqlite::params![guild_id as i64, user_id as i64, limit],
                |r| {
                    let sender: i64 = r.get(1)?;
                    let recipient: i64 = r.get(2)?;
                    let amount: i64 = r.get(3)?;
                    let net: i64 = r.get(4)?;
                    Ok((sender, recipient, amount, net))
                },
            )?
            .filter_map(|r| r.ok())
            .map(|(sender, recipient, amount, net)| {
                if sender == user_id as i64 && recipient != 0 {
                    ReceiptRow {
                        kind: "sent",
                        other_id: recipient as u64,
                        amount,
                    }
                } else if sender == user_id as i64 && recipient == 0 {
                    ReceiptRow {
                        kind: "purchase",
                        other_id: 0,
                        amount,
                    }
                } else {
                    ReceiptRow {
                        kind: "received",
                        other_id: sender as u64,
                        amount: net,
                    }
                }
            })
            .collect::<Vec<_>>();
        Ok(rows)
    })
}

// ═══════════════════════════ cosmetics ═══════════════════════════

/// Member cosmetics row.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Cosmetics {
    pub streak_shield: u64,
    pub frame_style: String,
    pub owned_frames: Vec<String>,
    pub custom_title: String,
    pub gg_points: u64,
}

/// Row shape for `user_cosmetics` reads (keeps the query type simple).
type CosmeticsRow = (i64, Option<String>, Option<String>, Option<String>, i64);

/// Reads cosmetics (defaults when absent).
pub fn cosmetics_get(db: &Db, guild_id: u64, user_id: u64) -> Result<Cosmetics, StorageError> {
    db.with_conn(|c| {
        let row: Option<CosmeticsRow> = c
            .query_row(
                "SELECT streak_shield, frame_style, owned_frames, custom_title, gg_points
                 FROM user_cosmetics WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
            )
            .optional()?;
        Ok(match row {
            Some((shield, frame, owned, title, gg)) => Cosmetics {
                streak_shield: shield.max(0) as u64,
                frame_style: frame.unwrap_or_default(),
                owned_frames: owned
                    .and_then(|s| serde_json::from_str(&s).ok())
                    .unwrap_or_default(),
                custom_title: title.unwrap_or_default(),
                gg_points: gg.max(0) as u64,
            },
            None => Cosmetics::default(),
        })
    })
}

/// Atomic cosmetic purchase (debit XP, add to cosmetics, log receipt).
/// Returns `Err(Insufficient)`-like variant through [`PurchaseOutcome`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PurchaseOutcome {
    Purchased { price: i64, remaining: i64 },
    Insufficient { balance: i64 },
    AlreadyOwned,
    StaleEpoch,
}

/// Purchases a cosmetic item by kind ("frame"/"shield"/"title").
pub fn cosmetics_purchase(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    interaction_id: u64,
    kind: &str,
    value: &str,
    price: i64,
) -> Result<PurchaseOutcome, StorageError> {
    db.with_tx(|tx| {
        let cutoff: Option<i64> = tx
            .query_row(
                "SELECT cutoff_snowflake FROM xp_wipe_epochs WHERE guild_id=?1",
                [guild_id as i64],
                |r| r.get(0),
            )
            .optional()?;
        if let Some(c) = cutoff {
            if interaction_id > 0 && (interaction_id as i64) <= c {
                return Ok(PurchaseOutcome::StaleEpoch);
            }
        }
        let balance: i64 = tx
            .query_row(
                "SELECT xp FROM xp WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or(0);
        if balance < price {
            return Ok(PurchaseOutcome::Insufficient { balance });
        }
        tx.execute(
            "UPDATE xp SET xp=xp-?3 WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, user_id as i64, price],
        )?;
        match kind {
            "shield" => {
                tx.execute(
                    "INSERT INTO user_cosmetics (guild_id, user_id, streak_shield) VALUES (?1, ?2, 1)
                     ON CONFLICT(guild_id, user_id) DO UPDATE SET streak_shield=streak_shield+1",
                    rusqlite::params![guild_id as i64, user_id as i64],
                )?;
            }
            "title" => {
                tx.execute(
                    "INSERT INTO user_cosmetics (guild_id, user_id, custom_title) VALUES (?1, ?2, ?3)
                     ON CONFLICT(guild_id, user_id) DO UPDATE SET custom_title=excluded.custom_title",
                    rusqlite::params![guild_id as i64, user_id as i64, value],
                )?;
            }
            "frame" => {
                let owned: Option<String> = tx
                    .query_row(
                        "SELECT owned_frames FROM user_cosmetics WHERE guild_id=?1 AND user_id=?2",
                        rusqlite::params![guild_id as i64, user_id as i64],
                        |r| r.get(0),
                    )
                    .optional()?;
                let mut list: Vec<String> = owned
                    .and_then(|s| serde_json::from_str(&s).ok())
                    .unwrap_or_default();
                let already = list.iter().any(|f| f == value);
                if !already {
                    list.push(value.to_string());
                }
                tx.execute(
                    "INSERT INTO user_cosmetics (guild_id, user_id, owned_frames, frame_style) VALUES (?1, ?2, ?3, ?4)
                     ON CONFLICT(guild_id, user_id) DO UPDATE SET owned_frames=excluded.owned_frames, frame_style=excluded.frame_style",
                    rusqlite::params![
                        guild_id as i64,
                        user_id as i64,
                        serde_json::to_string(&list).unwrap_or_default(),
                        value
                    ],
                )?;
                if already {
                    return Ok(PurchaseOutcome::AlreadyOwned);
                }
            }
            _ => return Err(StorageError::Validation(format!("unknown cosmetic kind {kind}"))),
        }
        tx.execute(
            "INSERT INTO cosmetic_purchase_receipts (guild_id, interaction_id, user_id, kind, value, price, result)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, 1)
             ON CONFLICT(guild_id, interaction_id) DO NOTHING",
            rusqlite::params![guild_id as i64, interaction_id as i64, user_id as i64, kind, value, price],
        )?;
        let remaining = balance - price;
        Ok(PurchaseOutcome::Purchased { price, remaining })
    })
}

/// Adds GG points (capped daily by the caller).
pub fn gg_points_add(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    delta: i64,
) -> Result<u64, StorageError> {
    db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO user_cosmetics (guild_id, user_id, gg_points) VALUES (?1, ?2, MAX(?3, 0))
             ON CONFLICT(guild_id, user_id) DO UPDATE SET gg_points=MAX(gg_points+?3, 0)",
            rusqlite::params![guild_id as i64, user_id as i64, delta],
        )?;
        let v: i64 = tx.query_row(
            "SELECT gg_points FROM user_cosmetics WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, user_id as i64],
            |r| r.get(0),
        )?;
        Ok(v.max(0) as u64)
    })
}

// ═══════════════════════════ staff roles ═══════════════════════════

/// Registers a trusted staff role (name → id) for the guild.
pub fn staff_role_register(
    db: &Db,
    guild_id: u64,
    role_name: &str,
    role_id: u64,
) -> Result<(), StorageError> {
    db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO trusted_staff_roles (guild_id, role_name, role_id) VALUES (?1, ?2, ?3)
             ON CONFLICT(guild_id, role_name) DO UPDATE SET role_id=excluded.role_id",
            rusqlite::params![guild_id as i64, role_name, role_id as i64],
        )?;
        Ok(())
    })
}

/// All trusted staff role records for the guild.
pub fn staff_roles(db: &Db, guild_id: u64) -> Result<Vec<(String, u64)>, StorageError> {
    db.with_conn(|c| {
        let mut stmt =
            c.prepare("SELECT role_name, role_id FROM trusted_staff_roles WHERE guild_id=?1")?;
        let rows = stmt
            .query_map([guild_id as i64], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)? as u64))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    })
}

/// Records a protected role id (anti name-forgery registry).
pub fn protected_role_set(
    db: &Db,
    guild_id: u64,
    role_key: &str,
    role_id: u64,
) -> Result<(), StorageError> {
    db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO protected_role_ids (guild_id, role_key, role_id) VALUES (?1, ?2, ?3)
             ON CONFLICT(guild_id, role_key) DO UPDATE SET role_id=excluded.role_id",
            rusqlite::params![guild_id as i64, role_key, role_id as i64],
        )?;
        Ok(())
    })
}

/// Resolves a protected role key → recorded role id.
pub fn protected_role_get(
    db: &Db,
    guild_id: u64,
    role_key: &str,
) -> Result<Option<u64>, StorageError> {
    db.with_conn(|c| {
        Ok(c.query_row(
            "SELECT role_id FROM protected_role_ids WHERE guild_id=?1 AND role_key=?2",
            rusqlite::params![guild_id as i64, role_key],
            |r| r.get::<_, i64>(0),
        )
        .optional()?
        .map(|v| v as u64))
    })
}

// ═══════════════════════════ warnings & operations ═══════════════════════════

/// Adds a warning; returns the new warning id and the member's count.
pub fn warning_add(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    reason: &str,
    by_id: u64,
) -> Result<(i64, i64), StorageError> {
    let now = crate::now_secs();
    db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO warnings (guild_id, user_id, reason, by_id, created_at) VALUES (?1, ?2, ?3, ?4, ?5)",
            rusqlite::params![guild_id as i64, user_id as i64, reason, by_id as i64, now],
        )?;
        let id = tx.last_insert_rowid();
        let count: i64 = tx.query_row(
            "SELECT COUNT(*) FROM warnings WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, user_id as i64],
            |r| r.get(0),
        )?;
        Ok((id, count))
    })
}

/// Warning record.
#[derive(Debug, Clone, PartialEq)]
pub struct Warning {
    pub id: i64,
    pub reason: String,
    pub by_id: u64,
    pub created_at: f64,
}

/// Lists the latest warnings of a member.
pub fn warnings_list(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    limit: u32,
) -> Result<Vec<Warning>, StorageError> {
    db.with_conn(|c| {
        let mut stmt = c.prepare(
            "SELECT id, reason, by_id, created_at FROM warnings WHERE guild_id=?1 AND user_id=?2
             ORDER BY id DESC LIMIT ?3",
        )?;
        let rows = stmt
            .query_map(
                rusqlite::params![guild_id as i64, user_id as i64, limit],
                |r| {
                    Ok(Warning {
                        id: r.get(0)?,
                        reason: r.get(1)?,
                        by_id: r.get::<_, i64>(2)? as u64,
                        created_at: r.get(3)?,
                    })
                },
            )?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    })
}

/// Deletes one warning (`warn_id > 0`) or all + profanity reset (`0`).
/// Returns the number of deleted rows.
pub fn warnings_clear(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    warn_id: i64,
) -> Result<usize, StorageError> {
    db.with_tx(|tx| {
        let n = if warn_id > 0 {
            tx.execute(
                "DELETE FROM warnings WHERE guild_id=?1 AND user_id=?2 AND id=?3",
                rusqlite::params![guild_id as i64, user_id as i64, warn_id],
            )?
        } else {
            let warnings = tx.execute(
                "DELETE FROM warnings WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
            )?;
            // warn_id=0 also resets the profanity strike ladder (same tx).
            tx.execute(
                "DELETE FROM profanity_strikes WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
            )?;
            warnings
        };
        Ok(n)
    })
}

/// Records a verification event (once per guild+user).
pub fn verification_record(db: &Db, guild_id: u64, user_id: u64) -> Result<bool, StorageError> {
    db.with_tx(|tx| {
        let n = tx.execute(
            "INSERT INTO verification_events (guild_id, user_id, verified_at) VALUES (?1, ?2, ?3)
             ON CONFLICT(guild_id, user_id) DO NOTHING",
            rusqlite::params![guild_id as i64, user_id as i64, crate::now_secs()],
        )?;
        Ok(n > 0)
    })
}

/// Records an anti-nuke bucket event; returns the bucket size within the
/// caller-provided window seconds.
pub fn anti_nuke_record(
    db: &Db,
    guild_id: u64,
    bucket: &str,
    window_secs: f64,
) -> Result<i64, StorageError> {
    let now = crate::now_secs();
    db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO anti_nuke_events (guild_id, bucket, created_at) VALUES (?1, ?2, ?3)",
            rusqlite::params![guild_id as i64, bucket, now],
        )?;
        let n: i64 = tx.query_row(
            "SELECT COUNT(*) FROM anti_nuke_events WHERE guild_id=?1 AND bucket=?2 AND created_at > ?3",
            rusqlite::params![guild_id as i64, bucket, now - window_secs],
            |r| r.get(0),
        )?;
        Ok(n)
    })
}

// ═══════════════════════════ profanity strikes ═══════════════════════════

/// Adds a strike with 7-clean-day decay; returns the effective strike count.
pub fn profanity_strike_add(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    decay_days: u32,
) -> Result<i64, StorageError> {
    let now = crate::now_secs();
    let decay_window = (decay_days as f64) * 86_400.0;
    db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO profanity_strikes (guild_id, user_id, strikes, last_offense) VALUES (?1, ?2, 1, ?3)
             ON CONFLICT(guild_id, user_id) DO UPDATE SET
               strikes=CASE WHEN last_offense < ?4 THEN 1 ELSE strikes+1 END,
               last_offense=excluded.last_offense",
            rusqlite::params![guild_id as i64, user_id as i64, now, now - decay_window],
        )?;
        let strikes: i64 = tx.query_row(
            "SELECT strikes FROM profanity_strikes WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, user_id as i64],
            |r| r.get(0),
        )?;
        Ok(strikes)
    })
}

/// Reads the current strike count (0 when absent).
pub fn profanity_strikes(db: &Db, guild_id: u64, user_id: u64) -> Result<i64, StorageError> {
    db.with_conn(|c| {
        Ok(c.query_row(
            "SELECT strikes FROM profanity_strikes WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, user_id as i64],
            |r| r.get(0),
        )
        .optional()?
        .unwrap_or(0))
    })
}

// ═══════════════════════════ member history & invites ═══════════════════════════

/// Records a join; returns true when the member is returning.
pub fn member_history_join(db: &Db, guild_id: u64, user_id: u64) -> Result<bool, StorageError> {
    let now = crate::now_secs();
    db.with_tx(|tx| {
        let prior: Option<f64> = tx
            .query_row(
                "SELECT first_joined_at FROM member_history WHERE guild_id=?1 AND user_id=?2",
                rusqlite::params![guild_id as i64, user_id as i64],
                |r| r.get(0),
            )
            .optional()?;
        tx.execute(
            "INSERT INTO member_history (guild_id, user_id, first_joined_at, join_count)
             VALUES (?1, ?2, ?3, 1)
             ON CONFLICT(guild_id, user_id) DO UPDATE SET join_count=join_count+1",
            rusqlite::params![guild_id as i64, user_id as i64, now],
        )?;
        Ok(prior.is_some())
    })
}

/// Records a departure and updates the inviter's counters.
pub fn member_history_departure(db: &Db, guild_id: u64, user_id: u64) -> Result<(), StorageError> {
    let now = crate::now_secs();
    db.with_tx(|tx| {
        tx.execute(
            "UPDATE member_history SET last_left_at=?3 WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, user_id as i64, now],
        )?;
        tx.execute(
            "UPDATE invite_members SET is_left=1 WHERE guild_id=?1 AND member_id=?2",
            rusqlite::params![guild_id as i64, user_id as i64],
        )?;
        tx.execute(
            "UPDATE personal_invites SET left_joins=left_joins+1
             WHERE guild_id=?1 AND user_id=(
               SELECT inviter_id FROM invite_members WHERE guild_id=?1 AND member_id=?2 LIMIT 1)",
            rusqlite::params![guild_id as i64, user_id as i64],
        )?;
        Ok(())
    })
}

/// Snapshot row of the invite cache.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InviteCacheRow {
    pub code: String,
    pub uses: i64,
    pub inviter_id: u64,
}

/// Replaces the guild's invite cache with a fresh snapshot.
pub fn invite_cache_replace(
    db: &Db,
    guild_id: u64,
    snapshot: &[InviteCacheRow],
) -> Result<(), StorageError> {
    db.with_tx(|tx| {
        let known: Vec<String> = {
            let mut stmt = tx.prepare("SELECT code FROM invite_cache WHERE guild_id=?1")?;
            let rows = stmt
                .query_map([guild_id as i64], |r| r.get(0))?
                .collect::<Result<Vec<_>, _>>()?;
            rows
        };
        for code in known {
            if !snapshot.iter().any(|s| s.code == code) {
                tx.execute("DELETE FROM invite_cache WHERE guild_id=?1 AND code=?2", rusqlite::params![guild_id as i64, code])?;
            }
        }
        for s in snapshot {
            tx.execute(
                "INSERT INTO invite_cache (guild_id, code, uses, inviter_id) VALUES (?1, ?2, ?3, ?4)
                 ON CONFLICT(guild_id, code) DO UPDATE SET uses=excluded.uses, inviter_id=excluded.inviter_id",
                rusqlite::params![guild_id as i64, s.code, s.uses, s.inviter_id as i64],
            )?;
        }
        Ok(())
    })
}

/// Reads the cached snapshot.
pub fn invite_cache(db: &Db, guild_id: u64) -> Result<Vec<InviteCacheRow>, StorageError> {
    db.with_conn(|c| {
        let mut stmt = c.prepare(
            "SELECT code, uses, COALESCE(inviter_id,0) FROM invite_cache WHERE guild_id=?1",
        )?;
        let rows = stmt
            .query_map([guild_id as i64], |r| {
                Ok(InviteCacheRow {
                    code: r.get(0)?,
                    uses: r.get(1)?,
                    inviter_id: r.get::<_, i64>(2)? as u64,
                })
            })?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    })
}

/// Personal invite record.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PersonalInvite {
    pub user_id: u64,
    pub code: String,
    pub tier: String,
    pub total_joins: i64,
    pub real_joins: i64,
    pub left_joins: i64,
    pub fake_joins: i64,
    pub milestone_awarded: i64,
}

/// Reads (or creates) the member's personal invite row.
pub fn personal_invite_ensure(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    code: &str,
    tier: &str,
) -> Result<PersonalInvite, StorageError> {
    let now = crate::now_secs();
    db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO personal_invites (guild_id, user_id, code, tier, created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?5)
             ON CONFLICT(guild_id, user_id) DO UPDATE SET
               tier=CASE WHEN excluded.tier != 'member' THEN excluded.tier ELSE tier END,
               updated_at=excluded.updated_at",
            rusqlite::params![guild_id as i64, user_id as i64, code, tier, now],
        )?;
        let row = tx.query_row(
            "SELECT user_id, code, tier, total_joins, real_joins, left_joins, fake_joins, milestone_awarded
             FROM personal_invites WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, user_id as i64],
            |r| {
                Ok(PersonalInvite {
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
        )?;
        Ok(row)
    })
}

/// Attributes a join: increments counters and returns the milestone XP to
/// award when a new milestone threshold is crossed.
/// Milestones: (threshold, xp, title).
pub fn invite_track_join(
    db: &Db,
    guild_id: u64,
    member: u64,
    inviter: u64,
    code: &str,
    fake: bool,
    milestones: &[(i64, i64, &str)],
) -> Result<Option<(i64, String)>, StorageError> {
    let now = crate::now_secs();
    db.with_tx(|tx| {
        tx.execute(
            "INSERT INTO invite_members (guild_id, member_id, inviter_id, code, joined_at, is_fake)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)
             ON CONFLICT(guild_id, member_id) DO UPDATE SET inviter_id=excluded.inviter_id,
               code=excluded.code, joined_at=excluded.joined_at, is_left=0, is_fake=excluded.is_fake",
            rusqlite::params![guild_id as i64, member as i64, inviter as i64, code, now, fake as i64],
        )?;
        tx.execute(
            "INSERT INTO personal_invites (guild_id, user_id, code, total_joins, real_joins, fake_joins, created_at, updated_at)
             VALUES (?1, ?2, ?3, 1, ?4, ?5, ?6, ?6)
             ON CONFLICT(guild_id, user_id) DO UPDATE SET
               total_joins=total_joins+1,
               real_joins=real_joins+?4,
               fake_joins=fake_joins+?5,
               updated_at=excluded.updated_at",
            rusqlite::params![guild_id as i64, inviter as i64, code, (!fake) as i64, fake as i64, now],
        )?;
        if fake {
            return Ok(None);
        }
        let real: i64 = tx.query_row(
            "SELECT real_joins FROM personal_invites WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, inviter as i64],
            |r| r.get(0),
        )?;
        let awarded: i64 = tx.query_row(
            "SELECT milestone_awarded FROM personal_invites WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, inviter as i64],
            |r| r.get(0),
        )?;
        for (threshold, xp, title) in milestones {
            if real >= *threshold && awarded < *threshold {
                tx.execute(
                    "UPDATE personal_invites SET milestone_awarded=?3 WHERE guild_id=?1 AND user_id=?2",
                    rusqlite::params![guild_id as i64, inviter as i64, threshold],
                )?;
                return Ok(Some((*xp, title.to_string())));
            }
        }
        Ok(None)
    })
}

/// Update a member's personal invite tier.
pub fn invite_tier_set(
    db: &Db,
    guild_id: u64,
    user_id: u64,
    tier: &str,
) -> Result<(), StorageError> {
    db.with_tx(|tx| {
        tx.execute(
            "UPDATE personal_invites SET tier=?3, updated_at=?4 WHERE guild_id=?1 AND user_id=?2",
            rusqlite::params![guild_id as i64, user_id as i64, tier, crate::now_secs()],
        )?;
        Ok(())
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    fn open() -> (TempDir, Db) {
        let dir = TempDir::new().unwrap();
        let db = Db::open(&dir.path().join("t.db")).unwrap();
        crate::schema::bootstrap(&db.lock().unwrap()).unwrap();
        (dir, db)
    }

    #[test]
    fn cfg_round_trip() {
        let (_d, db) = open();
        let _ = update_cfg(&db, 42, |v| {
            v["panels"] = json!({"shop": {"ch": 1, "msg": 2}});
        })
        .unwrap();
        let cfg = get_cfg(&db, 42).unwrap();
        assert_eq!(cfg["panels"]["shop"]["ch"], 1);
        let empty = get_cfg(&db, 999).unwrap();
        assert_eq!(empty, json!({}));
    }

    #[test]
    fn xp_adjust_and_period_ledgers() {
        let (_d, db) = open();
        let p = PeriodKeys {
            month: "2026-12".into(),
            week: "2026-W51".into(),
        };
        let out = xp_adjust(&db, 1, 2, 500, 120, &p).unwrap();
        assert_eq!(out, XpOutcome::Applied { new_total: 120 });
        let out = xp_adjust(&db, 1, 2, 501, -500, &p).unwrap();
        assert_eq!(
            out,
            XpOutcome::Insufficient,
            "negative beyond balance rejected"
        );
        let out = xp_adjust(&db, 1, 2, 502, -50, &p).unwrap();
        assert_eq!(out, XpOutcome::Applied { new_total: 70 });
        let m: i64 = db
            .with_conn(|c| {
                c.query_row("SELECT xp FROM xp_month WHERE month='2026-12'", [], |r| {
                    r.get(0)
                })
                .map_err(StorageError::sql)
            })
            .unwrap();
        assert_eq!(
            m, 70,
            "period ledger mirrors the net delta (clamped at 0 floor)"
        );
    }

    #[test]
    fn wipe_epoch_fence_blocks_stale_xp() {
        let (_d, db) = open();
        let p = PeriodKeys {
            month: "2026-12".into(),
            week: "2026-W51".into(),
        };
        // simulate a wipe epoch higher than the interaction id
        db.with_conn(|c| {
            c.execute(
                "INSERT INTO xp_wipe_epochs (guild_id, cutoff_snowflake) VALUES (1, 900)",
                [],
            )?;
            Ok(())
        })
        .unwrap();
        let out = xp_adjust(&db, 1, 2, 500, 50, &p).unwrap();
        assert_eq!(out, XpOutcome::StaleEpoch);
    }

    #[test]
    fn daily_claim_math_and_shield() {
        let (_d, db) = open();
        let day1 = "2026-12-17";
        let day2 = "2026-12-18";
        let out = daily_claim(&db, 1, 9, day2, day1, "2026-12-16", 30, 15, 150, 777).unwrap();
        match out {
            DailyClaim::Claimed {
                streak: 1, xp: 30, ..
            } => {}
            other => panic!("unexpected: {other:?}"),
        }
        let out = daily_claim(
            &db,
            1,
            9,
            "2026-12-18",
            day1,
            "2026-12-16",
            30,
            15,
            150,
            778,
        )
        .unwrap();
        match out {
            DailyClaim::Already { streak, .. } => assert_eq!(streak, 1),
            other => panic!("unexpected: {other:?}"),
        }
        // next day → streak 2 → 45
        let out = daily_claim(
            &db,
            1,
            9,
            "2026-12-19",
            "2026-12-18",
            day2,
            30,
            15,
            150,
            779,
        )
        .unwrap();
        match out {
            DailyClaim::Claimed {
                streak: 2, xp: 45, ..
            } => {}
            other => panic!("unexpected: {other:?}"),
        }
        // one-day gap with shield → streak continues (claimed 19th, skip 19→
        // claim 20th with yesterday=19th and two-days-ago=18th).
        db.with_conn(|c| {
            c.execute(
                "INSERT INTO user_cosmetics (guild_id, user_id, streak_shield) VALUES (1, 9, 1)",
                [],
            )?;
            Ok(())
        })
        .unwrap();
        let out = daily_claim(
            &db,
            1,
            9,
            "2026-12-21",
            "2026-12-20",
            "2026-12-19",
            30,
            15,
            150,
            780,
        )
        .unwrap();
        match out {
            DailyClaim::Claimed {
                streak,
                shield_used,
                ..
            } => {
                assert_eq!(streak, 3);
                assert!(shield_used);
            }
            other => panic!("unexpected: {other:?}"),
        }
        // real gap without shield resets to 1
        let out = daily_claim(
            &db,
            1,
            9,
            "2026-12-26",
            "2026-12-25",
            "2026-12-24",
            30,
            15,
            150,
            781,
        )
        .unwrap();
        match out {
            DailyClaim::Claimed { streak, .. } => assert_eq!(streak, 1),
            other => panic!("unexpected: {other:?}"),
        }
    }

    #[test]
    fn quests_slots_and_bonus() {
        let (_d, db) = open();
        assert!(quest_mark(&db, 1, 5, "2026-12-18", 1).unwrap());
        assert!(
            !quest_mark(&db, 1, 5, "2026-12-18", 1).unwrap(),
            "idempotent"
        );
        quest_mark(&db, 1, 5, "2026-12-18", 2).unwrap();
        let out = quest_claim_bonus(&db, 1, 5, "2026-12-18", 150, 900).unwrap();
        assert_eq!(out, QuestBonus::Incomplete, "slot 3 missing");
        quest_mark(&db, 1, 5, "2026-12-18", 3).unwrap();
        let out = quest_claim_bonus(&db, 1, 5, "2026-12-18", 150, 900).unwrap();
        assert_eq!(out, QuestBonus::Granted);
        let out = quest_claim_bonus(&db, 1, 5, "2026-12-18", 150, 901).unwrap();
        assert_eq!(out, QuestBonus::Already);
    }

    #[test]
    fn gift_transfer_atomicity() {
        let (_d, db) = open();
        let p = PeriodKeys {
            month: "2026-12".into(),
            week: "2026-W51".into(),
        };
        xp_adjust(&db, 1, 10, 100, 1000, &p).unwrap();
        let out = gift_transfer(&db, 1, 555, 10, 20, 200, 500, 2000, "2026-12-18", &p).unwrap();
        match out {
            GiftOutcome::Sent { tax, net, .. } => {
                assert_eq!(tax, 10, "5% of 200 = 10");
                assert_eq!(net, 190);
            }
            other => panic!("unexpected: {other:?}"),
        }
        let sender = xp_balance(&db, 1, 10).unwrap();
        let rec = xp_balance(&db, 1, 20).unwrap();
        assert_eq!(sender, 800);
        assert_eq!(rec, 190);
        // replay is idempotent, mismatched replay conflicts
        let out = gift_transfer(&db, 1, 555, 10, 20, 200, 500, 2000, "2026-12-18", &p).unwrap();
        assert_eq!(out, GiftOutcome::Replay);
        let out = gift_transfer(&db, 1, 555, 10, 21, 200, 500, 2000, "2026-12-18", &p).unwrap();
        assert_eq!(out, GiftOutcome::Conflict);
        // daily limit
        let out = gift_transfer(&db, 1, 556, 10, 20, 2000, 500, 2000, "2026-12-18", &p).unwrap();
        assert!(matches!(out, GiftOutcome::DailyLimit { .. }), "{out:?}");
    }

    #[test]
    fn cosmetics_purchase_flows() {
        let (_d, db) = open();
        let p = PeriodKeys {
            month: "2026-12".into(),
            week: "2026-W51".into(),
        };
        xp_adjust(&db, 1, 10, 100, 1000, &p).unwrap();
        let out = cosmetics_purchase(&db, 1, 10, 800, "shield", "", 300).unwrap();
        assert!(matches!(
            out,
            PurchaseOutcome::Purchased {
                price: 300,
                remaining: 700
            }
        ));
        let cos = cosmetics_get(&db, 1, 10).unwrap();
        assert_eq!(cos.streak_shield, 1);
        let out = cosmetics_purchase(&db, 1, 10, 801, "frame", "rgb", 500).unwrap();
        assert!(matches!(out, PurchaseOutcome::Purchased { .. }));
        let cos = cosmetics_get(&db, 1, 10).unwrap();
        // `gold` ships owned-by-default in the schema (free frame).
        assert_eq!(cos.owned_frames, vec!["gold", "rgb"]);
        assert_eq!(cos.frame_style, "rgb");
    }

    #[test]
    fn invite_tracking_and_milestones() {
        let (_d, db) = open();
        let milestones = [
            (5i64, 300i64, "🌟 سفير الدعوات"),
            (15, 900, "🔥 قائد الاستقطاب"),
            (30, 2000, "👑 أسطورة الدعوات"),
        ];
        for i in 0..5u64 {
            let out = invite_track_join(&db, 1, 1000 + i, 7, "abc", false, &milestones).unwrap();
            if i == 4 {
                assert_eq!(out, Some((300, "🌟 سفير الدعوات".into())));
            } else {
                assert_eq!(out, None);
            }
        }
        // fake join counts but does not award
        let out = invite_track_join(&db, 1, 2000, 7, "abc", true, &milestones).unwrap();
        assert_eq!(out, None);
        let inv = db
            .with_conn(|c| {
                c.query_row(
                    "SELECT total_joins, real_joins, fake_joins FROM personal_invites WHERE user_id=7",
                    [],
                    |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?, r.get::<_, i64>(2)?)),
                )
                .map_err(StorageError::sql)
            })
            .unwrap();
        assert_eq!(inv, (6, 5, 1));
    }

    #[test]
    fn member_history_returns_flag() {
        let (_d, db) = open();
        assert!(!member_history_join(&db, 1, 3).unwrap(), "first join");
        assert!(
            member_history_join(&db, 1, 3).unwrap(),
            "second join = returning"
        );
        member_history_departure(&db, 1, 3).unwrap();
    }

    #[test]
    fn warnings_add_list_clear() {
        let (_d, db) = open();
        let (id1, count) = warning_add(&db, 1, 8, "بدون سبب", 2).unwrap();
        assert_eq!(count, 1);
        warning_add(&db, 1, 8, "spam", 2).unwrap();
        let list = warnings_list(&db, 1, 8, 10).unwrap();
        assert_eq!(list.len(), 2);
        assert_eq!(list[0].id, id1 + 1);
        let n = warnings_clear(&db, 1, 8, 0).unwrap();
        assert_eq!(n, 2);
        assert!(warnings_list(&db, 1, 8, 10).is_ok());
    }

    #[test]
    fn wipe_epoch_and_guild_tables() {
        let (_d, db) = open();
        let tables = db.with_conn(guild_scoped_tables).unwrap();
        assert!(tables.contains(&"xp".to_string()));
        assert!(tables.contains(&"daily_streak".to_string()));
        assert!(
            !tables.contains(&"xp_wipe_epochs".to_string()),
            "epoch fence survives wipe"
        );
    }

    #[test]
    fn profanity_strike_decay() {
        let (_d, db) = open();
        assert_eq!(profanity_strike_add(&db, 1, 4, 7).unwrap(), 1);
        assert_eq!(profanity_strike_add(&db, 1, 4, 7).unwrap(), 2);
        assert_eq!(profanity_strikes(&db, 1, 4).unwrap(), 2);
    }
}
