//! Room policy constants — 1:1 mirror of `config.py` room values.
//!
//! Source of truth (verified 2026-12-18 against HEAD 91078cd):
//! - `config.py:764-772` SMART_GAME_SQUADS (incl. uppercase legacy aliases)
//! - `config.py:773-777` SMART_HANGOUT / SMART_CINEMA, SMART_EMPTY_GRACE=10,
//!   SMART_MIN_LIFE=90

use std::collections::BTreeMap;

/// Per-game squad size limit (`0` means unlimited in Python; the map below
/// contains no zeros today — kept as `u64` to preserve that option).
///
/// Mirrors `SMART_GAME_SQUADS` verbatim, including the uppercase legacy
/// aliases kept for backwards compatibility with old database rows.
pub fn smart_game_squads() -> BTreeMap<&'static str, u64> {
    BTreeMap::from([
        ("Valorant", 5),
        ("PUBG Mobile", 4),
        ("Call of Duty", 4),
        ("GTA V", 8),
        ("EA Sports FC", 2),
        ("Fortnite", 4),
        ("Free Fire", 4),
        ("Minecraft", 8),
        ("Rocket League", 3),
        ("League of Legends", 5),
        // Legacy uppercase aliases — must never be dropped.
        ("VALORANT", 5),
        ("PUBG MOBILE", 4),
        ("CALL OF DUTY", 4),
        ("EA SPORTS FC", 2),
        ("FORTNITE", 4),
        ("FREE FIRE", 4),
        ("MINECRAFT", 8),
        ("ROCKET LEAGUE", 3),
        ("LEAGUE OF LEGENDS", 5),
    ])
}

/// Squad limit for a game name, trying the exact name then its uppercase form
/// (Python's map relies on both spellings; `None` = unlimited).
pub fn squad_limit(game: &str) -> Option<u64> {
    let map = smart_game_squads();
    if let Some(limit) = map.get(game) {
        return Some(*limit);
    }
    map.get(game.to_uppercase().as_str()).copied()
}

/// Seconds after a voice channel empties before deletion (smart rooms).
pub const SMART_EMPTY_GRACE: u64 = 10;
/// Seconds before a never-entered smart room is considered abandoned.
pub const SMART_MIN_LIFE: u64 = 90;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn squad_limits_match_python_map() {
        let map = smart_game_squads();
        // 10 canonical + 9 documented aliases (PUBG Mobile/VALORANT share
        // their canonical entries in the map; Python lists 10 + 9).
        assert_eq!(map.len(), 19);
        assert_eq!(map["Valorant"], 5);
        assert_eq!(map["PUBG Mobile"], 4);
        assert_eq!(map["Call of Duty"], 4);
        assert_eq!(map["GTA V"], 8);
        assert_eq!(map["EA Sports FC"], 2);
        assert_eq!(map["Fortnite"], 4);
        assert_eq!(map["Free Fire"], 4);
        assert_eq!(map["Minecraft"], 8);
        assert_eq!(map["Rocket League"], 3);
        assert_eq!(map["League of Legends"], 5);
    }

    #[test]
    fn legacy_uppercase_aliases_resolve() {
        assert_eq!(squad_limit("VALORANT"), Some(5));
        assert_eq!(squad_limit("MINECRAFT"), Some(8));
        assert_eq!(squad_limit("FREE FIRE"), Some(4));
        assert_eq!(squad_limit("unknown-game"), None);
    }

    #[test]
    fn case_insensitive_fallback_keeps_canonical() {
        // Mixed-case input falls back to the uppercase alias entry.
        assert_eq!(squad_limit("valorant"), Some(5));
    }

    #[test]
    fn smart_room_windows_match_python() {
        assert_eq!(SMART_EMPTY_GRACE, 10);
        assert_eq!(SMART_MIN_LIFE, 90);
    }
}
