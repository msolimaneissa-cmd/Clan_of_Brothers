-- Proposal: applied at startup only when AUTO_MIGRATIONS_ENABLED=1, without any disk backup (owner decision: zero backups).
CREATE TABLE IF NOT EXISTS admin_reconciliation_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    actor_id INTEGER NOT NULL,
    record_type TEXT NOT NULL CHECK (record_type IN ('mvp', 'outbox', 'shop')),
    record_key TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('confirm', 'fail', 'release')),
    message_id INTEGER,
    reason TEXT NOT NULL,
    evidence TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (guild_id, record_type, record_key, attempt_id)
);
