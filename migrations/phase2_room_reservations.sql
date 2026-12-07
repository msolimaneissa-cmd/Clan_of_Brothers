-- Proposal only. Do not run until existing duplicates are reviewed and reconciled.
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
