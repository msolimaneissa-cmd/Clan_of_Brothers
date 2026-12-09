-- Proposal: applied at startup only by the backup-first runner (phase 21).
-- إصلاح M32: المفتاح الأساسي لسجل الحجز كان (guild_id, game_id) — لا يسمح بفريقين
-- لنفس اللعبة في السيرفر، بينما مصمم الغرف يسمح بذلك صراحة. يعاد البناء بمفتاح
-- (guild_id, game_id, attempt_nonce) كي يصبح كل فريق/محاولة صفًا مستقلًا، مع بقاء
-- القيد الجزئي فريد القناة (قناة واحدة ← لعبة واحدة) كما هو. بروتوكول الكتابة الحالي
-- يعتمد attempt_nonce في كل عباراته فلا يتغير سلوكه للفريق الواحد.
CREATE TABLE IF NOT EXISTS game_room_reservations_multi (
    guild_id INTEGER NOT NULL,
    game_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'recorded', 'unknown')),
    attempt_nonce TEXT NOT NULL,
    channel_id INTEGER,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, game_id, attempt_nonce),
    CHECK ((state = 'recorded' AND channel_id IS NOT NULL) OR
           (state IN ('reserved', 'unknown') AND channel_id IS NULL))
);
INSERT INTO game_room_reservations_multi (guild_id, game_id, state, attempt_nonce, channel_id, updated_at)
    SELECT guild_id, game_id, state, attempt_nonce, channel_id, updated_at
    FROM game_room_reservations;
DROP TABLE game_room_reservations;
ALTER TABLE game_room_reservations_multi RENAME TO game_room_reservations;
-- قيد القناة الفريد يعاد بناؤه على الجدول الجديد (نفس الاسم والدلالة السابقة).
CREATE UNIQUE INDEX IF NOT EXISTS game_room_reservations_channel_unique
    ON game_room_reservations (guild_id, channel_id) WHERE channel_id IS NOT NULL;
