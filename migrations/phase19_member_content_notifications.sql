-- Proposal: applied only by the backup-first startup runner when explicitly enabled.
-- This stores explicit per-member opt-ins and at-most-once DM receipts; it sends nothing itself.
CREATE TABLE IF NOT EXISTS member_content_subscriptions (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    user_id INTEGER NOT NULL CHECK (user_id > 0),
    game_id TEXT NOT NULL CHECK (game_id IN (
        'cs2', 'pubg-battlegrounds', 'apex-legends', 'overwatch-2', 'call-of-duty', 'gta-v')),
    subscribed_at REAL NOT NULL CHECK (subscribed_at > 0),
    PRIMARY KEY (guild_id, user_id, game_id)
);
CREATE INDEX IF NOT EXISTS member_content_subscriptions_game
    ON member_content_subscriptions (guild_id, game_id, user_id);

CREATE TABLE IF NOT EXISTS member_content_notification_receipts (
    guild_id INTEGER NOT NULL CHECK (guild_id > 0),
    user_id INTEGER NOT NULL CHECK (user_id > 0),
    game_id TEXT NOT NULL CHECK (game_id IN (
        'cs2', 'pubg-battlegrounds', 'apex-legends', 'overwatch-2', 'call-of-duty', 'gta-v')),
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'sent', 'unknown')),
    attempt_nonce TEXT NOT NULL CHECK (length(attempt_nonce) = 32),
    message_id INTEGER,
    created_at REAL NOT NULL CHECK (created_at > 0),
    updated_at REAL NOT NULL CHECK (updated_at > 0),
    PRIMARY KEY (guild_id, user_id, source, external_id),
    CHECK ((state = 'sent' AND message_id IS NOT NULL AND message_id > 0) OR
           (state IN ('reserved', 'unknown') AND message_id IS NULL))
);
CREATE INDEX IF NOT EXISTS member_content_notification_user_rate
    ON member_content_notification_receipts (user_id, created_at);
CREATE INDEX IF NOT EXISTS member_content_notification_guild_rate
    ON member_content_notification_receipts (guild_id, created_at);
