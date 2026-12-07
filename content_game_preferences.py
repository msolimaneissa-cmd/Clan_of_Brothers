"""Draft per-guild game selections; no network, schema creation or publishing.

Selections can optionally limit a manual news preview, not scheduled tasks. Only stable IDs explicitly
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
