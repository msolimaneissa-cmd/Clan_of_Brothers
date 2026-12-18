-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
-- An unresolved attempt may mean Discord acted. Never expire or resend it automatically.
CREATE TABLE IF NOT EXISTS shop_service_controls (
    guild_id INTEGER NOT NULL,
    service_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    PRIMARY KEY (guild_id, service_id)
);
CREATE TABLE IF NOT EXISTS shop_service_attempts (
    guild_id INTEGER NOT NULL,
    service_id INTEGER NOT NULL,
    attempt_id TEXT NOT NULL PRIMARY KEY,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS shop_service_attempts_service
    ON shop_service_attempts (guild_id, service_id);
