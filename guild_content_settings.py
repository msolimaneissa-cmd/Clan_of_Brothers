"""Draft per-guild content settings; contains no Discord commands or network.

Callers are responsible for checking staff permissions and verifying that the
channel belongs to the guild. Publishing requires explicit authorization and destination verification.
"""
import os
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote

_ALLOWED_SOURCES = frozenset({'gamerpower', 'epic-free', 'steam-free', 'gog-free', 'steamnews-cs2', 'steamnews-pubg-battlegrounds',
                              'steamnews-apex-legends', 'steamnews-overwatch-2',
                              'steamnews-call-of-duty', 'steamnews-gta-v'})


def can_send_embeds(guild, channel):
    """Best-effort cached permissions, not a guarantee of a future send."""
    try:
        if (guild is None or channel is None or guild.me is None
                or channel.guild.id != guild.id or guild.get_channel(channel.id) is not channel):
            return False
        permissions = channel.permissions_for(guild.me)
        return bool(permissions.view_channel and permissions.send_messages and permissions.embed_links)
    except (AttributeError, TypeError, ValueError):
        return False


def _validate(guild_id, source, channel_id=None):
    if (not isinstance(guild_id, int) or isinstance(guild_id, bool) or guild_id <= 0
            or not isinstance(source, str) or source not in _ALLOWED_SOURCES
            or (channel_id is not None and (not isinstance(channel_id, int)
                or isinstance(channel_id, bool) or channel_id <= 0))):
        raise ValueError('Invalid content settings')


def _connect(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw'
    return sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)


def read(path, guild_id, source):
    _validate(guild_id, source)
    with closing(_connect(path)) as conn:
        rows = conn.execute('SELECT channel_id, enabled FROM guild_content_settings '
                            'WHERE guild_id=? AND source=? LIMIT 2', (guild_id, source)).fetchall()
    if not rows:
        return None, 0
    if len(rows) != 1:
        raise ValueError('Ambiguous content settings')
    channel_id, enabled = rows[0]
    _validate(guild_id, source, channel_id)
    if type(enabled) is not int or enabled not in (0, 1):
        raise ValueError('Invalid stored publishing flag')
    return channel_id, enabled


def configure_disabled(path, guild_id, source, channel_id):
    """Set a destination and force disabled; never performs Discord operations."""
    _validate(guild_id, source, channel_id)
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute(
                'INSERT INTO guild_content_settings (guild_id, source, channel_id, enabled, updated_at) '
                'VALUES (?, ?, ?, 0, ?) ON CONFLICT(guild_id, source) DO UPDATE SET '
                'channel_id=excluded.channel_id, enabled=0, updated_at=excluded.updated_at',
                (guild_id, source, channel_id, time.time()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def set_enabled(path, guild_id, source, expected_channel_id, enabled):
    """Toggle a previously configured destination using a conditional transaction."""
    _validate(guild_id, source, expected_channel_id)
    if expected_channel_id is None or not isinstance(enabled, bool):
        raise ValueError('A reviewed destination and boolean state are required')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            changed = conn.execute(
                'UPDATE guild_content_settings SET enabled=?, updated_at=? '
                'WHERE guild_id=? AND source=? AND channel_id=?',
                (int(enabled), time.time(), guild_id, source, expected_channel_id)).rowcount
            if changed != 1:
                raise ValueError('Destination changed or unavailable')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def configure_disabled_if_unchanged(path, guild_id, source, channel_id, expected):
    """Change destination only if the reviewed source setting is unchanged."""
    _validate(guild_id, source, channel_id)
    if channel_id is None or not isinstance(expected, tuple) or len(expected) != 2:
        raise ValueError('Invalid destination or snapshot')
    old_channel, old_enabled = expected
    _validate(guild_id, source, old_channel)
    if type(old_enabled) is not int or old_enabled not in (0, 1):
        raise ValueError('Invalid previous state')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            rows = conn.execute('SELECT channel_id,enabled FROM guild_content_settings '
                                'WHERE guild_id=? AND source=? LIMIT 2', (guild_id, source)).fetchall()
            if len(rows) > 1 or (rows[0] if rows else (None, 0)) != expected:
                raise ValueError('Settings changed since confirmation')
            conn.execute('INSERT INTO guild_content_settings (guild_id,source,channel_id,enabled,updated_at) '
                         'VALUES (?,?,?,0,?) ON CONFLICT(guild_id,source) DO UPDATE SET '
                         'channel_id=excluded.channel_id,enabled=0,updated_at=excluded.updated_at',
                         (guild_id, source, channel_id, time.time()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
