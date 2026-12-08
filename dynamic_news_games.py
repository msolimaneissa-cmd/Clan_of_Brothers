"""Guild-scoped dynamic Steam news settings, no implicit schema or network."""
import os
import sqlite3
import time
import unicodedata
from contextlib import closing
from urllib.parse import quote

_MAX_GAMES = 25


def _key(guild_id, app_id):
    if type(guild_id) is not int or guild_id <= 0 or type(app_id) is not int or not 1 <= app_id <= 2**32 - 1:
        raise ValueError('Invalid guild or app ID')
    return guild_id, app_id


def _name(name):
    if not isinstance(name, str) or any(unicodedata.category(ch) in ('Cc', 'Cf') for ch in name):
        raise ValueError('Invalid game name')
    result = ' '.join(unicodedata.normalize('NFKC', name).split())
    if not 1 <= len(result) <= 80 or any(unicodedata.category(ch) in ('Cc', 'Cf') for ch in result):
        raise ValueError('Invalid game name')
    return result


def _connect(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('Existing database required')
    return sqlite3.connect('file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw',
                           uri=True, timeout=5, isolation_level=None)


def add(path, guild_id, app_id, name, channel_id):
    key = _key(guild_id, app_id)
    name = _name(name)
    if type(channel_id) is not int or channel_id <= 0:
        raise ValueError('Invalid channel')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            if conn.execute('SELECT COUNT(*) FROM guild_dynamic_news_games WHERE guild_id=?', (guild_id,)).fetchone()[0] >= _MAX_GAMES:
                raise ValueError('Too many games')
            conn.execute('INSERT INTO guild_dynamic_news_games '
                         '(guild_id,app_id,game_name,channel_id,enabled,updated_at) VALUES (?,?,?,?,0,?)',
                         (*key, name, channel_id, time.time()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def read(path, guild_id, app_id):
    key = _key(guild_id, app_id)
    with closing(_connect(path)) as conn:
        row = conn.execute('SELECT game_name,channel_id,enabled FROM guild_dynamic_news_games '
                           'WHERE guild_id=? AND app_id=?', key).fetchone()
    if row is None:
        return None
    name, channel, enabled = row
    if _name(name) != name or type(channel) is not int or channel <= 0 or type(enabled) is not int or enabled not in (0, 1):
        raise ValueError('Invalid stored game')
    return name, channel, bool(enabled)


def list_games(path, guild_id):
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError('Invalid guild')
    with closing(_connect(path)) as conn:
        rows = conn.execute('SELECT app_id,game_name,channel_id,enabled FROM guild_dynamic_news_games '
                            'WHERE guild_id=? ORDER BY app_id LIMIT ?', (guild_id, _MAX_GAMES + 1)).fetchall()
    if len(rows) > _MAX_GAMES:
        raise ValueError('Too many games')
    for app_id, name, channel, enabled in rows:
        _key(guild_id, app_id)
        if _name(name) != name or type(channel) is not int or channel <= 0 or type(enabled) is not int or enabled not in (0, 1):
            raise ValueError('Invalid stored game')
    return rows


def set_enabled(path, guild_id, app_id, enabled, expected_channel):
    key = _key(guild_id, app_id)
    if type(enabled) is not bool or type(expected_channel) is not int or expected_channel <= 0:
        raise ValueError('Invalid setting')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            changed = conn.execute('UPDATE guild_dynamic_news_games SET enabled=?,updated_at=? '
                                   'WHERE guild_id=? AND app_id=? AND channel_id=?',
                                   (int(enabled), time.time(), *key, expected_channel)).rowcount
            if changed != 1:
                raise ValueError('Game or channel changed')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def delete(path, guild_id, app_id, expected_channel):
    key = _key(guild_id, app_id)
    if type(expected_channel) is not int or expected_channel <= 0:
        raise ValueError('Invalid channel')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            changed = conn.execute('DELETE FROM guild_dynamic_news_games '
                                   'WHERE guild_id=? AND app_id=? AND channel_id=?', (*key, expected_channel)).rowcount
            if changed != 1:
                raise ValueError('Game or channel changed')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
