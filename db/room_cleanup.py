"""Durable cleanup claims. No Discord I/O and no implicit schema creation."""
import secrets
import time
from contextlib import closing

import game_room_reservations as reservations


# إصلاح H9: صفوف 'dispatching' أقدم من ذلك تعتبر عالقة (انقطاع أثناء الحذف)
# ويجوز إعادة المطالبة بها بعد هذا العمر بدل بقائها مسدّدة للسيرفر للأبد.
STALE_CLAIM_AGE_SECONDS = 600


def candidates(path, limit=500, offset=0, *, strict=True):
    """List recorded rooms for the guarded cleanup cycle with offset/limit paging.

    The default call keeps the historical contract: more than ``limit`` rooms
    raises ``RoomReservationConflict`` so an unbounded cycle fails closed.
    Paging callers pass ``strict=False`` and keep requesting pages (advancing
    ``offset``) until a page returns fewer rows than ``limit``.
    """
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('Invalid limit')
    if type(offset) is not int or not 0 <= offset <= 100_000_000:
        raise ValueError('Invalid offset')
    if type(strict) is not bool:
        raise ValueError('Invalid strict flag')
    with closing(reservations._connect(path)) as conn:
        rows = conn.execute('SELECT guild_id,channel_id,owner_id,game FROM game_rooms '
                            'ORDER BY guild_id,channel_id LIMIT ? OFFSET ?',
                            (limit + (1 if strict else 0), offset)).fetchall()
    if strict and len(rows) > limit:
        raise reservations.RoomReservationConflict('Room list is truncated')
    return rows[:limit]


