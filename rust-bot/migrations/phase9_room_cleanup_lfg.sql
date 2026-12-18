-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- Uncertain Discord outcomes are retained; no automatic expiry or retry.
CREATE TABLE IF NOT EXISTS game_room_cleanup_attempts (
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL,
    reservation_nonce TEXT NOT NULL,
    attempt_nonce TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('prepared', 'dispatching')),
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, game_id),
    UNIQUE (guild_id, channel_id)
);
CREATE TABLE IF NOT EXISTS lfg_interests (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, user_id, game_id)
);
CREATE TABLE IF NOT EXISTS lfg_notification_receipts (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, channel_id, user_id)
);
