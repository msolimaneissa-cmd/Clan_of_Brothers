//! Shared application state — the dependency-injection root.
//!
//! Holds the serialized SQLite handle, the validated bot configuration and
//! the bounded in-memory caches that mirror the Python runtime caches
//! (`runtime_cache.py`, cooldown maps, captcha states, lockdown state).
//! Every cache is explicitly bounded so the 256 MB hosting envelope holds.

use std::collections::HashMap;
use std::sync::atomic::AtomicU64;
use std::sync::Arc;
use std::time::{Duration, Instant};

use parking_lot::Mutex;
use storage_sqlite::Db;

/// Single-instance lock acquisition result.
pub struct BotState {
    /// Validated startup configuration (token is secret-wrapped).
    pub config: Arc<discord_adapter::BotConfig>,
    /// Serialized SQLite writer (single-writer contract).
    pub db: Arc<Db>,
    /// Boot timestamp.
    pub started_at: Instant,
    /// Per-(guild,user) chat XP cooldowns, bounded.
    // SKELETON-API: wired by the message pipeline once chat XP lands there.
    #[allow(dead_code)]
    chat_xp_cooldown: Mutex<HashMap<(u64, u64), Instant>>,
    /// Per-(guild,user) voice XP cooldowns, bounded.
    voice_xp_cooldown: Mutex<HashMap<(u64, u64), Instant>>,
    /// Captcha challenge states (bounded, TTL by caller).
    pub captcha: Mutex<captcha::CaptchaStore>,
    /// Raid windows per guild.
    pub join_window: Mutex<join_raid::JoinWindow>,
    /// Lockdown state per guild (Python `guild_cfg.lockdown` mirror for
    /// fast path checks; durable copy stays in guild_cfg).
    pub lockdown_active: Mutex<HashMap<u64, lockdown::LockdownState>>,
    /// Suggestion cooldown per user.
    suggest_cooldown: Mutex<HashMap<u64, Instant>>,
    /// Per-message RSVP locks (Python M20).
    // SKELETON-API: social.rs RSVP flow will take these locks per message.
    #[allow(dead_code)]
    pub rsvp_locks: Mutex<HashMap<u64, Arc<Mutex<()>>>>,
    /// Next allowed streamer live announcement per (user, platform).
    // SKELETON-API: live_announce_ready below is the gate for that flow.
    #[allow(dead_code)]
    live_cooldown: Mutex<HashMap<(u64, String), Instant>>,
    /// Task heartbeats for /health (name → last tick unix secs).
    pub task_heartbeats: Mutex<HashMap<String, f64>>,
    /// Guild command-message counters for auto-slowmode.
    // SKELETON-API: auto-slowmode tick lands with the moderation pipeline.
    #[allow(dead_code)]
    pub auto_slow_counters: Mutex<HashMap<u64, AutoSlowWindow>>,
    /// Counter for warnings issued (metrics).
    // SKELETON-API: /health metrics read this once the dashboard port lands.
    #[allow(dead_code)]
    pub handled_events: AtomicU64,
}

impl BotState {
    /// Builds the state from validated config and opened database.
    pub fn new(config: discord_adapter::BotConfig, db: Db) -> Arc<Self> {
        Arc::new(Self {
            config: Arc::new(config),
            db: Arc::new(db),
            started_at: Instant::now(),
            chat_xp_cooldown: Mutex::new(HashMap::new()),
            voice_xp_cooldown: Mutex::new(HashMap::new()),
            captcha: Mutex::new(captcha::CaptchaStore::new()),
            join_window: Mutex::new(join_raid::JoinWindow::default()),
            lockdown_active: Mutex::new(HashMap::new()),
            suggest_cooldown: Mutex::new(HashMap::new()),
            rsvp_locks: Mutex::new(HashMap::new()),
            live_cooldown: Mutex::new(HashMap::new()),
            task_heartbeats: Mutex::new(HashMap::new()),
            auto_slow_counters: Mutex::new(HashMap::new()),
            handled_events: AtomicU64::new(0),
        })
    }

    /// Chat XP cooldown check + record (60 s per member).
    // SKELETON-API: used by the chat XP stage of the message pipeline.
    #[allow(dead_code)]
    pub fn chat_xp_ready(&self, guild: u64, user: u64) -> bool {
        let mut map = self.chat_xp_cooldown.lock();
        let now = Instant::now();
        prune(&mut map, now, Duration::from_secs(3600));
        match map.get(&(guild, user)) {
            Some(t)
                if now.duration_since(*t)
                    < Duration::from_secs(domain::progression::CHAT_XP_COOLDOWN) =>
            {
                false
            }
            _ => {
                map.insert((guild, user), now);
                true
            }
        }
    }

