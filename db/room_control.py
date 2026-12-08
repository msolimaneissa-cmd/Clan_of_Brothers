"""Single-field, guild-scoped room setting changes; no Discord operations."""
import os
import sqlite3
from contextlib import closing
from urllib.parse import quote


def _check(guild_id, channel_id):
    if type(guild_id) is not int or guild_id <= 0 or type(channel_id) is not int or channel_id <= 0:
        raise ValueError('Invalid room identity')


def _connect(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('Existing database required')
    return sqlite3.connect('file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw',
                           uri=True, timeout=5, isolation_level=None)


def read_pin(path, guild_id, channel_id):
    _check(guild_id, channel_id)
    with closing(_connect(path)) as conn:
        row = conn.execute('SELECT owner_id,created_at,name_pinned FROM game_rooms WHERE guild_id=? AND channel_id=?',
                           (guild_id, channel_id)).fetchone()
    if row is None:
        return None
    if (type(row[0]) is not int or row[0] <= 0 or not isinstance(row[1], (float, int))
            or type(row[2]) is not int or row[2] not in (0, 1)):
        raise ValueError('Invalid room record')
    return row


def set_pin(path, guild_id, channel_id, expected, pinned):
    _check(guild_id, channel_id)
    if not isinstance(expected, tuple) or len(expected) != 3 or type(pinned) is not bool:
        raise ValueError('Invalid room snapshot')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            changed = conn.execute('UPDATE game_rooms SET name_pinned=? '
                                   'WHERE guild_id=? AND channel_id=? AND owner_id=? AND created_at=? AND name_pinned=?',
                                   (int(pinned), guild_id, channel_id, *expected)).rowcount
            if changed != 1:
                raise ValueError('Room changed since preview')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def read_controls(path, guild_id, channel_id):
    """Read all inputs that affect the requested room permissions and limit."""
    import json

    _check(guild_id, channel_id)
    with closing(_connect(path)) as conn:
        row = conn.execute('SELECT owner_id,created_at,mode,locked,limit_n,permitted_ids,blocked_ids '
                           'FROM game_rooms WHERE guild_id=? AND channel_id=?',
                           (guild_id, channel_id)).fetchone()
    if row is None:
        return None
    owner, created, mode, locked, limit, permitted, blocked = row
    if (type(owner) is not int or owner <= 0 or not isinstance(created, (float, int))
            or mode not in ('solo', 'duo', 'squad', 'general') or type(locked) is not int
            or locked not in (0, 1) or type(limit) is not int or not 0 <= limit <= 99):
        raise ValueError('Invalid room record')
    for raw in (permitted, blocked):
        if not isinstance(raw, str) or len(raw) > 32768:
            raise ValueError('Invalid room member list')
        try:
            values = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise ValueError('Invalid room member list') from exc
        if (not isinstance(values, list) or len(values) > 500
                or any(type(value) is not int or value <= 0 for value in values)):
            raise ValueError('Invalid room member list')
    return row


def set_controls(path, guild_id, channel_id, expected, locked, limit):
    _check(guild_id, channel_id)
    if (not isinstance(expected, tuple) or len(expected) != 7 or type(locked) is not bool
            or type(limit) is not int or not 0 <= limit <= 99
            or (expected[2] == 'solo' and (not locked or limit != 1))):
        raise ValueError('Invalid room control')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            changed = conn.execute('UPDATE game_rooms SET locked=?,limit_n=? WHERE guild_id=? AND channel_id=? '
                                   'AND owner_id=? AND created_at=? AND mode=? AND locked=? AND limit_n=? '
                                   'AND permitted_ids=? AND blocked_ids=?',
                                   (int(locked), limit, guild_id, channel_id, *expected)).rowcount
            if changed != 1:
                raise ValueError('Room changed since preview')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
