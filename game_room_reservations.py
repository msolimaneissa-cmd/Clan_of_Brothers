"""SQLite reservation primitives for a disabled, proposed game-room creation path.

The primary key limits one intent per guild and canonical game. A reservation
never expires automatically: interruption after Discord create requires human
review. This module performs no schema migration, network call or channel action.
"""
import math
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote

MIN_RECOVERY_AGE_SECONDS = 300


class RoomReservationConflict(RuntimeError):
    """Existing or changed room intent requires manual review."""


def _connect(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw'
    return sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)


def _key(guild_id, game_id):
    if (not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0
            or not isinstance(game_id, str) or not re.fullmatch(r'[a-z0-9-]{1,80}', game_id)):
        raise ValueError('Invalid game identity')
    return guild_id, game_id


def lookup(path, guild_id, game_id):
    key = _key(guild_id, game_id)
    with closing(_connect(path)) as conn:
        return conn.execute(
            'SELECT state, attempt_nonce, channel_id FROM game_room_reservations '
            'WHERE guild_id=? AND game_id=?', key).fetchone()


def reserve(path, guild_id, game_id):
    key = _key(guild_id, game_id)
    nonce = secrets.token_hex(16)
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            if conn.execute('SELECT 1 FROM game_room_reservations WHERE guild_id=? AND game_id=?', key).fetchone():
                raise RoomReservationConflict('Existing reservation requires review')
            conn.execute(
                "INSERT INTO game_room_reservations (guild_id, game_id, state, attempt_nonce, updated_at) "
                "VALUES (?, ?, 'reserved', ?, ?)", (*key, nonce, time.time()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return nonce


def mark_unknown(path, guild_id, game_id, nonce):
    _transition(path, guild_id, game_id, nonce, 'unknown', None)


def record(path, guild_id, game_id, nonce, channel_id):
    if not isinstance(channel_id, int) or isinstance(channel_id, bool) or channel_id <= 0:
        raise ValueError('Invalid channel')
    _transition(path, guild_id, game_id, nonce, 'recorded', channel_id)


def _transition(path, guild_id, game_id, nonce, state, channel_id):
    key = _key(guild_id, game_id)
    if not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce):
        raise ValueError('Invalid nonce')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute(
                'SELECT state, attempt_nonce FROM game_room_reservations '
                'WHERE guild_id=? AND game_id=?', key).fetchone()
            allowed = ('reserved',) if state == 'unknown' else ('reserved', 'unknown')
            if row is None or row[0] not in allowed or row[1] != nonce:
                raise RoomReservationConflict('Reservation changed or missing')
            if state == 'recorded' and conn.execute(
                    'SELECT 1 FROM game_room_reservations '
                    'WHERE guild_id=? AND channel_id=? AND game_id<>? LIMIT 1',
                    (guild_id, channel_id, game_id)).fetchone():
                raise RoomReservationConflict('Channel already belongs to another intent')
            conn.execute(
                'UPDATE game_room_reservations SET state=?, channel_id=?, updated_at=? '
                'WHERE guild_id=? AND game_id=? AND attempt_nonce=?',
                (state, channel_id, time.time(), *key, nonce))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _historical_plan(conn, guild_id):
    """Inspect a consistent DB snapshot; unknown or duplicate games block backfill."""
    import hashlib
    import json

    import game_room_identity

    rows = conn.execute(
        'SELECT channel_id, game FROM game_rooms WHERE guild_id=? ORDER BY channel_id LIMIT 2001', (guild_id,)
    ).fetchall()
    if len(rows) > 2000:
        raise RoomReservationConflict('Too many rooms for a safe review')
    identities = []
    seen = set()
    seen_channels = set()
    for channel_id, game_name in rows:
        if not isinstance(channel_id, int) or isinstance(channel_id, bool) or channel_id <= 0:
            raise RoomReservationConflict('Invalid historical room requires review')
        if channel_id in seen_channels:
            raise RoomReservationConflict('Channel recorded more than once requires review')
        seen_channels.add(channel_id)
        try:
            game_id = game_room_identity.identify(game_name)
        except (TypeError, ValueError) as ex:
            raise RoomReservationConflict('Invalid game name requires review') from ex
        if game_id is None or game_id in seen:
            raise RoomReservationConflict('Unknown or duplicated game requires review')
        seen.add(game_id)
        identities.append((game_id, channel_id))
    digest = hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    return identities, digest


def preview_backfill(path, guild_id):
    """Preview existing records; no SQLite writes or Discord reads/changes."""
    _key(guild_id, 'review')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN')
        try:
            result = _historical_plan(conn, guild_id)
            existing = conn.execute(
                'SELECT 1 FROM game_room_reservations WHERE guild_id=? LIMIT 1', (guild_id,)
            ).fetchone()
            if existing or conn.execute(
                    'SELECT 1 FROM game_room_owner_reservations WHERE guild_id=? LIMIT 1', (guild_id,)).fetchone():
                raise RoomReservationConflict('Existing intent requires manual review')
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise


def backfill_reviewed(path, guild_id, expected_digest):
    """Insert reviewed historical records atomically; never contact Discord.

    The caller must separately confirm ownership, visibility and authorization.
    Reject stale previews and any prior intent rather than merging automatically.
    """
    _key(guild_id, 'review')
    if not isinstance(expected_digest, str) or not re.fullmatch(r'[0-9a-f]{64}', expected_digest):
        raise ValueError('Invalid reviewed snapshot digest')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            identities, digest = _historical_plan(conn, guild_id)
            if digest != expected_digest:
                raise RoomReservationConflict('Records changed after review')
            if (conn.execute('SELECT 1 FROM game_room_reservations WHERE guild_id=? LIMIT 1', (guild_id,)).fetchone()
                    or conn.execute('SELECT 1 FROM game_room_owner_reservations WHERE guild_id=? LIMIT 1',
                                    (guild_id,)).fetchone()):
                raise RoomReservationConflict('Existing intent requires manual review')
            for game_id, channel_id in identities:
                conn.execute(
                    "INSERT INTO game_room_reservations "
                    "(guild_id, game_id, state, attempt_nonce, channel_id, updated_at) "
                    "VALUES (?, ?, 'recorded', ?, ?, ?)",
                    (guild_id, game_id, secrets.token_hex(16), channel_id, time.time()))
            conn.commit()
            return len(identities)
        except BaseException:
            conn.rollback()
            raise


def _ensure_reviewed(conn, guild_id):
    """Reject untracked or stale historical records; pending intents remain blocked."""
    identities, _digest = _historical_plan(conn, guild_id)
    rows = conn.execute(
        'SELECT game_id, state, channel_id FROM game_room_reservations WHERE guild_id=?',
        (guild_id,)).fetchall()
    recorded = {game_id: channel_id for game_id, state, channel_id in rows if state == 'recorded'}
    if dict(identities) != recorded:
        raise RoomReservationConflict('Room history and reviewed intents disagree')
    return dict(identities)


def _ensure_owner_intents(conn, guild_id):
    """Any pending or owner lock without an exact counterpart blocks new work."""
    cleanup_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                 "AND name='game_room_cleanup_attempts'").fetchone()
    if cleanup_table and conn.execute('SELECT 1 FROM game_room_cleanup_attempts WHERE guild_id=? LIMIT 1',
                                      (guild_id,)).fetchone():
        raise RoomReservationConflict('Unresolved room cleanup requires review')
    missing = conn.execute(
        "SELECT 1 FROM game_room_reservations r LEFT JOIN game_room_owner_reservations o "
        "ON r.guild_id=o.guild_id AND r.game_id=o.game_id AND r.attempt_nonce=o.attempt_nonce "
        "WHERE r.guild_id=? AND r.state IN ('reserved','unknown') AND "
        "(o.owner_id IS NULL OR typeof(o.owner_id)<>'integer' OR o.owner_id<=0 "
        "OR typeof(r.attempt_nonce)<>'text' OR length(r.attempt_nonce)<>32 "
        "OR r.attempt_nonce GLOB '*[^0-9a-f]*') LIMIT 1",
        (guild_id,)).fetchone()
    orphan = conn.execute(
        "SELECT 1 FROM game_room_owner_reservations o LEFT JOIN game_room_reservations r "
        "ON r.guild_id=o.guild_id AND r.game_id=o.game_id AND r.attempt_nonce=o.attempt_nonce "
        "AND r.state IN ('reserved','unknown') WHERE o.guild_id=? AND r.game_id IS NULL LIMIT 1",
        (guild_id,)).fetchone()
    if missing or orphan:
        raise RoomReservationConflict('Owner intents require manual review')


