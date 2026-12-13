-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- Reserved/unknown effects never expire and must not be blindly retried.
CREATE TABLE IF NOT EXISTS legacy_effect_intents (
    guild_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('invite_delete')),
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_id INTEGER,
    token TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved','unknown','done')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, kind, channel_id, message_id)
);
