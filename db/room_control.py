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