def prepare(path, guild_id, game_id, channel_id, owner_id):
    attempt = secrets.token_hex(16)
    with closing(reservations._connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            nonce = reservations._check_recorded_deletion(conn, guild_id, game_id, channel_id, owner_id)
            if (conn.execute("SELECT 1 FROM game_room_reservations WHERE guild_id=? AND state IN ('reserved','unknown') LIMIT 1",
                             (guild_id,)).fetchone()
                    or conn.execute('SELECT 1 FROM game_room_owner_reservations WHERE guild_id=? LIMIT 1',
                                    (guild_id,)).fetchone()
                    or conn.execute('SELECT 1 FROM game_room_creation_guards WHERE guild_id=? LIMIT 1',
                                    (guild_id,)).fetchone()):
                raise reservations.RoomReservationConflict('Guild has unresolved room intents')
            conn.execute("INSERT INTO game_room_cleanup_attempts VALUES (?,?,?,?,?,?,'prepared',?)",
                         (guild_id, game_id, channel_id, owner_id, nonce, attempt, time.time()))
            conn.commit()
            return nonce, attempt
        except BaseException:
            conn.rollback()
            raise


def dispatch(path, guild_id, game_id, channel_id, owner_id, nonce, attempt):
    with closing(reservations._connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            reservations._check_recorded_deletion(conn, guild_id, game_id, channel_id, owner_id, nonce, attempt)
            if (conn.execute("SELECT 1 FROM game_room_reservations WHERE guild_id=? AND state IN ('reserved','unknown') LIMIT 1",
                             (guild_id,)).fetchone()
                    or conn.execute('SELECT 1 FROM game_room_owner_reservations WHERE guild_id=? LIMIT 1',
                                    (guild_id,)).fetchone()
                    or conn.execute('SELECT 1 FROM game_room_creation_guards WHERE guild_id=? LIMIT 1',
                                    (guild_id,)).fetchone()):
                raise reservations.RoomReservationConflict('Guild has unresolved room intents')
            changed = conn.execute("UPDATE game_room_cleanup_attempts SET state='dispatching' "
                                   "WHERE guild_id=? AND game_id=? AND channel_id=? AND owner_id=? "
                                   "AND reservation_nonce=? AND attempt_nonce=? AND state='prepared'",
                                   (guild_id, game_id, channel_id, owner_id, nonce, attempt)).rowcount
            if changed != 1:
                raise reservations.RoomReservationConflict('Cleanup claim changed')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def finish(path, guild_id, game_id, channel_id, owner_id, nonce, attempt):
    """Commit after an acknowledged delete; failure preserves the dispatch claim."""
    with closing(reservations._connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            reservations._check_recorded_deletion(conn, guild_id, game_id, channel_id, owner_id, nonce, attempt)
            claim = conn.execute("SELECT 1 FROM game_room_cleanup_attempts WHERE guild_id=? AND game_id=? "
                                 "AND channel_id=? AND owner_id=? AND reservation_nonce=? AND attempt_nonce=? "
                                 "AND state='dispatching'", (guild_id, game_id, channel_id, owner_id, nonce, attempt)).fetchone()
            if not claim:
                raise reservations.RoomReservationConflict('Cleanup outcome is not dispatching')
            if conn.execute('DELETE FROM game_rooms WHERE guild_id=? AND channel_id=? AND owner_id=?',
                            (guild_id, channel_id, owner_id)).rowcount != 1:
                raise reservations.RoomReservationConflict('Room changed')
            if conn.execute("DELETE FROM game_room_reservations WHERE guild_id=? AND game_id=? "
                            "AND channel_id=? AND attempt_nonce=? AND state='recorded'",
                            (guild_id, game_id, channel_id, nonce)).rowcount != 1:
                raise reservations.RoomReservationConflict('Reservation changed')
            if conn.execute('DELETE FROM game_room_cleanup_attempts WHERE guild_id=? AND game_id=? AND attempt_nonce=?',
                            (guild_id, game_id, attempt)).rowcount != 1:
                raise reservations.RoomReservationConflict('Cleanup claim changed')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def schema_installed(path):
    with closing(reservations._connect(path)) as conn:
        return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                 "AND name='game_room_cleanup_attempts'").fetchone())


def _dispatching_rows(conn, guild_id, older_than, now, limit):
    rows = conn.execute(
        "SELECT game_id,channel_id,owner_id,reservation_nonce,attempt_nonce,created_at "
        "FROM game_room_cleanup_attempts WHERE guild_id=? AND state='dispatching' "
        "ORDER BY created_at LIMIT ?", (guild_id, limit)).fetchall()
    out = []
    for game_id, channel_id, owner_id, nonce, attempt, created_at in rows:
        if (type(created_at) not in (int, float) or created_at <= 0
                or now - created_at < older_than):
            continue
        out.append({'game_id': game_id, 'channel_id': channel_id, 'owner_id': owner_id,
                    'reservation_nonce': nonce, 'attempt_nonce': attempt,
                    'created_at': created_at})
        if len(out) >= limit:
            break
    return out


def stale_claims(path, guild_id, *, older_than=STALE_CLAIM_AGE_SECONDS, now=None, limit=200):
    """Read-only list of cleanup claims stuck in 'dispatching' beyond ``older_than``."""
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError('Invalid guild')
    if type(older_than) is not int or older_than <= 0:
        raise ValueError('Invalid stale age')
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('Invalid stale limit')
    if now is None:
        now = time.time()
    if type(now) not in (int, float) or now <= 0:
        raise ValueError('Invalid system clock')
    with closing(reservations._connect(path)) as conn:
        table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                             "AND name='game_room_cleanup_attempts'").fetchone()
        if not table:
            return []
        return _dispatching_rows(conn, guild_id, older_than, now, limit)


def reclaim_stale(path, guild_id, *, older_than=STALE_CLAIM_AGE_SECONDS, now=None):
    """Re-claim cleanup attempts stuck in 'dispatching' beyond ``older_than``.

    إصلاح H9: انقطاع البوت أثناء الحذف كان يترك صف 'dispatching' للأبد فيستحيل
    إكمال التنظيف. الصف العالق يُحذف هنا تحت قفل كتابة واحد فتستطيع الدورة
    إعادة ملاحظة الغرفة والمطالبة بها من جديد؛ الحجز نفسه يبقى 'recorded' كما هو.
    لا اتصال بديسكورد ولا إنشاء مخطط ضمني؛ قاعدة بلا مخطط تعيد صفرًا بأمان.
    """
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError('Invalid guild')
    if type(older_than) is not int or older_than <= 0:
        raise ValueError('Invalid stale age')
    if now is None:
        now = time.time()
    if type(now) not in (int, float) or now <= 0:
        raise ValueError('Invalid system clock')
    with closing(reservations._connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                 "AND name='game_room_cleanup_attempts'").fetchone()
            if not table:
                conn.commit()
                return 0
            rows = _dispatching_rows(conn, guild_id, older_than, now, 500)
            released = 0
            for claim in rows:
                released += conn.execute(
                    "DELETE FROM game_room_cleanup_attempts WHERE guild_id=? AND game_id=? "
                    "AND channel_id=? AND owner_id=? AND reservation_nonce=? AND attempt_nonce=? "
                    "AND state='dispatching'",
                    (guild_id, claim['game_id'], claim['channel_id'], claim['owner_id'],
                     claim['reservation_nonce'], claim['attempt_nonce'])).rowcount
            conn.commit()
            return released
        except BaseException:
            conn.rollback()
            raise


