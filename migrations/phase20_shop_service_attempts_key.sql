-- Proposal: applied at startup only by the backup-first runner (phase 20).
-- إصلاح L36: المفتاح الأساسي لـ shop_service_attempts كان attempt_id عالميًا عبر
-- كل السيرفرات؛ يعاد بناؤه بمفتاح مركّب (guild_id, attempt_id) مع نسخ الصفوف
-- الحالية. البناء القياسي في SQLite: جدول جديد + INSERT SELECT + DROP القديم +
-- RENAME، كلها داخل معاملة واحدة يديرها migration_runner.
CREATE TABLE IF NOT EXISTS shop_service_attempts_rebuild (
    guild_id INTEGER NOT NULL,
    service_id INTEGER NOT NULL,
    attempt_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, attempt_id)
);
INSERT INTO shop_service_attempts_rebuild (guild_id, service_id, attempt_id, created_at)
    SELECT guild_id, service_id, attempt_id, created_at FROM shop_service_attempts;
DROP TABLE shop_service_attempts;
ALTER TABLE shop_service_attempts_rebuild RENAME TO shop_service_attempts;
CREATE INDEX IF NOT EXISTS shop_service_attempts_service
    ON shop_service_attempts (guild_id, service_id);