def reserve_reviewed(path, guild_id, game_id, owner_id, max_per_owner, max_active, *, guarded=False):
    """Atomically reserve game, owner and capacity before any Discord create."""
    import game_room_identity

    key = _key(guild_id, game_id)
    if (game_id not in game_room_identity.known_ids()
            or not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0
            or not isinstance(max_per_owner, int) or isinstance(max_per_owner, bool) or max_per_owner <= 0
            or not isinstance(max_active, int) or isinstance(max_active, bool) or max_active <= 0):
        raise ValueError('Invalid owner or capacity')
    nonce = secrets.token_hex(16)
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            identities = _ensure_reviewed(conn, guild_id)
            _ensure_owner_intents(conn, guild_id)
            if game_id in identities or conn.execute(
                    'SELECT 1 FROM game_room_reservations WHERE guild_id=? AND game_id=?', key).fetchone():
                raise RoomReservationConflict('Existing room or intent requires review')
            if conn.execute('SELECT 1 FROM game_room_owner_reservations WHERE guild_id=? AND owner_id=?',
                            (guild_id, owner_id)).fetchone():
                raise RoomReservationConflict('Owner has an unresolved intent')
            owned = conn.execute('SELECT count(*) FROM game_rooms WHERE guild_id=? AND owner_id=?',
                                 (guild_id, owner_id)).fetchone()[0]
            total = conn.execute('SELECT count(*) FROM game_room_reservations WHERE guild_id=?',
                                 (guild_id,)).fetchone()[0]
            if owned >= max_per_owner or total >= max_active:
                raise RoomReservationConflict('Room capacity reached')
            conn.execute(
                "INSERT INTO game_room_reservations (guild_id, game_id, state, attempt_nonce, updated_at) "
                "VALUES (?, ?, 'reserved', ?, ?)", (*key, nonce, time.time()))
            conn.execute('INSERT INTO game_room_owner_reservations (guild_id, owner_id, game_id, attempt_nonce) '
                         'VALUES (?,?,?,?)', (guild_id, owner_id, game_id, nonce))
            if guarded:
                conn.execute("INSERT INTO game_room_creation_guards VALUES (?,?,?,'prepared')", (*key, nonce))
            conn.commit()
            return nonce
        except BaseException:
            conn.rollback()
            raise


