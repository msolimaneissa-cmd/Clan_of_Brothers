-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
CREATE TABLE IF NOT EXISTS xp_wipe_epochs (
    guild_id INTEGER PRIMARY KEY,
    cutoff_snowflake INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS cosmetic_purchase_receipts (
    guild_id INTEGER NOT NULL,
    interaction_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    price INTEGER NOT NULL,
    result INTEGER,
    PRIMARY KEY (guild_id, interaction_id)
);