def release_claim(path, guild_id, game_id, channel_id, owner_id, nonce, attempt):
    """تحرير مطالبة تنظيف واحدة (dispatching/prepared) بعد تأكيد المستدعي غياب القناة حيًا.

    إصلاح H8/H9: نهاية نهائية بديلة عن بقاء المطالبة عالقة؛ الحجز وصف الغرفة
    لا يُمسان هنا — فك السجل الكامل يمر عبر بروتوكول الحذف المؤكد فقط.
    """
    if (type(guild_id) is not int or guild_id <= 0 or type(channel_id) is not int or channel_id <= 0
            or type(owner_id) is not int or owner_id <= 0 or not isinstance(game_id, str) or not game_id
            or not isinstance(nonce, str) or len(nonce) != 32 or not isinstance(attempt, str)
            or len(attempt) != 32):
        raise ValueError('Invalid cleanup claim release')
    with closing(reservations._connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                 "AND name='game_room_cleanup_attempts'").fetchone()
            if not table:
                raise reservations.RoomReservationConflict('Cleanup schema is unavailable')
            changed = conn.execute(
                "DELETE FROM game_room_cleanup_attempts WHERE guild_id=? AND game_id=? "
                "AND channel_id=? AND owner_id=? AND reservation_nonce=? AND attempt_nonce=? "
                "AND state IN ('dispatching','prepared')",
                (guild_id, game_id, channel_id, owner_id, nonce, attempt)).rowcount
            if changed != 1:
                raise reservations.RoomReservationConflict('Cleanup claim changed during release')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def has_pending(path, guild_id, channel_id):
    """Detect cleanup claims; older databases without this optional schema have none."""
    if type(guild_id) is not int or guild_id <= 0 or type(channel_id) is not int or channel_id <= 0:
        raise ValueError('Invalid room')
    with closing(reservations._connect(path)) as conn:
        table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_room_cleanup_attempts'").fetchone()
        if not table:
            return False
        return bool(conn.execute('SELECT 1 FROM game_room_cleanup_attempts WHERE guild_id=? AND channel_id=?',
                                 (guild_id, channel_id)).fetchone())


def read_room(path, guild_id, channel_id):
    """Read one existing room for a cleanup attempt without using the shared connection."""
    import json

    with closing(reservations._connect(path)) as conn:
        row = conn.execute('SELECT channel_id,guild_id,owner_id,game,emoji,mode,limit_n,locked,name_pinned,'
                           'status_text,panel_msg_id,lfg_msg_id,lfg_channel_id,permitted_ids,blocked_ids,'
                           'peak,joined_ever,empty_since,created_at FROM game_rooms WHERE guild_id=? AND channel_id=?',
                           (guild_id, channel_id)).fetchone()
    if row is None:
        return None
    permitted, blocked = json.loads(row[13] or '[]'), json.loads(row[14] or '[]')
    if (not isinstance(permitted, list) or not isinstance(blocked, list)
            or any(type(v) is not int or v <= 0 for v in permitted + blocked)):
        raise ValueError('Invalid room membership data')
    return {'channel_id': row[0], 'guild_id': row[1], 'owner_id': row[2], 'game': row[3], 'emoji': row[4],
            'mode': row[5], 'limit_n': row[6], 'locked': bool(row[7]), 'name_pinned': bool(row[8]),
            'status_text': row[9] or '', 'panel_msg_id': row[10] or 0, 'lfg_msg_id': row[11] or 0,
            'lfg_channel_id': row[12] or 0, 'permitted_ids': permitted, 'blocked_ids': blocked,
            'peak': row[15] or 0, 'joined_ever': bool(row[16]), 'empty_since': float(row[17] or 0),
            'created_at': float(row[18] or 0)}
