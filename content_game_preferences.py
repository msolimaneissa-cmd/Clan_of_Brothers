"""Per-guild game selections; no network, schema creation or publishing.

The guarded publisher uses selections for allowlisted news games. Only stable IDs explicitly
listed by game_room_identity are accepted, never a fuzzy match or arbitrary URL.
"""
import os
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote

import game_room_identity


def _key(guild_id, game_id):
    if (not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0
            or not isinstance(game_id, str) or game_id not in game_room_identity.known_ids()):
        raise ValueError('Invalid game preference identity')
    return guild_id, game_id


def _connect(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw'
    return sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)


def read(path, guild_id, game_id):
    key = _key(guild_id, game_id)
    with closing(_connect(path)) as conn:
        rows = conn.execute('SELECT selected FROM guild_content_game_preferences '
                            'WHERE guild_id=? AND game_id=? LIMIT 2', key).fetchall()
    if not rows:
        return False
    if len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] not in (0, 1):
        raise ValueError('Ambiguous or invalid stored preference')
    return bool(rows[0][0])


def list_selected(path, guild_id):
    """Read a bounded list; reject corrupt or unrecognized rows rather than hiding them."""
    if not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0:
        raise ValueError('Invalid guild')
    known = game_room_identity.known_ids()
    with closing(_connect(path)) as conn:
        rows = conn.execute('SELECT game_id,selected FROM guild_content_game_preferences '
                            'WHERE guild_id=? ORDER BY game_id LIMIT ?', (guild_id, len(known) + 1)).fetchall()
    if len(rows) > len(known):
        raise ValueError('Too many game preference records')
    selected = []
    seen = set()
    for game_id, flag in rows:
        if game_id not in known or game_id in seen or type(flag) is not int or flag not in (0, 1):
            raise ValueError('Ambiguous or invalid stored preference')
        seen.add(game_id)
        if flag == 1:
            selected.append(game_id)
    return selected


def configure(path, guild_id, game_id, selected):
    key = _key(guild_id, game_id)
    if not isinstance(selected, bool):
        raise TypeError('Selection must be boolean')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('INSERT INTO guild_content_game_preferences (guild_id,game_id,selected,updated_at) '
                         'VALUES (?,?,?,?) ON CONFLICT(guild_id,game_id) DO UPDATE SET '
                         'selected=excluded.selected,updated_at=excluded.updated_at',
                         (*key, int(selected), time.time()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def set_lfg_interest(path, guild_id, user_id, game_id, enabled):
    """Store only the caller's explicit per-guild, per-game opt-in."""
    _key(guild_id, game_id)
    if type(user_id) is not int or user_id <= 0 or type(enabled) is not bool:
        raise ValueError('Invalid LFG preference')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('INSERT INTO lfg_interests (guild_id,user_id,game_id,enabled,updated_at) VALUES (?,?,?,?,?) '
                         'ON CONFLICT(guild_id,user_id,game_id) DO UPDATE SET '
                         'enabled=excluded.enabled,updated_at=excluded.updated_at',
                         (guild_id, user_id, game_id, int(enabled), time.time()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def read_lfg_interest(path, guild_id, user_id, game_id):
    _key(guild_id, game_id)
    if type(user_id) is not int or user_id <= 0:
        raise ValueError('Invalid LFG user')
    with closing(_connect(path)) as conn:
        row = conn.execute('SELECT enabled FROM lfg_interests WHERE guild_id=? AND user_id=? AND game_id=?',
                           (guild_id, user_id, game_id)).fetchone()
    if row is None:
        return False
    if type(row[0]) is not int or row[0] not in (0, 1):
        raise ValueError('Invalid stored LFG preference')
    return bool(row[0])


def list_lfg_interested(path, guild_id, game_id, channel_id, limit=20):
    _key(guild_id, game_id)
    if type(channel_id) is not int or channel_id <= 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError('Invalid LFG limit')
    with closing(_connect(path)) as conn:
        rows = conn.execute('SELECT i.user_id FROM lfg_interests i WHERE i.guild_id=? AND i.game_id=? AND i.enabled=1 '
                            'AND NOT EXISTS (SELECT 1 FROM lfg_notification_receipts r '
                            'WHERE r.guild_id=i.guild_id AND r.user_id=i.user_id AND '
                            '(r.channel_id=? OR r.created_at>?)) ORDER BY i.user_id LIMIT ?',
                            (guild_id, game_id, channel_id, time.time() - 3600, limit)).fetchall()
    if any(type(row[0]) is not int or row[0] <= 0 for row in rows):
        raise ValueError('Invalid stored LFG user')
    return [row[0] for row in rows]


def claim_lfg_notification(path, guild_id, channel_id, user_id, game_id):
    """Claim before sending; interruption or ambiguity can never auto-resend."""
    _key(guild_id, game_id)
    if type(channel_id) is not int or channel_id <= 0 or type(user_id) is not int or user_id <= 0:
        raise ValueError('Invalid LFG identity')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            interested = conn.execute('SELECT enabled FROM lfg_interests WHERE guild_id=? AND user_id=? AND game_id=?',
                                      (guild_id, user_id, game_id)).fetchone()
            if interested is None or type(interested[0]) is not int or interested[0] != 1:
                conn.rollback()
                return False
            now = time.time()
            if conn.execute('SELECT 1 FROM lfg_notification_receipts WHERE guild_id=? AND user_id=? '
                            'AND created_at>? LIMIT 1', (guild_id, user_id, now - 3600)).fetchone():
                conn.rollback()
                return False
            if conn.execute('SELECT COUNT(*) FROM lfg_notification_receipts WHERE guild_id=? AND created_at>? '
                            'AND created_at<=?', (guild_id, now - 3600, now)).fetchone()[0] >= 40:
                conn.rollback()
                return False
            if conn.execute('SELECT 1 FROM game_room_cleanup_attempts WHERE guild_id=? AND channel_id=?',
                            (guild_id, channel_id)).fetchone():
                conn.rollback()
                return False
            row = conn.execute('SELECT game,locked,mode FROM game_rooms WHERE guild_id=? AND channel_id=?',
                               (guild_id, channel_id)).fetchone()
            if (row is None or game_room_identity.identify(row[0]) != game_id or row[1] != 0
                    or row[2] == 'solo'):
                conn.rollback()
                return False
            inserted = conn.execute('INSERT OR IGNORE INTO lfg_notification_receipts '
                                    '(guild_id,channel_id,user_id,game_id,created_at) VALUES (?,?,?,?,?)',
                                    (guild_id, channel_id, user_id, game_id, time.time())).rowcount
            conn.commit()
            return inserted == 1
        except BaseException:
            conn.rollback()
            raise
