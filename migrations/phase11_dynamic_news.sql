-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
CREATE TABLE IF NOT EXISTS guild_dynamic_news_games (
    guild_id INTEGER NOT NULL,
    app_id INTEGER NOT NULL CHECK (app_id BETWEEN 1 AND 4294967295),
    game_name TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, app_id)
);
