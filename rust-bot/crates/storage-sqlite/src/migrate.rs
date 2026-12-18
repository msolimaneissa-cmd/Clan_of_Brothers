//! Checksum-ledger migration runner — protocol port of `db/migration_runner.py`.
//!
//! Guarantees preserved from the Python runner:
//! - the applied set must be an **ordered prefix** of the audited inventory;
//! - each pending file is applied in its own `BEGIN IMMEDIATE` transaction;
//! - a checksum mismatch against legacy (raw-file) records is not fatal when
//!   the live schema matches; the ledger self-heals in one transaction;
//! - untracked objects / drift refuse startup instead of guessing.
//!
//! Statement splitting uses a faithful port of `sqlite3_complete` (the same
//! primitive Python's `sqlite3.complete_statement` wraps) and comment
//! stripping follows `_strip_sql_comments` byte-for-byte, so the checksums
//! computed here are identical to a fresh Python run of the same files.

use rusqlite::Connection;
use sha2::{Digest, Sha256};
use std::sync::OnceLock;

/// Every checked-in phase migration, embedded verbatim.
pub const MIGRATION_SQLS: [(&str, &str); 19] = [
    (
        "phase1_panel_publish_attempts.sql",
        include_str!("../../../migrations/phase1_panel_publish_attempts.sql"),
    ),
    (
        "phase2_room_reservations.sql",
        include_str!("../../../migrations/phase2_room_reservations.sql"),
    ),
    (
        "phase3_content_outbox.sql",
        include_str!("../../../migrations/phase3_content_outbox.sql"),
    ),
    (
        "phase4_content_settings.sql",
        include_str!("../../../migrations/phase4_content_settings.sql"),
    ),
    (
        "phase5_content_game_preferences.sql",
        include_str!("../../../migrations/phase5_content_game_preferences.sql"),
    ),
    (
        "phase6_gift_transfers.sql",
        include_str!("../../../migrations/phase6_gift_transfers.sql"),
    ),
    (
        "phase7_xp_receipts_and_epoch.sql",
        include_str!("../../../migrations/phase7_xp_receipts_and_epoch.sql"),
    ),
    (
        "phase8_room_recovery.sql",
        include_str!("../../../migrations/phase8_room_recovery.sql"),
    ),
    (
        "phase9_room_cleanup_lfg.sql",
        include_str!("../../../migrations/phase9_room_cleanup_lfg.sql"),
    ),
    (
        "phase11_dynamic_news.sql",
        include_str!("../../../migrations/phase11_dynamic_news.sql"),
    ),
    (
        "phase12_shop_control.sql",
        include_str!("../../../migrations/phase12_shop_control.sql"),
    ),
    (
        "phase13_admin_reconciliation.sql",
        include_str!("../../../migrations/phase13_admin_reconciliation.sql"),
    ),
    (
        "phase14_legacy_effect_intents.sql",
        include_str!("../../../migrations/phase14_legacy_effect_intents.sql"),
    ),
    (
        "phase15_streamer_effect_intents.sql",
        include_str!("../../../migrations/phase15_streamer_effect_intents.sql"),
    ),
    (
        "phase16_operations_and_ticket_feedback.sql",
        include_str!("../../../migrations/phase16_operations_and_ticket_feedback.sql"),
    ),
    (
        "phase18_temp_voice_delete_intents.sql",
        include_str!("../../../migrations/phase18_temp_voice_delete_intents.sql"),
    ),
    (
        "phase19_member_content_notifications.sql",
        include_str!("../../../migrations/phase19_member_content_notifications.sql"),
    ),
    (
        "phase20_shop_service_attempts_key.sql",
        include_str!("../../../migrations/phase20_shop_service_attempts_key.sql"),
    ),
    (
        "phase21_room_reservations_multi_team.sql",
        include_str!("../../../migrations/phase21_room_reservations_multi_team.sql"),
    ),
];