def release_after_verified_absence(path, guild_id, game_id, owner_id, nonce):
    """Release both locks after an authorized human verifies no channel exists.

    The caller must independently establish Discord absence, no in-flight create,
    and a failed/rolled-back DB record. A minimum age is only an additional guard,
    not proof that a request is finished or absent. Cache misses, timeouts and
    database errors do not prove absence. This operation performs no Discord I/O.
    """
    key = _key(guild_id, game_id)
    if (type(owner_id) is not int or owner_id <= 0 or not isinstance(nonce, str)
            or not re.fullmatch(r'[0-9a-f]{32}', nonce)):
        raise ValueError('Invalid owner or nonce')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            _ensure_reviewed(conn, guild_id)
            _ensure_owner_intents(conn, guild_id)
            guarded_schema = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                          "AND name='game_room_creation_guards'").fetchone()
            if guarded_schema and conn.execute(
                    'SELECT 1 FROM game_room_creation_guards WHERE guild_id=? AND game_id=?', key).fetchone():
                raise RoomReservationConflict('Guarded intent requires guarded recovery')
            intent = conn.execute(
                'SELECT state,attempt_nonce,channel_id,updated_at FROM game_room_reservations '
                'WHERE guild_id=? AND game_id=?', key).fetchone()
            owner = conn.execute(
                'SELECT owner_id,attempt_nonce FROM game_room_owner_reservations '
                'WHERE guild_id=? AND game_id=?', key).fetchone()
            if (intent is None or intent[:3] not in (('reserved', nonce, None), ('unknown', nonce, None))
                    or owner != (owner_id, nonce)):
                raise RoomReservationConflict('Reservation changed or was already recorded')
            timestamp = intent[3]
            now = time.time()
            if (type(timestamp) not in (int, float) or not math.isfinite(timestamp)
                    or not math.isfinite(now) or timestamp <= 0 or now - timestamp < MIN_RECOVERY_AGE_SECONDS):
                raise RoomReservationConflict('Reservation is not sufficiently stale for review')
            conn.execute('DELETE FROM game_room_owner_reservations '
                         'WHERE guild_id=? AND game_id=? AND attempt_nonce=?', (*key, nonce))
            conn.execute('DELETE FROM game_room_reservations '
                         'WHERE guild_id=? AND game_id=? AND attempt_nonce=?', (*key, nonce))
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def record_created(path, guild_id, game_id, nonce, room, *, guarded=False):
    """Atomically insert an initial room and finish its intent, with no network I/O.

    Call only after an externally verified channel creation. Any failure leaves
    the intent unresolved; never automatically create another Discord channel.
    """
    import json

    import game_room_identity

    key = _key(guild_id, game_id)
    if (not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce)
            or not isinstance(room, dict) or room.get('guild_id') != guild_id
            or game_room_identity.identify(room.get('game')) != game_id):
        raise ValueError('Room and reservation identity mismatch')
    owner_id = room.get('owner_id')
    if not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0:
        raise ValueError('Invalid room owner')
    channel_id = room.get('channel_id')
    if not isinstance(channel_id, int) or isinstance(channel_id, bool) or channel_id <= 0:
        raise ValueError('Invalid room channel')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            _ensure_reviewed(conn, guild_id)
            _ensure_owner_intents(conn, guild_id)
            if not guarded:
                guarded_schema = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                              "AND name='game_room_creation_guards'").fetchone()
                if guarded_schema and conn.execute(
                        'SELECT 1 FROM game_room_creation_guards WHERE guild_id=? AND game_id=?', key).fetchone():
                    raise RoomReservationConflict('Guarded intent requires guarded recording')
            row = conn.execute(
                'SELECT state, attempt_nonce FROM game_room_reservations WHERE guild_id=? AND game_id=?', key
            ).fetchone()
            owner = conn.execute('SELECT owner_id,attempt_nonce FROM game_room_owner_reservations '
                                 'WHERE guild_id=? AND game_id=?', key).fetchone()
            if row not in (('reserved', nonce), ('unknown', nonce)) or owner != (room.get('owner_id'), nonce):
                raise RoomReservationConflict('Room or owner intent changed or requires review')
            if conn.execute('SELECT 1 FROM game_room_reservations WHERE guild_id=? AND channel_id=?',
                            (guild_id, channel_id)).fetchone():
                raise RoomReservationConflict('Channel already belongs to another intent')
            conn.execute(
                'INSERT INTO game_rooms (channel_id, guild_id, owner_id, game, emoji, mode, limit_n, '
                'locked, name_pinned, status_text, panel_msg_id, lfg_msg_id, lfg_channel_id, '
                'permitted_ids, blocked_ids, peak, joined_ever, empty_since, created_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (channel_id, guild_id, room['owner_id'], room['game'], room['emoji'], room['mode'],
                 int(room['limit_n']), int(room['locked']), int(room['name_pinned']), room['status_text'],
                 int(room['panel_msg_id']), int(room['lfg_msg_id']), int(room['lfg_channel_id']),
                 json.dumps(room['permitted_ids']), json.dumps(room['blocked_ids']), int(room['peak']),
                 int(room['joined_ever']), float(room['empty_since']), float(room['created_at'])))
            changed = conn.execute(
                "UPDATE game_room_reservations SET state='recorded', channel_id=?, updated_at=? "
                "WHERE guild_id=? AND game_id=? AND state IN ('reserved','unknown') AND attempt_nonce=?",
                (channel_id, time.time(), *key, nonce)).rowcount
            if changed != 1:
                raise RoomReservationConflict('Room intent changed')
            removed = conn.execute('DELETE FROM game_room_owner_reservations '
                                   'WHERE guild_id=? AND game_id=? AND attempt_nonce=?',
                                   (*key, nonce)).rowcount
            if removed != 1:
                raise RoomReservationConflict('Owner intent changed')
            if guarded:
                removed_guard = conn.execute('DELETE FROM game_room_creation_guards WHERE guild_id=? '
                                             "AND game_id=? AND attempt_nonce=? AND state='dispatching'",
                                             (*key, nonce)).rowcount
                if removed_guard != 1:
                    raise RoomReservationConflict('Create guard changed')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def audit_ledger(path, guild_id, *, limit=2000):
    """Compare bounded room and intent records in one read-only DB snapshot.

    Returns aggregate counts only. Discord state and the outcome of an unknown
    create are not checked, and an incomplete snapshot cannot justify repair.
    """
    import game_room_identity

    _key(guild_id, 'review')
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 2000:
        raise ValueError('Invalid audit limit')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as conn:
        conn.execute('BEGIN')
        try:
            rooms = conn.execute('SELECT channel_id,game FROM game_rooms WHERE guild_id=? '
                                 'ORDER BY channel_id LIMIT ?', (guild_id, limit + 1)).fetchall()
            intents = conn.execute('SELECT game_id,state,channel_id,attempt_nonce FROM game_room_reservations '
                                   'WHERE guild_id=? ORDER BY game_id LIMIT ?', (guild_id, limit + 1)).fetchall()
            owners = conn.execute('SELECT owner_id,game_id,attempt_nonce FROM game_room_owner_reservations '
                                  'WHERE guild_id=? ORDER BY owner_id LIMIT ?', (guild_id, limit + 1)).fetchall()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    counts = {'rooms': len(rooms[:limit]), 'reserved': 0, 'unknown': 0, 'recorded': 0,
              'invalid_intents': 0, 'unresolved_rooms': 0, 'duplicate_games': 0,
              'untracked_rooms': 0, 'stale_recorded': 0, 'owner_locks': len(owners[:limit]),
              'unpaired_pending': 0, 'orphan_owner_locks': 0, 'invalid_owner_locks': 0}
    room_pairs, intent_pairs = set(), set()
    pending_pairs, owner_pairs = set(), set()
    for channel_id, name in rooms[:limit]:
        try:
            if not isinstance(channel_id, int) or isinstance(channel_id, bool) or channel_id <= 0:
                raise ValueError('Invalid channel')
            game_id = game_room_identity.identify(name)
            if game_id is None:
                raise ValueError('Unknown identity')
        except (TypeError, ValueError):
            counts['unresolved_rooms'] += 1
            continue
        room_pairs.add((game_id, channel_id))
    for game_id, state, channel_id, nonce in intents[:limit]:
        valid_channel = isinstance(channel_id, int) and not isinstance(channel_id, bool) and channel_id > 0
        if (game_id not in game_room_identity.known_ids() or state not in ('reserved', 'unknown', 'recorded')
                or (state == 'recorded' and not valid_channel)
                or (state in ('reserved', 'unknown') and channel_id is not None)):
            counts['invalid_intents'] += 1
            continue
        counts[state] += 1
        if state == 'recorded':
            intent_pairs.add((game_id, channel_id))
        else:
            pending_pairs.add((game_id, nonce))
    for owner_id, game_id, nonce in owners[:limit]:
        if (not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0
                or game_id not in game_room_identity.known_ids() or not isinstance(nonce, str)
                or not re.fullmatch(r'[0-9a-f]{32}', nonce)):
            counts['invalid_owner_locks'] += 1
            continue
        owner_pairs.add((game_id, nonce))
    # إصلاح M32: «الألعاب المكررة» تُحسب من نوايا recorded المتعددة لنفس اللعبة
    # (غرفة لكل فريق مشروعة ومتوقعة في المخطط الجديد) — التجميع السابق لصفوف
    # game_rooms باللعبة كان يعلن مكررات وهمية لكل سيرفر فيه أكثر من فريق.
    recorded_per_game = {}
    for game_id, state, channel_id, nonce in intents[:limit]:
        if state == 'recorded':
            recorded_per_game[game_id] = recorded_per_game.get(game_id, 0) + 1
    counts['unpaired_pending'] = len(pending_pairs - owner_pairs)
    counts['orphan_owner_locks'] = len(owner_pairs - pending_pairs)
    counts['duplicate_games'] = sum(size > 1 for size in recorded_per_game.values())
    counts['untracked_rooms'] = len(room_pairs - intent_pairs)
    counts['stale_recorded'] = len(intent_pairs - room_pairs)
    return counts, len(rooms) > limit or len(intents) > limit or len(owners) > limit


