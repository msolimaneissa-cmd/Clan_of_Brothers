-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- Only prepared intents created by the guarded protocol can be recovered.
CREATE TABLE IF NOT EXISTS game_room_creation_guards (
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    attempt_nonce TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('prepared', 'dispatching')),
    PRIMARY KEY (guild_id, game_id)
);
CREATE TABLE IF NOT EXISTS game_room_recovery_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    operator_id INTEGER NOT NULL,
    attempt_nonce TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at REAL NOT NULL
);