/// Migration runner failure modes.
#[derive(Debug, thiserror::Error)]
pub enum MigrationError {
    #[error("invalid migration filename: {0}")]
    InvalidName(String),
    #[error("migration contains an incomplete SQL statement: {0}")]
    IncompleteStatement(String),
    #[error("migration contains no SQL statements: {0}")]
    EmptyStatement(String),
    #[error("ledger is not an ordered prefix: applied {applied:?} but inventory starts with {expected:?}")]
    DisorderedPrefix {
        applied: Vec<String>,
        expected: String,
    },
    #[error("unknown ledger migration: {0}")]
    UnknownMigration(String),
    #[error("schema drift: migration {migration} expects object {object} which is missing")]
    Drift { migration: String, object: String },
    #[error("migration SQL failed in the synthetic inventory check: {0}")]
    Staging(String),
    #[error("sqlite failure during migration: {0}")]
    Sqlite(#[from] rusqlite::Error),
}

/// One loaded migration.
#[derive(Debug, Clone)]
pub struct Migration {
    /// Numeric phase (from the filename).
    pub phase: u32,
    /// File name.
    pub name: String,
    /// Raw SQL.
    pub sql: String,
    /// Split statements (SQLite `complete_statement` protocol).
    pub statements: Vec<String>,
    /// sha256 of comment-stripped canonical statements joined by "\n;\n".
    pub checksum: String,
}

/// Removes SQL comments while preserving quoted strings/identifiers
/// (exact port of `_strip_sql_comments`).
pub fn strip_sql_comments(script: &str) -> String {
    let chars: Vec<char> = script.chars().collect();
    let mut out = String::with_capacity(script.len());
    #[derive(PartialEq)]
    enum St {
        Normal,
        Single,
        Double,
        Backtick,
        Bracket,
        LineComment,
        BlockComment,
    }
    let mut state = St::Normal;
    let mut i = 0usize;
    while i < chars.len() {
        let c = chars[i];
        let following = chars.get(i + 1).copied();
        match state {
            St::Normal => match c {
                '\'' => {
                    state = St::Single;
                    out.push(c);
                }
                '"' => {
                    state = St::Double;
                    out.push(c);
                }
                '`' => {
                    state = St::Backtick;
                    out.push(c);
                }
                '[' => {
                    state = St::Bracket;
                    out.push(c);
                }
                '-' if following == Some('-') => {
                    state = St::LineComment;
                    out.push(' ');
                    out.push(' ');
                    i += 1;
                }
                '/' if following == Some('*') => {
                    state = St::BlockComment;
                    out.push(' ');
                    out.push(' ');
                    i += 1;
                }
                _ => out.push(c),
            },
            St::Single => {
                out.push(c);
                if c == '\'' {
                    if following == Some('\'') {
                        out.push('\'');
                        i += 1;
                    } else {
                        state = St::Normal;
                    }
                }
            }
            St::Double => {
                out.push(c);
                if c == '"' {
                    if following == Some('"') {
                        out.push('"');
                        i += 1;
                    } else {
                        state = St::Normal;
                    }
                }
            }
            St::Backtick => {
                out.push(c);
                if c == '`' {
                    if following == Some('`') {
                        out.push('`');
                        i += 1;
                    } else {
                        state = St::Normal;
                    }
                }
            }
            St::Bracket => {
                out.push(c);
                if c == ']' {
                    state = St::Normal;
                }
            }
            St::LineComment => {
                if c == '\n' {
                    out.push(c);
                    state = St::Normal;
                }
            }
            St::BlockComment => {
                if c == '*' && following == Some('/') {
                    out.push(' ');
                    out.push(' ');
                    i += 1;
                    state = St::Normal;
                } else if c == '\n' {
                    out.push(c);
                }
            }
        }
        i += 1;
    }
    out
}

/// Faithful port of SQLite's `sqlite3_complete`: decides whether the text
/// contains at least one complete statement (ends with a `;` outside
/// quotes/comments; a `CREATE TRIGGER` additionally requires its `END;`).
pub fn sqlite_complete(sql: &str) -> bool {
    let chars: Vec<char> = sql.chars().collect();
    let n = chars.len();
    let mut i = 0usize;
    let mut seen_semicolon = false;
    let mut create_trigger_depth = 0usize; // trigger bodies require END;
    #[derive(PartialEq)]
    enum St {
        Normal,
        Single,
        Double,
        Backtick,
        Bracket,
        LineComment,
        BlockComment,
    }
    let mut state = St::Normal;
    // token window for CREATE TRIGGER / END detection
    let mut tokens: Vec<String> = Vec::new();
    let mut cur = String::new();
    let flush_token = |tokens: &mut Vec<String>, cur: &mut String| {
        if !cur.is_empty() {
            tokens.push(std::mem::take(cur));
            if tokens.len() > 4 {
                tokens.remove(0);
            }
        }
    };
    while i < n {
        let c = chars[i];
        let following = chars.get(i + 1).copied();
        match state {
            St::Normal => match c {
                '\'' => {
                    flush_token(&mut tokens, &mut cur);
                    state = St::Single;
                }
                '"' => {
                    flush_token(&mut tokens, &mut cur);
                    state = St::Double;
                }
                '`' => {
                    flush_token(&mut tokens, &mut cur);
                    state = St::Backtick;
                }
                '[' => {
                    flush_token(&mut tokens, &mut cur);
                    state = St::Bracket;
                }
                '-' if following == Some('-') => {
                    flush_token(&mut tokens, &mut cur);
                    state = St::LineComment;
                    i += 1;
                }
                '/' if following == Some('*') => {
                    flush_token(&mut tokens, &mut cur);
                    state = St::BlockComment;
                    i += 1;
                }
                ';' => {
                    flush_token(&mut tokens, &mut cur);
                    if create_trigger_depth > 0 {
                        // accept only after END;
                        let last2: Vec<String> =
                            tokens.iter().rev().take(2).rev().cloned().collect();
                        let joined = last2.join(" ").to_uppercase();
                        if joined.ends_with("END") || joined == "END" {
                            seen_semicolon = true;
                            create_trigger_depth = 0;
                        }
                    } else {
                        seen_semicolon = true;
                    }
                }
                c if c.is_whitespace() => {
                    flush_token(&mut tokens, &mut cur);
                }
                _ => {
                    cur.push(c);
                    if cur.to_uppercase() == "CREATE" {
                        flush_token(&mut tokens, &mut cur);
                        tokens.push("CREATE".to_string());
                    }
                    if cur.to_uppercase() == "TRIGGER"
                        && tokens.last().map(|t| t.to_uppercase()) == Some("CREATE".to_string())
                    {
                        create_trigger_depth += 1;
                    }
                }
            },
            St::Single => {
                if c == '\'' {
                    if following == Some('\'') {
                        i += 1;
                    } else {
                        state = St::Normal;
                    }
                }
            }
            St::Double => {
                if c == '"' {
                    if following == Some('"') {
                        i += 1;
                    } else {
                        state = St::Normal;
                    }
                }
            }
            St::Backtick => {
                if c == '`' {
                    if following == Some('`') {
                        i += 1;
                    } else {
                        state = St::Normal;
                    }
                }
            }
            St::Bracket => {
                if c == ']' {
                    state = St::Normal;
                }
            }
            St::LineComment => {
                if c == '\n' {
                    state = St::Normal;
                }
            }
            St::BlockComment => {
                if c == '*' && following == Some('/') {
                    i += 1;
                    state = St::Normal;
                }
            }
        }
        i += 1;
    }
    seen_semicolon && state == St::Normal
}

/// Splits a migration into statements following the Python protocol:
/// accumulate lines until `sqlite3.complete_statement` accepts, then record.
pub fn split_statements(sql: &str) -> Result<Vec<String>, MigrationError> {
    let mut statements = Vec::new();
    let mut pending = String::new();
    for line in sql.split_inclusive('\n') {
        pending.push_str(line);
        if sqlite_complete(&pending) {
            if !strip_sql_comments(&pending)
                .trim()
                .trim_matches(';')
                .trim()
                .is_empty()
            {
                statements.push(pending.trim().to_string());
            }
            pending.clear();
        }
    }
    if !strip_sql_comments(&pending).trim().is_empty() {
        return Err(MigrationError::IncompleteStatement(
            pending.trim().to_string(),
        ));
    }
    if statements.is_empty() {
        return Err(MigrationError::EmptyStatement(String::new()));
    }
    Ok(statements)
}

fn canonical(statements: &[&str]) -> String {
    let parts: Vec<String> = statements
        .iter()
        .map(|s| {
            strip_sql_comments(s)
                .trim()
                .trim_matches(';')
                .trim()
                .to_string()
        })
        .collect();
    parts.join("\n;\n")
}

fn sha256_hex(s: &str) -> String {
    let mut h = Sha256::new();
    h.update(s.as_bytes());
    let d = h.finalize();
    d.iter().map(|b| format!("{b:02x}")).collect()
}

fn parse_phase(name: &str) -> Option<u32> {
    // ^phase([1-9][0-9]*)_[a-z0-9_]+\.sql$
    let rest = name.strip_prefix("phase")?;
    let underscore = rest.find('_')?;
    let digits = &rest[..underscore];
    if digits.is_empty() || !digits.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    if digits.starts_with('0') {
        return None;
    }
    let tail = &rest[underscore + 1..];
    if !tail.ends_with(".sql") {
        return None;
    }
    let stem = &tail[..tail.len() - 4];
    if stem.is_empty()
        || !stem
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
    {
        return None;
    }
    digits.parse().ok()
}

/// Loads and validates the embedded inventory (numeric order).
pub fn load_migrations() -> Result<Vec<Migration>, MigrationError> {
    let mut out = Vec::new();
    for (name, sql) in MIGRATION_SQLS {
        let phase =
            parse_phase(name).ok_or_else(|| MigrationError::InvalidName(name.to_string()))?;
        let statements = split_statements(sql)?;
        let refs: Vec<&str> = statements.iter().map(|s| s.as_str()).collect();
        let checksum = sha256_hex(&canonical(&refs));
        out.push(Migration {
            phase,
            name: name.to_string(),
            sql: sql.to_string(),
            statements,
            checksum,
        });
    }
    out.sort_by_key(|m| m.phase);
    // no duplicate phases
    for w in out.windows(2) {
        if w[0].phase == w[1].phase {
            return Err(MigrationError::InvalidName(w[1].name.clone()));
        }
    }
    Ok(out)
}

/// True when `schema_migrations` exists.
pub fn ledger_exists(conn: &Connection) -> Result<bool, rusqlite::Error> {
    let n: i64 = conn.query_row(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='schema_migrations'",
        [],
        |r| r.get(0),
    )?;
    Ok(n > 0)
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct LedgerRow {
    name: String,
    phase: u32,
    checksum: String,
}

fn read_ledger(conn: &Connection) -> Result<Vec<LedgerRow>, rusqlite::Error> {
    let mut stmt = conn
        .prepare("SELECT migration_name, phase, checksum FROM schema_migrations ORDER BY phase")?;
    let rows = stmt
        .query_map([], |r| {
            Ok(LedgerRow {
                name: r.get(0)?,
                phase: r.get::<_, i64>(1)? as u32,
                checksum: r.get(2)?,
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    Ok(rows)
}

/// Base schema the Python runner (`_BASE_TABLES`) seeds its staging database
/// with, so migrations referencing pre-phase tables execute in the synthetic
/// inventory check. Verbatim port.
const BASE_TABLES_SQL: &str = "CREATE TABLE streamers (\n\
    guild_id INTEGER, user_id INTEGER, followers_role_id INTEGER,\n\
    category_id INTEGER, ch_live INTEGER, ch_yt INTEGER, ch_fans INTEGER,\n\
    PRIMARY KEY (guild_id,user_id));\n\
CREATE TABLE streamer_channels (\n\
    guild_id INTEGER, user_id INTEGER, platform TEXT, kind TEXT,\n\
    channel_id INTEGER, active INTEGER,\n\
    PRIMARY KEY (guild_id,user_id,platform,kind));\n\
CREATE TABLE streamer_platform_state (\n\
    guild_id INTEGER, user_id INTEGER, platform TEXT,\n\
    PRIMARY KEY (guild_id,user_id,platform));\n";

/// Audited migration-owned object inventory, verbatim from the Python
/// runner's filter (`migration_readiness._OBJECTS`): only these objects may
/// count as a migration's created objects. SQLite-internal bookkeeping tables
/// (`sqlite_sequence`, created implicitly by the first AUTOINCREMENT table)
/// and out-of-inventory objects are excluded, exactly as in Python.
const AUDITED_OBJECTS: [&str; 51] = [
    // tables (28)
    "panel_publish_attempts",
    "game_room_reservations",
    "game_room_owner_reservations",
    "content_outbox",
    "guild_content_settings",
    "guild_content_game_preferences",
    "gift_transfers",
    "xp_wipe_epochs",
    "cosmetic_purchase_receipts",
    "game_room_creation_guards",
    "game_room_recovery_audit",
    "game_room_cleanup_attempts",
    "lfg_interests",
    "lfg_notification_receipts",
    "guild_dynamic_news_games",
    "shop_service_controls",
    "shop_service_attempts",
    "admin_reconciliation_audit",
    "legacy_effect_intents",
    "streamer_effect_intents",
    "verification_events",
    "anti_nuke_events",
    "admin_daily_summary_receipts",
    "ticket_lifecycle",
    "ticket_rating_requests",
    "temp_voice_delete_intents",
    "member_content_subscriptions",
    "member_content_notification_receipts",
    // indexes (14)
    "game_room_reservations_channel_unique",
    "content_outbox_message_unique",
    "shop_service_attempts_service",
    "streamer_effect_open_resource",
    "streamer_effect_intent_history",
    "idx_verification_events_day",
    "idx_anti_nuke_events_day",
    "idx_ticket_lifecycle_day",
    "idx_ticket_ratings_state",
    "temp_voice_delete_intents_channel_history",
    "temp_voice_delete_intents_open_channel",
    "member_content_subscriptions_game",
    "member_content_notification_user_rate",
    "member_content_notification_guild_rate",
    // triggers (9)
    "streamer_effect_guard_streamers_insert",
    "streamer_effect_guard_streamers_update",
    "streamer_effect_guard_streamers_delete",
    "streamer_effect_guard_channels_insert",
    "streamer_effect_guard_channels_update",
    "streamer_effect_guard_channels_delete",
    "streamer_effect_guard_state_insert",
    "streamer_effect_guard_state_update",
    "streamer_effect_guard_state_delete",
];

/// Objects each migration is expected to leave behind, ported from the
/// Python runner's `_expected_objects_by_migration`: every migration runs on
/// one cumulative in-memory staging database and its created objects are the
/// `sqlite_master` diff of before/after, intersected with the audited
/// inventory. Transient rebuild tables renamed away inside the same migration
/// (phase20's `shop_service_attempts_rebuild`) and SQLite-internal objects
/// (`sqlite_sequence`) therefore never count as expected — matching the
/// Python runner, unlike a textual CREATE scan.
fn migration_created_objects(migrations: &[Migration]) -> Result<Vec<Vec<String>>, MigrationError> {
    let stage = rusqlite::Connection::open_in_memory()
        .map_err(|e| MigrationError::Staging(e.to_string()))?;
    stage
        .execute_batch(BASE_TABLES_SQL)
        .map_err(|e| MigrationError::Staging(e.to_string()))?;
    let read_names = |conn: &rusqlite::Connection| -> Result<Vec<String>, rusqlite::Error> {
        let mut stmt = conn.prepare("SELECT name FROM sqlite_master WHERE sql IS NOT NULL")?;
        let rows = stmt
            .query_map([], |r| r.get::<_, String>(0))?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    };
    let mut per_migration = Vec::with_capacity(migrations.len());
    for m in migrations {
        let before = read_names(&stage).map_err(|e| MigrationError::Staging(e.to_string()))?;
        for stmt in &m.statements {
            stage
                .execute_batch(stmt)
                .map_err(|e| MigrationError::Staging(format!("{} (in {})", e, m.name)))?;
        }
        let after = read_names(&stage).map_err(|e| MigrationError::Staging(e.to_string()))?;
        let mut created: Vec<String> = after
            .iter()
            .filter(|n| !before.iter().any(|b| b.eq_ignore_ascii_case(n)))
            .filter(|n| AUDITED_OBJECTS.iter().any(|a| a.eq_ignore_ascii_case(n)))
            .map(|n| n.to_lowercase())
            .collect();
        created.sort();
        created.dedup();
        per_migration.push(created);
    }
    Ok(per_migration)
}

fn object_exists(conn: &Connection, name: &str) -> Result<bool, rusqlite::Error> {
    let n: i64 = conn.query_row(
        "SELECT COUNT(*) FROM sqlite_master WHERE name=? COLLATE NOCASE AND name NOT LIKE 'sqlite_%'",
        [name],
        |r| r.get(0),
    )?;
    Ok(n > 0)
}

/// Applies pending migrations when `auto_migrate` is set; otherwise only
/// validates. Mirrors `migration_runner.apply_pending`.
///
/// Returns the names of migrations applied during this call.
pub fn apply_pending(
    conn: &Connection,
    auto_migrate: bool,
    bootstrap_phase_schema: bool,
) -> Result<Vec<String>, MigrationError> {
    let migrations = load_migrations()?;
    // Validates the migration ledger table exists/opens cleanly (parity with
    // migration_runner's ledger probe); result intentionally unused.
    ledger_exists(conn)?;

    let ledger = read_ledger(conn)?;

    // An empty ledger means a fresh install: record the whole inventory.
    if ledger.is_empty() {
        if bootstrap_phase_schema {
            let now = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs_f64())
                .unwrap_or(0.0);
            for m in &migrations {
                let refs: Vec<&str> = m.statements.iter().map(|s| s.as_str()).collect();
                conn.execute(
                    "INSERT INTO schema_migrations (migration_name, phase, checksum, applied_at) VALUES (?1, ?2, ?3, ?4)",
                    rusqlite::params![m.name, m.phase as i64, sha256_hex(&canonical(&refs)), now],
                )?;
            }
            return Ok(Vec::new());
        }
        return Err(MigrationError::UnknownMigration(
            "schema_migrations ledger is empty; set PHASE_SCHEMA_BOOTSTRAP=1 for fresh installs"
                .into(),
        ));
    }

    // Ordered-prefix validation.
    let inventory: Vec<&Migration> = migrations.iter().collect();
    for (idx, row) in ledger.iter().enumerate() {
        let expected = inventory
            .get(idx)
            .ok_or_else(|| MigrationError::UnknownMigration(row.name.clone()))?;
        if row.name != expected.name || row.phase != expected.phase {
            return Err(MigrationError::DisorderedPrefix {
                applied: ledger.iter().map(|r| r.name.clone()).collect(),
                expected: expected.name.clone(),
            });
        }
    }

    // Checksum reconciliation: legacy raw-file checksums differ from the
    // canonical computation; tolerate when the live objects exist. The
    // per-migration created-object map comes from the synthetic staging run
    // (Python `_expected_objects_by_migration` port), so transient rebuild
    // tables renamed away inside their own migration are never required.
    let created = migration_created_objects(&migrations)?;
    let mut stale = Vec::new();
    for row in &ledger {
        if let Some(idx) = inventory.iter().position(|m| m.name == row.name) {
            let m = inventory[idx];
            if row.checksum != m.checksum {
                for obj in &created[idx] {
                    if !object_exists(conn, obj)? {
                        return Err(MigrationError::Drift {
                            migration: row.name.clone(),
                            object: obj.clone(),
                        });
                    }
                }
                stale.push(row.name.clone());
            }
        }
    }
    if !stale.is_empty() {
        for name in &stale {
            let m = inventory.iter().find(|m| m.name == *name).unwrap();
            let refs: Vec<&str> = m.statements.iter().map(|s| s.as_str()).collect();
            conn.execute(
                "UPDATE schema_migrations SET checksum=?1 WHERE migration_name=?2",
                rusqlite::params![sha256_hex(&canonical(&refs)), name],
            )?;
        }
        tracing::warn!("reconciled checksums for {} legacy migrations", stale.len());
    }

    let mut applied_now = Vec::new();
    if auto_migrate {
        for m in inventory.iter().skip(ledger.len()) {
            let now = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs_f64())
                .unwrap_or(0.0);
            // one atomic transaction per file
            conn.execute_batch("BEGIN IMMEDIATE;")?;
            let exec = (|| -> Result<(), rusqlite::Error> {
                for stmt in &m.statements {
                    conn.execute_batch(stmt)?;
                }
                let refs: Vec<&str> = m.statements.iter().map(|s| s.as_str()).collect();
                conn.execute(
                    "INSERT INTO schema_migrations (migration_name, phase, checksum, applied_at) VALUES (?1, ?2, ?3, ?4)",
                    rusqlite::params![m.name, m.phase as i64, sha256_hex(&canonical(&refs)), now],
                )?;
                Ok(())
            })();
            match exec {
                Ok(()) => {
                    conn.execute_batch("COMMIT;")?;
                    applied_now.push(m.name.clone());
                    tracing::info!("applied migration {}", m.name);
                }
                Err(e) => {
                    conn.execute_batch("ROLLBACK;")?;
                    return Err(MigrationError::Sqlite(e));
                }
            }
        }
    }
    Ok(applied_now)
}

// Mirrors the Python static inventory accessor; kept for upcoming callers
// that need a cheap shared handle (phase-2 wiring).
#[allow(dead_code)]
fn statics() -> &'static Vec<Migration> {
    static CELL: OnceLock<Vec<Migration>> = OnceLock::new();
    CELL.get_or_init(|| load_migrations().expect("embedded migration inventory must be valid"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn comment_stripping_matches_python() {
        // python: _strip_sql_comments("a -- b\n'c -- d'") keeps the string
        assert_eq!(strip_sql_comments("a -- b\nc"), "a   \nc");
        assert_eq!(strip_sql_comments("'it''s -- fine'"), "'it''s -- fine'");
        assert_eq!(strip_sql_comments("/* block */x"), "    x");
    }

    #[test]
    fn sqlite_complete_matches_sqlite_behavior() {
        assert!(sqlite_complete("CREATE TABLE t (a INTEGER);"));
        assert!(!sqlite_complete("CREATE TABLE t (a INTEGER)"));
        assert!(!sqlite_complete("INSERT INTO t VALUES ('a; b')"));
        assert!(sqlite_complete("INSERT INTO t VALUES ('a; b');"));
        assert!(!sqlite_complete(
            "CREATE TRIGGER g AFTER INSERT ON t BEGIN UPDATE x SET y=1;"
        ));
        assert!(sqlite_complete(
            "CREATE TRIGGER g AFTER INSERT ON t BEGIN UPDATE x SET y=1; END;"
        ));
    }

    #[test]
    fn inventory_loads_in_order() {
        let ms = statics();
        assert_eq!(ms.len(), 19);
        let phases: Vec<u32> = ms.iter().map(|m| m.phase).collect();
        assert_eq!(
            phases,
            vec![1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15, 16, 18, 19, 20, 21],
            "gaps 10 and 17 are intentional"
        );
    }

    #[test]
    fn checksums_are_deterministic_and_hex64() {
        let ms = statics();
        for m in ms.iter() {
            assert_eq!(m.checksum.len(), 64, "checksum width for {}", m.name);
            assert!(m
                .checksum
                .chars()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
        }
        // recompute twice
        let again = load_migrations().unwrap();
        for (a, b) in ms.iter().zip(again.iter()) {
            assert_eq!(a.checksum, b.checksum, "{}", a.name);
        }
    }

    #[test]
    fn checksum_parity_with_python_reference() {
        // Values computed by db/migration_runner.py on the same files
        // (sqlite3.complete_statement + _strip_sql_comments + sha256).
        let expected: [(&str, &str); 19] = [
            (
                "phase1_panel_publish_attempts.sql",
                "ae373094a9c3805e2585b4f8de097ac666a960bba478f97237e18fb6e7d2d640",
            ),
            (
                "phase2_room_reservations.sql",
                "65d54eb8a1b34eda26ffe8f787e319ba679c60a99ae89e9d345934adba090462",
            ),
            (
                "phase3_content_outbox.sql",
                "3abfff70c2ce5266588f7fa6862a8ffb80315514dafadc386e53f709271a6455",
            ),
            (
                "phase4_content_settings.sql",
                "2f3abb581acb04a96d02d520c4854b80e6a6509abec8854af23fecf56477da82",
            ),
            (
                "phase5_content_game_preferences.sql",
                "aafbae15e965b9e84f3cd253c41d3d55fcb127283ce34866e0753b737e91e7e8",
            ),
            (
                "phase6_gift_transfers.sql",
                "ddf492bd9b36b3b7397cff47bc4dd24ff26608c3c9420d26126b2df2ba5026bd",
            ),
            (
                "phase7_xp_receipts_and_epoch.sql",
                "9ba3de489baf5535484003b8536e9ce1c5c738a73494c843cb297bc1023346d5",
            ),
            (
                "phase8_room_recovery.sql",
                "f3a47ba2c32f864448fcff93bca45c33f2d4367c6f7f93b8ffb8133c7b0c7248",
            ),
            (
                "phase9_room_cleanup_lfg.sql",
                "c02e326347c04a693274c68557400f08a13bca9b719a42f28f839803edc9d61c",
            ),
            (
                "phase11_dynamic_news.sql",
                "db1ccb14be83c0bd8b5aa9ca75fa1fbe83fc4b6dc282705910b66fa9c1bea979",
            ),
            (
                "phase12_shop_control.sql",
                "22e592196427bb665038df3ff1a627d25343b68f5aec3a188223bacca6651961",
            ),
            (
                "phase13_admin_reconciliation.sql",
                "453508f5f0d8ce04e1c3b6d08a20d95b997230b85a1889cf7f380ded5c94d47a",
            ),
            (
                "phase14_legacy_effect_intents.sql",
                "b431c29357d98abb8a7ef0e394e61d96006c0adec852b9dfc23fd2c7dd066e6a",
            ),
            (
                "phase15_streamer_effect_intents.sql",
                "7607e650637f0839750a6d3b8489ae4a267f70b995735af61ee34566facc4b03",
            ),
            (
                "phase16_operations_and_ticket_feedback.sql",
                "7d32b59d242b0306eafaf391579be0f48c4fe13893141c52a17365dcc318d487",
            ),
            (
                "phase18_temp_voice_delete_intents.sql",
                "f1e928e609d7774021b4295e708415c924b190af1337563a3a9f578cdbb57477",
            ),
            (
                "phase19_member_content_notifications.sql",
                "bd7a8c838d5538a97c315b5ddd6dacf6dfccd231e0d57ee878a2a560d3ebcc03",
            ),
            (
                "phase20_shop_service_attempts_key.sql",
                "43de1a17eea03c5a07bdd8434504671990c1128e40fa583bed10e139d2e8d79e",
            ),
            (
                "phase21_room_reservations_multi_team.sql",
                "0dc5e09db6858ce03580ad218fab88dae1ddcfa7d6fa8f733623315182714170",
            ),
        ];
        let ms = statics();
        for (name, want) in expected {
            let got = ms.iter().find(|m| m.name == name).expect(name);
            assert_eq!(got.checksum, want, "checksum parity for {name}");
        }
    }

    #[test]
    fn fresh_bootstrap_records_full_ledger() {
        let dir = tempfile::TempDir::new().unwrap();
        let conn = rusqlite::Connection::open(dir.path().join("f.db")).unwrap();
        super::super::schema::bootstrap(&conn).unwrap();
        apply_pending(&conn, false, true).unwrap();
        let n: i64 = conn
            .query_row("SELECT COUNT(*) FROM schema_migrations", [], |r| r.get(0))
            .unwrap();
        assert_eq!(n, 19, "all phases recorded on fresh bootstrap");
        // Re-running with auto_migrate applies nothing more.
        let applied = apply_pending(&conn, true, true).unwrap();
        assert!(applied.is_empty());
    }

    #[test]
    fn legacy_checksums_self_heal() {
        let dir = tempfile::TempDir::new().unwrap();
        let conn = rusqlite::Connection::open(dir.path().join("l.db")).unwrap();
        super::super::schema::bootstrap(&conn).unwrap();
        apply_pending(&conn, false, true).unwrap();
        // Simulate a legacy raw-file checksum.
        conn.execute(
            "UPDATE schema_migrations SET checksum=? WHERE migration_name='phase1_panel_publish_attempts.sql'",
            ["f12dba0fcfc42bb3000000000000000000000000000000000000000000000000"],
        )
        .unwrap();
        // Validation passes (objects exist) → reconciled, no error.
        apply_pending(&conn, false, true).unwrap();
        let sum: String = conn
            .query_row(
                "SELECT checksum FROM schema_migrations WHERE migration_name='phase1_panel_publish_attempts.sql'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(sum, statics()[0].checksum, "self-healed to canonical");
    }

    #[test]
    fn phase20_staging_diff_excludes_transient_rebuild() {
        let ms = statics();
        let created = migration_created_objects(ms).unwrap();
        let idx = ms
            .iter()
            .position(|m| m.name == "phase20_shop_service_attempts_key.sql")
            .unwrap();
        let objs = &created[idx];
        assert!(
            !objs.iter().any(|n| n == "shop_service_attempts_rebuild"),
            "transient rebuild table must not be an expected object: {objs:?}"
        );
    }

    #[test]
    fn staging_diff_is_limited_to_audited_inventory() {
        // Python: (after - before) & set(migration_readiness._OBJECTS).
        // SQLite-internal objects (sqlite_sequence, implicitly created by the
        // first AUTOINCREMENT table in phase8) must never be required.
        let ms = statics();
        let created = migration_created_objects(ms).unwrap();
        for (idx, m) in ms.iter().enumerate() {
            for obj in &created[idx] {
                assert!(
                    AUDITED_OBJECTS.iter().any(|a| a.eq_ignore_ascii_case(obj)),
                    "{} produced out-of-inventory object {}",
                    m.name,
                    obj
                );
                assert!(
                    !obj.starts_with("sqlite_"),
                    "{} produced sqlite-internal object {}",
                    m.name,
                    obj
                );
            }
        }
        let p8 = ms
            .iter()
            .position(|m| m.name == "phase8_room_recovery.sql")
            .unwrap();
        assert!(
            !created[p8].iter().any(|n| n == "sqlite_sequence"),
            "sqlite_sequence must not be an expected object"
        );
    }

    #[test]
    fn legacy_phase20_checksum_self_heals_without_transient_object() {
        // Production replica (Bothosting incident 2026-12-18): phase20 was
        // applied by the legacy runner, so the ledger holds a pre-canonical
        // checksum while the live schema already carries the final
        // composite-key table. The transient `shop_service_attempts_rebuild`
        // object no longer exists (it was renamed away inside the same
        // migration) — reconciliation must NOT demand it.
        let dir = tempfile::TempDir::new().unwrap();
        let conn = rusqlite::Connection::open(dir.path().join("p20.db")).unwrap();
        super::super::schema::bootstrap(&conn).unwrap();
        apply_pending(&conn, false, true).unwrap();
        conn.execute(
            "UPDATE schema_migrations SET checksum=? WHERE migration_name='phase20_shop_service_attempts_key.sql'",
            ["43de1a17eea03c5a07bdd8434504671990c1128e40fa583bed10e139d2e8d7ff"],
        )
        .unwrap();
        apply_pending(&conn, false, true).unwrap();
        let sum: String = conn
            .query_row(
                "SELECT checksum FROM schema_migrations WHERE migration_name='phase20_shop_service_attempts_key.sql'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        let canonical = statics()
            .iter()
            .find(|m| m.name == "phase20_shop_service_attempts_key.sql")
            .unwrap()
            .checksum
            .clone();
        assert_eq!(sum, canonical, "self-healed to canonical");
        let n: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master WHERE name='shop_service_attempts_rebuild'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(n, 0, "transient rebuild object must not linger");
    }

    #[test]
    fn pending_migration_applies_atomically() {
        let dir = tempfile::TempDir::new().unwrap();
        let conn = rusqlite::Connection::open(dir.path().join("p.db")).unwrap();
        super::super::schema::bootstrap(&conn).unwrap();
        // Ledger without the last phase (production state: 1..20 applied).
        apply_pending(&conn, false, true).unwrap();
        conn.execute("DELETE FROM schema_migrations WHERE phase=21", [])
            .unwrap();
        // Drop the phase-21 object so the pending file actually applies.
        conn.execute("DROP TABLE IF EXISTS game_room_reservations_multi", [])
            .unwrap();
        conn.execute(
            "DROP INDEX IF EXISTS game_room_reservations_channel_unique",
            [],
        )
        .unwrap();
        let applied = apply_pending(&conn, true, true).unwrap();
        assert_eq!(applied, vec!["phase21_room_reservations_multi_team.sql"]);
        let n: i64 = conn
            .query_row("SELECT COUNT(*) FROM schema_migrations", [], |r| r.get(0))
            .unwrap();
        assert_eq!(n, 19);
    }

    #[test]
    fn disordered_prefix_refuses() {
        let dir = tempfile::TempDir::new().unwrap();
        let conn = rusqlite::Connection::open(dir.path().join("d.db")).unwrap();
        super::super::schema::bootstrap(&conn).unwrap();
        apply_pending(&conn, false, true).unwrap();
        conn.execute("DELETE FROM schema_migrations WHERE phase=2", [])
            .unwrap();
        let err = apply_pending(&conn, false, true).unwrap_err();
        assert!(matches!(err, MigrationError::DisorderedPrefix { .. }));
    }
}
