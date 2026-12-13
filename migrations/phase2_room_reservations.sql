-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- Back up production and verify the migration on synthetic fixtures first.
CREATE TABLE IF NOT EXISTS game_room_reservations (
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'recorded', 'unknown')),
    attempt_nonce TEXT NOT NULL,
    channel_id INTEGER,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, game_id),
    CHECK ((state = 'recorded' AND channel_id IS NOT NULL) OR
           (state IN ('reserved', 'unknown') AND channel_id IS NULL))
);

-- Reject a channel being attributed to multiple games in the same guild.
-- Existing conflicting rows make index creation fail and require manual review.
CREATE UNIQUE INDEX IF NOT EXISTS game_room_reservations_channel_unique
    ON game_room_reservations (guild_id, channel_id) WHERE channel_id IS NOT NULL;

-- Proposed owner locks: retain pending/unknown locks for manual review.
-- No automatic expiry: a Discord request might have succeeded despite an error.
CREATE TABLE IF NOT EXISTS game_room_owner_reservations (
    guild_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    attempt_nonce TEXT NOT NULL,
    PRIMARY KEY (guild_id, owner_id),
    UNIQUE (guild_id, game_id)
);
