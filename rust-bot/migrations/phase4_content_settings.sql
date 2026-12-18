-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- Publishing is disabled unless a later reviewed implementation supports it.
CREATE TABLE IF NOT EXISTS guild_content_settings (
    guild_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    channel_id INTEGER,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, source)
);
