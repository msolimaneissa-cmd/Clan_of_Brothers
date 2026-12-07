"""Draft per-guild game selections; no network, schema creation or publishing.

These selections are not connected to any task. Only stable IDs explicitly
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
        row = conn.execute('SELECT selected FROM guild_content_game_preferences '
                           'WHERE guild_id=? AND game_id=?', key).fetchone()
    if row is None:
        return False
    if row[0] not in (0, 1):
        raise ValueError('Invalid stored preference')
    return bool(row[0])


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
