-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- This increment is deliberately not added to db/schema.py: applying it is an
-- explicit schema change, and Discord effects remain outside SQLite transactions.
CREATE TABLE IF NOT EXISTS verification_events (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    user_id INTEGER NOT NULL CHECK (user_id > 0),
    verified_at REAL NOT NULL CHECK (verified_at > 0),
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS anti_nuke_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    bucket TEXT NOT NULL CHECK (bucket IN ('infra', 'mod')),
    created_at REAL NOT NULL CHECK (created_at > 0)
);

CREATE TABLE IF NOT EXISTS admin_daily_summary_receipts (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    day_key TEXT NOT NULL CHECK (
        length(day_key) = 10 AND day_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
    ),
    state TEXT NOT NULL CHECK (state IN ('reserved', 'sent', 'unknown')),
    attempt_id TEXT NOT NULL CHECK (length(attempt_id) = 32),
    message_id INTEGER,
    created_at REAL NOT NULL CHECK (created_at > 0),
    updated_at REAL NOT NULL CHECK (updated_at >= created_at),
    PRIMARY KEY (guild_id, day_key),
    UNIQUE (attempt_id),
    CHECK ((state = 'sent' AND message_id IS NOT NULL AND message_id > 0) OR
           (state IN ('reserved', 'unknown') AND message_id IS NULL))
);

CREATE TABLE IF NOT EXISTS ticket_lifecycle (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    channel_id INTEGER NOT NULL CHECK (channel_id > 0),
    opener_id INTEGER NOT NULL CHECK (opener_id > 0),
    kind TEXT NOT NULL CHECK (kind IN ('support', 'streamer', 'princess', 'appeal', 'deal')),
    source_id INTEGER NOT NULL DEFAULT 0 CHECK (source_id >= 0),
    opened_at REAL CHECK (opened_at IS NULL OR opened_at > 0),
    state TEXT NOT NULL CHECK (state IN ('open', 'closing', 'unknown', 'closed')),
    close_attempted_at REAL CHECK (close_attempted_at IS NULL OR close_attempted_at > 0),
    closed_at REAL CHECK (closed_at IS NULL OR closed_at > 0),
    PRIMARY KEY (guild_id, channel_id),
    CHECK ((state = 'open' AND close_attempted_at IS NULL AND closed_at IS NULL) OR
           (state = 'closing' AND close_attempted_at IS NOT NULL AND closed_at IS NULL) OR
           (state = 'unknown' AND close_attempted_at IS NOT NULL AND closed_at IS NULL) OR
           (state = 'closed' AND close_attempted_at IS NOT NULL AND closed_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS ticket_rating_requests (
    token TEXT PRIMARY KEY CHECK (length(token) = 32),
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    channel_id INTEGER NOT NULL CHECK (channel_id > 0),
    user_id INTEGER NOT NULL CHECK (user_id > 0),
    service_id INTEGER NOT NULL CHECK (service_id <> 0),
    seller_id INTEGER NOT NULL CHECK (seller_id >= 0),
    created_at REAL NOT NULL CHECK (created_at > 0),
    expires_at REAL NOT NULL CHECK (expires_at > created_at),
    message_id INTEGER UNIQUE CHECK (message_id IS NULL OR message_id > 0),
    state TEXT NOT NULL CHECK (state IN ('reserved', 'sent', 'unknown', 'submitted', 'expired')),
    stars INTEGER,
    UNIQUE (guild_id, channel_id, user_id),
    CHECK ((service_id > 0 AND seller_id > 0) OR (service_id < 0 AND seller_id = 0)),
    CHECK ((state IN ('sent', 'submitted', 'expired') AND message_id IS NOT NULL) OR
           (state IN ('reserved', 'unknown') AND message_id IS NULL)),
    CHECK ((state = 'submitted' AND stars IS NOT NULL AND stars BETWEEN 1 AND 5) OR
           (state <> 'submitted' AND stars IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_verification_events_day
    ON verification_events(guild_id, verified_at);
CREATE INDEX IF NOT EXISTS idx_anti_nuke_events_day
    ON anti_nuke_events(guild_id, created_at);
CREATE INDEX IF NOT EXISTS idx_ticket_lifecycle_day
    ON ticket_lifecycle(guild_id, state, opened_at, closed_at);
CREATE INDEX IF NOT EXISTS idx_ticket_ratings_state
    ON ticket_rating_requests(guild_id, state, expires_at);