def begin_guarded_create(path, guild_id, game_id, nonce):
    """Fence a create BEFORE Discord I/O; dispatching is never expired automatically."""
    key = _key(guild_id, game_id)
    if not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce):
        raise ValueError('Invalid nonce')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            changed = conn.execute(
                "UPDATE game_room_creation_guards SET state='dispatching' WHERE guild_id=? AND game_id=? "
                "AND attempt_nonce=? AND state='prepared' AND EXISTS "
                "(SELECT 1 FROM game_room_reservations r WHERE r.guild_id=? AND r.game_id=? "
                "AND r.attempt_nonce=? AND r.state='reserved' AND r.channel_id IS NULL)",
                (*key, nonce, *key, nonce)).rowcount
            if changed != 1:
                raise RoomReservationConflict('Create intent was released or changed')
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def recovery_preview(path, guild_id, game_id):
    """Return a stale, provably never-dispatched guarded intent for review only."""
    key = _key(guild_id, game_id)
    with closing(_connect(path)) as conn:
        row = conn.execute(
            'SELECT r.state,r.attempt_nonce,r.channel_id,r.updated_at,o.owner_id,g.state,g.attempt_nonce '
            'FROM game_room_reservations r '
            'JOIN game_room_owner_reservations o ON o.guild_id=r.guild_id AND o.game_id=r.game_id '
            'AND o.attempt_nonce=r.attempt_nonce '
            'JOIN game_room_creation_guards g ON g.guild_id=r.guild_id AND g.game_id=r.game_id '
            'AND g.attempt_nonce=r.attempt_nonce WHERE r.guild_id=? AND r.game_id=?', key).fetchone()
    now = time.time()
    if (not row or row[0] != 'reserved' or row[2] is not None or row[5] != 'prepared'
            or type(row[3]) not in (int, float) or not math.isfinite(row[3]) or row[3] <= 0
            or not math.isfinite(now) or now - row[3] < MIN_RECOVERY_AGE_SECONDS):
        raise RoomReservationConflict('Intent is recent, ambiguous, dispatched or unguarded')
    return row[4], row[1], row[3]


