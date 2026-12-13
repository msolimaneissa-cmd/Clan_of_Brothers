-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- Unknown Discord delete outcomes remain permanent retry fences for manual review.
CREATE TABLE IF NOT EXISTS temp_voice_delete_intents (
    intent_id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    channel_id INTEGER NOT NULL CHECK (channel_id > 0),
    owner_id INTEGER NOT NULL CHECK (owner_id > 0),
    channel_created_at REAL NOT NULL CHECK (channel_created_at > 0),
    attempt_nonce TEXT NOT NULL UNIQUE CHECK (length(attempt_nonce) = 32),
    state TEXT NOT NULL CHECK (state IN ('prepared', 'dispatching', 'unknown', 'deleted', 'cancelled')),
    prepared_at REAL NOT NULL CHECK (prepared_at > 0),
    attempted_at REAL CHECK (attempted_at IS NULL OR attempted_at > 0),
    updated_at REAL NOT NULL CHECK (updated_at >= prepared_at),
    error_code TEXT CHECK (error_code IS NULL OR length(error_code) BETWEEN 1 AND 64),
    CHECK ((state IN ('prepared', 'cancelled') AND attempted_at IS NULL) OR
           (state IN ('dispatching', 'unknown', 'deleted') AND attempted_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS temp_voice_delete_intents_channel_history
    ON temp_voice_delete_intents (guild_id, channel_id, intent_id DESC);

CREATE UNIQUE INDEX IF NOT EXISTS temp_voice_delete_intents_open_channel
    ON temp_voice_delete_intents (guild_id, channel_id)
    WHERE state IN ('prepared', 'dispatching', 'unknown');