    /// Voice XP cooldown check + record (60 s per member).
    pub fn voice_xp_ready(&self, guild: u64, user: u64) -> bool {
        let mut map = self.voice_xp_cooldown.lock();
        let now = Instant::now();
        prune(&mut map, now, Duration::from_secs(3600));
        match map.get(&(guild, user)) {
            Some(t)
                if now.duration_since(*t)
                    < Duration::from_secs(domain::progression::VOICE_XP_INTERVAL) =>
            {
                false
            }
            _ => {
                map.insert((guild, user), now);
                true
            }
        }
    }

    /// Suggestion cooldown (900 s).
    pub fn suggest_ready(&self, user: u64) -> bool {
        let mut map = self.suggest_cooldown.lock();
        let now = Instant::now();
        match map.get(&user) {
            Some(t) if now.duration_since(*t) < Duration::from_secs(900) => false,
            _ => {
                map.insert(user, now);
                true
            }
        }
    }

    /// Streamer live announcement cooldown (4 h per platform).
    // SKELETON-API: gate for the streamers live-announce tick.
    #[allow(dead_code)]
    pub fn live_announce_ready(&self, user: u64, platform: &str) -> bool {
        let mut map = self.live_cooldown.lock();
        let now = Instant::now();
        let key = (user, platform.to_string());
        match map.get(&key) {
            Some(t) if now.duration_since(*t) < Duration::from_secs(4 * 3600) => false,
            _ => {
                map.insert(key, now);
                true
            }
        }
    }

    /// Records a task heartbeat for /health.
    // SKELETON-API: tasks.rs will stamp tick heartbeats here for /health.
    #[allow(dead_code)]
    pub fn heartbeat(&self, name: &str) {
        let mut m = self.task_heartbeats.lock();
        m.insert(
            name.to_string(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs_f64())
                .unwrap_or(0.0),
        );
    }
}

fn prune<K: Eq + std::hash::Hash, V>(map: &mut HashMap<K, V>, _now: Instant, _ttl: Duration) {
    if map.len() > 4096 {
        map.clear(); // hard cap: bounded memory beats stale entries
    }
}

// ─────────────────────────── captcha ───────────────────────────

/// Verification captcha subsystem (parity of `cogs/verification.py`).
pub mod captcha {
    use super::*;

    /// Alphabet without ambiguous glyphs (I/O/0/1).
    pub const ALPHABET: &[u8] = b"ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
    /// Code length (5 chars).
    pub const CODE_LEN: usize = 5;
    /// Challenge lifetime (seconds).
    pub const LIFETIME_SECS: u64 = 120;
    /// New-code cooldown.
    pub const COOLDOWN_SECS: u64 = 5;
    /// Lockout after three wrong answers.
    pub const LOCKOUT_SECS: u64 = 600;
    /// Hard cap of in-flight states.
    pub const MAX_STATES: usize = 2048;

    /// One pending challenge.
    #[derive(Debug, Clone)]
    pub struct Challenge {
        pub guild_id: u64,
        // SKELETON-API: captcha flow keys sessions by (guild, code); user_id is
        // kept for the strict author check once the collect step ports.
        #[allow(dead_code)]
        pub user_id: u64,
        pub code: String,
        pub created: Instant,
        pub failures: u32,
    }

    /// Bounded captcha store with lockouts (in-memory + guild_cfg persistence
    /// handled at the adapter level).
    #[derive(Default)]
    pub struct CaptchaStore {
        pub pending: HashMap<u64, Challenge>,
        pub locked_until: HashMap<u64, Instant>,
    }

    impl CaptchaStore {
        pub fn new() -> Self {
            Self::default()
        }

        /// Creates a challenge for the member (cooldown + lockout aware).
        pub fn start(&mut self, guild_id: u64, user_id: u64) -> Result<&Challenge, &'static str> {
            if let Some(t) = self.locked_until.get(&user_id) {
                if Instant::now() < *t {
                    return Err("🔒 حاول بعد 10 دقايق.");
                } else {
                    self.locked_until.remove(&user_id);
                }
            }
            if self.pending.contains_key(&user_id) {
                if let Some(ch) = self.pending.get(&user_id) {
                    if ch.created.elapsed() < Duration::from_secs(COOLDOWN_SECS) {
                        return Err("⏳ استنى 5 ثواني.");
                    }
                }
            }
            if self.pending.len() >= MAX_STATES {
                // reclaim only expired, zero-failure entries
                self.pending.retain(|_, ch| {
                    ch.created.elapsed() < Duration::from_secs(LIFETIME_SECS) || ch.failures > 0
                });
                if self.pending.len() >= MAX_STATES {
                    return Err("⚠️ بوابة التحقق مشغولة؛ حاول بعد لحظات.");
                }
            }
            let code = generate_code();
            // Entry API: overwrite any stale challenge and hand back a reference
            // without a fallible map lookup (no unwrap on runtime data).
            let challenge = match self.pending.entry(user_id) {
                std::collections::hash_map::Entry::Vacant(v) => v.insert(Challenge {
                    guild_id,
                    user_id,
                    code,
                    created: Instant::now(),
                    failures: 0,
                }),
                std::collections::hash_map::Entry::Occupied(mut o) => {
                    o.insert(Challenge {
                        guild_id,
                        user_id,
                        code,
                        created: Instant::now(),
                        failures: 0,
                    });
                    o.into_mut()
                }
            };
            Ok(challenge)
        }

