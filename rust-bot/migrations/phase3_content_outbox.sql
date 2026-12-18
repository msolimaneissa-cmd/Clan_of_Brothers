-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- Network actions are never part of a SQLite transaction.
CREATE TABLE IF NOT EXISTS content_outbox (
    guild_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'sent', 'unknown')),
    attempt_nonce TEXT NOT NULL,
    message_id INTEGER,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, source, external_id),
    CHECK ((state = 'sent' AND message_id IS NOT NULL) OR
           (state IN ('reserved', 'unknown') AND message_id IS NULL))
);

-- One message may belong to only one content intent within a guild.
-- Conflicting existing records must be reviewed, not automatically rewritten.
CREATE UNIQUE INDEX IF NOT EXISTS content_outbox_message_unique
    ON content_outbox (guild_id, message_id) WHERE message_id IS NOT NULL;
