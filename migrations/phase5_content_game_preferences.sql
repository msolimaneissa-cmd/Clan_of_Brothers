-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- These preferences are not connected to publication or scheduled fetching.
CREATE TABLE IF NOT EXISTS guild_content_game_preferences (
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    selected INTEGER NOT NULL CHECK (selected IN (0, 1)),
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, game_id)
);