def recover_guarded(path, guild_id, game_id, owner_id, nonce, expected_timestamp, operator_id, reason):
    """Release a stale PREPARED intent and append audit atomically; caller checks Discord."""
    key = _key(guild_id, game_id)
    if (type(owner_id) is not int or owner_id <= 0 or type(operator_id) is not int or operator_id <= 0
            or not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce)
            or not isinstance(reason, str) or not 3 <= len(reason.strip()) <= 300):
        raise ValueError('Invalid recovery parameters')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            _ensure_reviewed(conn, guild_id)
            _ensure_owner_intents(conn, guild_id)
            row = conn.execute(
                'SELECT r.state,r.attempt_nonce,r.channel_id,r.updated_at,o.owner_id,g.state '
                'FROM game_room_reservations r '
                'JOIN game_room_owner_reservations o ON o.guild_id=r.guild_id AND o.game_id=r.game_id '
                'AND o.attempt_nonce=r.attempt_nonce '
                'JOIN game_room_creation_guards g ON g.guild_id=r.guild_id AND g.game_id=r.game_id '
                'AND g.attempt_nonce=r.attempt_nonce WHERE r.guild_id=? AND r.game_id=?', key).fetchone()
            now = time.time()
            if (row is None or row[:3] != ('reserved', nonce, None) or row[3] != expected_timestamp
                    or row[4:] != (owner_id, 'prepared') or type(row[3]) not in (int, float)
                    or not math.isfinite(row[3]) or row[3] <= 0 or not math.isfinite(now)
                    or now - row[3] < MIN_RECOVERY_AGE_SECONDS):
                raise RoomReservationConflict('Intent changed, is recent, or create may be in flight')
            conn.execute('INSERT INTO game_room_recovery_audit '
                         '(guild_id,game_id,owner_id,operator_id,attempt_nonce,reason,created_at) VALUES (?,?,?,?,?,?,?)',
                         (guild_id, game_id, owner_id, operator_id, nonce, reason.strip(), now))
            conn.execute('DELETE FROM game_room_creation_guards WHERE guild_id=? AND game_id=? AND attempt_nonce=?',
                         (*key, nonce))
            conn.execute('DELETE FROM game_room_owner_reservations WHERE guild_id=? AND game_id=? AND attempt_nonce=?',
                         (*key, nonce))
            conn.execute('DELETE FROM game_room_reservations WHERE guild_id=? AND game_id=? AND attempt_nonce=?',
                         (*key, nonce))
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def _check_recorded_deletion(conn, guild_id, game_id, channel_id, owner_id, nonce=None, cleanup_attempt=None):
    """Verify the exact recorded identity while the caller holds a DB snapshot."""
    import game_room_identity

    key = _key(guild_id, game_id)
    if (game_id not in game_room_identity.known_ids() or type(channel_id) is not int or channel_id <= 0
            or type(owner_id) is not int or owner_id <= 0):
        raise ValueError('Invalid recorded room identity')
    room = conn.execute('SELECT game, owner_id FROM game_rooms WHERE guild_id=? AND channel_id=?',
                        (guild_id, channel_id)).fetchone()
    intent = conn.execute('SELECT state, attempt_nonce, channel_id FROM game_room_reservations '
                          'WHERE guild_id=? AND game_id=?', key).fetchone()
    if (room is None or room[1] != owner_id or game_room_identity.identify(room[0]) != game_id
            or intent is None or intent[0] != 'recorded' or intent[2] != channel_id
            or not isinstance(intent[1], str) or not re.fullmatch(r'[0-9a-f]{32}', intent[1])
            or (nonce is not None and nonce != intent[1])):
        raise RoomReservationConflict('Recorded room changed or is unverified')
    if (conn.execute('SELECT 1 FROM game_room_owner_reservations WHERE guild_id=? AND game_id=?', key).fetchone()
            or conn.execute('SELECT 1 FROM game_room_creation_guards WHERE guild_id=? AND game_id=?', key).fetchone()):
        raise RoomReservationConflict('Unresolved room guard requires review')
    has_cleanup_schema = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                      "AND name='game_room_cleanup_attempts'").fetchone()
    if has_cleanup_schema:
        attempt = conn.execute('SELECT attempt_nonce FROM game_room_cleanup_attempts WHERE guild_id=? AND game_id=?',
                               key).fetchone()
        if attempt is not None and attempt[0] != cleanup_attempt:
            raise RoomReservationConflict('Cleanup attempt requires review')
        if cleanup_attempt is not None and (attempt is None or attempt[0] != cleanup_attempt):
            raise RoomReservationConflict('Cleanup attempt changed')
    elif cleanup_attempt is not None:
        raise RoomReservationConflict('Cleanup schema unavailable')
    return intent[1]


