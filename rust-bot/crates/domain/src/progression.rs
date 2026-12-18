//! XP / level progression — 1:1 mirror of `config.py` constants.
//!
//! Source of truth (verified 2026-12-18 against HEAD 91078cd):
//! - `config.py:745` LEVEL_XP_FACTOR = 100  → total XP for level n = 100 × n²
//! - `config.py:747-751` DAILY_BASE_XP=30, DAILY_STEP_XP=15, DAILY_MAX_XP=150
//! - `config.py:1259-1261` VOICE_XP_INTERVAL=60, CHAT_XP_COOLDOWN=60, XP_MIN=4, XP_MAX=9
//! - `config.py:418-424` LEVEL_PROGRESSION table

/// Total XP required to reach level n is `LEVEL_XP_FACTOR * n * n`.
pub const LEVEL_XP_FACTOR: u64 = 100;

/// Base XP granted by `/daily`.
pub const DAILY_BASE_XP: u64 = 30;
/// Bonus XP per consecutive day of the `/daily` streak.
pub const DAILY_STEP_XP: u64 = 15;
/// Absolute cap of the daily reward.
pub const DAILY_MAX_XP: u64 = 150;

/// Intro (ice-breaker self-introduction) one-time reward.
pub const INTRO_XP_BONUS: u64 = 50;

/// Seconds between two chat-XP grants for the same member.
pub const CHAT_XP_COOLDOWN: u64 = 60;
/// Seconds of voice sampling for voice XP.
pub const VOICE_XP_INTERVAL: u64 = 60;
/// Random chat XP range (inclusive), mirroring `XP_MIN, XP_MAX = 4, 9`.
pub const XP_MIN: u64 = 4;
pub const XP_MAX: u64 = 9;

/// Level progression roles, in ascending order.
///
/// Mirrors `config.py:418-424`:
/// `(normal_level, alt_level, days_in_guild, streak, role)`.
/// A member reaches the step when `level >= normal_level`
/// OR (`level >= alt_level` AND (`days_in_guild >= alt_days` OR `streak >= alt_streak`)).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProgressionStep {
    /// Role reached purely by level.
    pub normal_level: u64,
    /// Lower level accepted when seniority/streak compensates.
    pub alt_level: u64,
    /// Days in the guild required for the alternative path.
    pub alt_days_in_guild: u64,
    /// Daily-streak required for the alternative path.
    pub alt_streak: u64,
    /// Arabic role label as defined in `config.py`.
    pub role_ar: &'static str,
}

pub const PROGRESSION_TABLE: [ProgressionStep; 5] = [
    ProgressionStep {
        normal_level: 0,
        alt_level: 0,
        alt_days_in_guild: 0,
        alt_streak: 0,
        role_ar: "🎮 لاعب",
    },
    ProgressionStep {
        normal_level: 5,
        alt_level: 3,
        alt_days_in_guild: 7,
        alt_streak: 5,
        role_ar: "⚡ متفاعل",
    },
    ProgressionStep {
        normal_level: 10,
        alt_level: 8,
        alt_days_in_guild: 14,
        alt_streak: 10,
        role_ar: "🎯 محترف",
    },
    ProgressionStep {
        normal_level: 18,
        alt_level: 15,
        alt_days_in_guild: 30,
        alt_streak: 15,
        role_ar: "🦁 من الإخوة",
    },
    ProgressionStep {
        normal_level: 30,
        alt_level: 25,
        alt_days_in_guild: 60,
        alt_streak: 25,
        role_ar: "🌟 أسطورة الكلان",
    },
];

/// Total XP required to reach `level` (100 × level²).
pub fn total_xp_for_level(level: u64) -> u64 {
    LEVEL_XP_FACTOR.saturating_mul(level).saturating_mul(level)
}

