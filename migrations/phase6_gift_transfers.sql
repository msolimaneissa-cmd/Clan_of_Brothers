-- MANUAL PROPOSAL ONLY. Back up and rehearse before applying to any real data.
-- Receipt makes one Discord interaction idempotent, not distinct retries.
CREATE TABLE IF NOT EXISTS gift_transfers (
    guild_id INTEGER NOT NULL,
    interaction_id INTEGER NOT NULL,
    sender_id INTEGER NOT NULL,
    recipient_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    net INTEGER NOT NULL,
    day_key TEXT NOT NULL,
    PRIMARY KEY (guild_id, interaction_id)
);