def inspect_recorded_for_deletion(path, guild_id, game_id, channel_id, owner_id):
    """Read a deletion snapshot; it does not establish Discord absence or lock Discord."""
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN')
        try:
            nonce = _check_recorded_deletion(conn, guild_id, game_id, channel_id, owner_id)
            conn.commit()
            return nonce
        except BaseException:
            conn.rollback()
            raise


def record_confirmed_deletion(path, guild_id, game_id, channel_id, owner_id, nonce):
    """Atomically remove matching records only after the caller confirms Discord deletion.

    This function does not contact Discord. An error or ambiguous external result
    must leave the recorded reservation in place for manual reconciliation.
    """
    if not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce):
        raise ValueError('Invalid reservation nonce')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            _check_recorded_deletion(conn, guild_id, game_id, channel_id, owner_id, nonce)
            removed = conn.execute('DELETE FROM game_rooms WHERE guild_id=? AND channel_id=? AND owner_id=?',
                                   (guild_id, channel_id, owner_id)).rowcount
            removed_intent = conn.execute("DELETE FROM game_room_reservations WHERE guild_id=? AND game_id=? "
                                          "AND state='recorded' AND channel_id=? AND attempt_nonce=?",
                                          (guild_id, game_id, channel_id, nonce)).rowcount
            if removed != 1 or removed_intent != 1:
                raise RoomReservationConflict('Recorded room changed during deletion')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def release_stale_recorded(path, guild_id, game_id, channel_id, nonce):
    """Release a recorded reservation whose game_rooms row is already gone.

    إصلاح H7: مرجع 'recorded' بلا صف غرفة مطابق (stale_recorded) لا يمر عبر
    بروتوكول الحذف المؤكد لأنه يتطلب صف غرفة حيًا. المستدعي يجب أن يؤكد أولًا
    غياب القناة من ديسكورد حيًا (fetch_channel → 404)؛ هنا نتحقق من أن الصف
    غائب فعلًا وأن الحجز مطابق بالضبط ولا توجد مطالبات تنظيف أو حراسة حية،
    ثم نحذف الحجز اليتيم وحده تحت قفل كتابة واحد.
    """
    key = _key(guild_id, game_id)
    if (type(channel_id) is not int or channel_id <= 0
            or not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce)):
        raise ValueError('Invalid stale reservation release')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            intent = conn.execute(
                'SELECT state,attempt_nonce,channel_id FROM game_room_reservations '
                'WHERE guild_id=? AND game_id=?', key).fetchone()
            if intent is None or intent != ('recorded', nonce, channel_id):
                raise RoomReservationConflict('Reservation changed or is not stale recorded')
            if conn.execute('SELECT 1 FROM game_rooms WHERE guild_id=? AND channel_id=?',
                            (guild_id, channel_id)).fetchone():
                raise RoomReservationConflict(
                    'Room record still exists; use the confirmed deletion protocol')
            if (conn.execute('SELECT 1 FROM game_room_owner_reservations WHERE guild_id=? AND game_id=?',
                             key).fetchone()
                    or conn.execute('SELECT 1 FROM game_room_creation_guards WHERE guild_id=? AND game_id=?',
                                    key).fetchone()):
                raise RoomReservationConflict('Unresolved room guard requires review')
            cleanup_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                         "AND name='game_room_cleanup_attempts'").fetchone()
            if cleanup_table and conn.execute(
                    'SELECT 1 FROM game_room_cleanup_attempts WHERE guild_id=? AND game_id=?',
                    key).fetchone():
                raise RoomReservationConflict('Unresolved cleanup attempt requires review')
            removed = conn.execute(
                "DELETE FROM game_room_reservations WHERE guild_id=? AND game_id=? "
                "AND state='recorded' AND channel_id=? AND attempt_nonce=?",
                (guild_id, game_id, channel_id, nonce)).rowcount
            if removed != 1:
                raise RoomReservationConflict('Reservation changed during release')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def legacy_creation_permitted(path):
    """Allow legacy room operations only when the reservation protocol is idle.

    إصلاح C3/C4: جداول الحجز أصبحت جزءًا من مخطط التثبيت الافتراضي، فوجود الجداول
    وحده لم يعد دليلًا على تبنّي البروتوكول. السقّة تشتغل الآن على الحالة الفعلية:
    أي صف في جداول الحجز أو الحراسة = البروتوكول استُخدم (أو ما زال حيًّا) → رفض
    المسار القديم. جداول غائبة (قاعدة قديمة) أو فاضية (بروتوكول معطّل) = مسموح.
    A missing, inaccessible or malformed database is not evidence of safety.
    """
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        for table in ('game_room_reservations', 'game_room_owner_reservations',
                      'game_room_creation_guards'):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone()
            if exists is None:
                continue  # قاعدة قديمة قبل المخطط الكامل — لا حالة بروتوكول أصلًا
            if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None:  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                return False
    return True