/// Highest level whose requirement is satisfied by `total_xp`
/// (exact integer inverse of [`total_xp_for_level`]).
pub fn level_for_total_xp(total_xp: u64) -> u64 {
    if total_xp < LEVEL_XP_FACTOR {
        return 0;
    }
    // floor(sqrt(total_xp / 100)) without float imprecision.
    let scaled = total_xp / LEVEL_XP_FACTOR;
    let mut lo: u64 = 0;
    let mut hi: u64 = scaled.min(4_294_967_295);
    while lo < hi {
        let mid = lo + (hi - lo).div_ceil(2);
        if mid <= scaled / mid {
            lo = mid;
        } else {
            hi = mid - 1;
        }
    }
    lo
}

/// `/daily` reward for a given streak length: base + step × streak, capped.
pub fn daily_reward(streak: u64) -> u64 {
    DAILY_BASE_XP
        .saturating_add(DAILY_STEP_XP.saturating_mul(streak))
        .min(DAILY_MAX_XP)
}

/// Highest progression step the member qualifies for.
pub fn progression_for(level: u64, days_in_guild: u64, streak: u64) -> &'static ProgressionStep {
    let mut best = &PROGRESSION_TABLE[0];
    for step in PROGRESSION_TABLE.iter() {
        let by_level = level >= step.normal_level;
        let by_seniority = level >= step.alt_level
            && (days_in_guild >= step.alt_days_in_guild || streak >= step.alt_streak);
        if by_level || by_seniority {
            best = step;
        }
    }
    best
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn total_xp_matches_python_formula() {
        // 100 × n²
        assert_eq!(total_xp_for_level(0), 0);
        assert_eq!(total_xp_for_level(1), 100);
        assert_eq!(total_xp_for_level(5), 2_500);
        assert_eq!(total_xp_for_level(10), 10_000);
        assert_eq!(total_xp_for_level(18), 32_400);
        assert_eq!(total_xp_for_level(30), 90_000);
    }

    #[test]
    fn level_round_trip_is_exact() {
        for level in 0..=200u64 {
            let xp = total_xp_for_level(level);
            assert_eq!(level_for_total_xp(xp), level, "level {level}");
            // One XP below the threshold must stay on the previous level.
            if level > 0 {
                assert_eq!(level_for_total_xp(xp - 1), level - 1);
            }
        }
    }

    #[test]
    fn daily_reward_caps_at_150() {
        assert_eq!(daily_reward(0), 30);
        assert_eq!(daily_reward(1), 45);
        assert_eq!(daily_reward(4), 90);
        assert_eq!(daily_reward(7), 135);
        assert_eq!(daily_reward(8), 150);
        assert_eq!(daily_reward(100), 150);
        // saturating: absurd streak never overflows
        assert_eq!(daily_reward(u64::MAX), 150);
    }

    #[test]
    fn progression_matches_python_table() {
        // (level, days, streak) → expected role
        let cases = [
            (0u64, 0u64, 0u64, "🎮 لاعب"),
            (5, 0, 0, "⚡ متفاعل"),
            (3, 7, 0, "⚡ متفاعل"), // alt path: L3 + 7 days
            (3, 0, 5, "⚡ متفاعل"), // alt path: L3 + streak 5
            (3, 3, 2, "🎮 لاعب"),    // alt level ok but seniority missing
            (10, 0, 0, "🎯 محترف"),
            (8, 14, 0, "🎯 محترف"),
            (18, 0, 0, "🦁 من الإخوة"),
            (15, 30, 0, "🦁 من الإخوة"),
            (30, 0, 0, "🌟 أسطورة الكلان"),
            (25, 0, 25, "🌟 أسطورة الكلان"),
        ];
        for (level, days, streak, expected) in cases {
            let step = progression_for(level, days, streak);
            assert_eq!(
                step.role_ar, expected,
                "level={level} days={days} streak={streak}"
            );
        }
    }

    #[test]
    fn xp_range_matches_python() {
        assert_eq!(XP_MIN, 4);
        assert_eq!(XP_MAX, 9);
        const { assert!(XP_MIN < XP_MAX, "XP range must be ordered") };
    }
}