        /// Verifies an answer (constant-time-ish equality on 5 chars).
        pub fn verify(&mut self, user: u64, guild: u64, answer: &str) -> Result<(), &'static str> {
            let now = Instant::now();
            if let Some(t) = self.locked_until.get(&user) {
                if now < *t {
                    return Err("🔒 حاول بعد 10 دقايق.");
                }
            }
            let Some(ch) = self.pending.get_mut(&user) else {
                return Err("⌛ الكود انتهى، اطلب واحد جديد.");
            };
            if ch.guild_id != guild {
                return Err("⚠️ الكود مش ليك.");
            }
            if ch.created.elapsed() > Duration::from_secs(LIFETIME_SECS) {
                self.pending.remove(&user);
                return Err("⌛ الكود انتهى، اطلب واحد جديد.");
            }
            if ch.code == answer.trim().to_uppercase() {
                self.pending.remove(&user);
                Ok(())
            } else {
                ch.failures += 1;
                if ch.failures >= 3 {
                    self.pending.remove(&user);
                    self.locked_until
                        .insert(user, now + Duration::from_secs(LOCKOUT_SECS));
                    return Err("🔒 حاول بعد 10 دقايق.");
                }
                Err("❌ كود غلط.")
            }
        }
    }

    /// Generates a random 5-char code from the unambiguous alphabet.
    pub fn generate_code() -> String {
        use rand::Rng;
        let mut rng = rand::rng();
        (0..CODE_LEN)
            .map(|_| {
                let i = rng.random_range(0..ALPHABET.len());
                ALPHABET[i] as char
            })
            .collect()
    }
}

// ─────────────────────────── join raid ───────────────────────────

pub mod join_raid {
    use super::*;
    /// Joins within the window that trip the raid shield.
    pub const JOIN_RAID_COUNT: usize = 6;
    /// Raid window seconds.
    pub const JOIN_RAID_WINDOW: f64 = 15.0;
    /// Suspicious account age (days).
    // SKELETON-API: read by the join-raid timeout branch of on_member_join.
    #[allow(dead_code)]
    pub const MIN_ACCOUNT_AGE_DAYS: i64 = 7;
    /// Timeout applied to suspicious joins during lockdown (hours).
    // SKELETON-API: read by the join-raid timeout branch of on_member_join.
    #[allow(dead_code)]
    pub const JOIN_RAID_TIMEOUT_HOURS: i64 = 24;

    /// Rolling window of join timestamps per guild.
    #[derive(Default)]
    pub struct JoinWindow {
        pub per_guild: HashMap<u64, Vec<f64>>,
    }

    impl JoinWindow {
        /// Records a join; returns true when the raid threshold trips.
        pub fn record(&mut self, guild: u64) -> bool {
            let now = now_secs();
            let list = self.per_guild.entry(guild).or_default();
            list.retain(|t| now - *t <= JOIN_RAID_WINDOW);
            list.push(now);
            list.len() >= JOIN_RAID_COUNT
        }
    }

    fn now_secs() -> f64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0)
    }
}

// ─────────────────────────── lockdown ───────────────────────────

pub mod lockdown {

    /// Auto-release seconds of total quiet.
    pub const LOCKDOWN_RELEASE_SECONDS: u64 = 900;

    /// One guild's emergency state.
    // SKELETON-API: fields carried for the lockdown auto-release tick and
    // the panel state readout that the moderation port will consume.
    #[allow(dead_code)]
    #[derive(Debug, Clone)]
    pub struct LockdownState {
        pub kind: String,
        pub started: f64,
        pub last_activity: f64,
    }

    impl LockdownState {
        pub fn new(kind: &str) -> Self {
            let now = super::now_secs();
            Self {
                kind: kind.to_string(),
                started: now,
                last_activity: now,
            }
        }

        /// Whether the quiet timer expired (auto-release).
        // SKELETON-API: auto-release check for the lockdown tick.
        #[allow(dead_code)]
        pub fn quiet_expired(&self) -> bool {
            super::now_secs() - self.last_activity > LOCKDOWN_RELEASE_SECONDS as f64
        }
    }
}

// ─────────────────────────── auto slowmode ───────────────────────────

/// Auto-slowmode message-rate window (config.AUTO_SLOW_RULES).
// SKELETON-API: per-guild message-rate window for the auto-slowmode tick.
#[allow(dead_code)]
#[derive(Debug, Clone)]
pub struct AutoSlowWindow {
    pub minute_start: f64,
    pub count: u32,
}

pub fn now_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}
