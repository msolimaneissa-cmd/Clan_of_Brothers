"""Read-only ticket context, scoped to one guild and member."""
import os
import sqlite3
from contextlib import closing
from urllib.parse import quote


def read(path, guild_id, user_id):
    if (not isinstance(path, str) or not path or path == ':memory:'
            or type(guild_id) is not int or guild_id <= 0
            or type(user_id) is not int or user_id <= 0):
        raise ValueError('Invalid ticket summary query')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as conn:
        conn.execute('BEGIN')
        xp = conn.execute('SELECT xp FROM xp WHERE guild_id=? AND user_id=?',
                          (guild_id, user_id)).fetchone()
        warnings = conn.execute('SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?',
                                (guild_id, user_id)).fetchone()[0]
        streamer = conn.execute('SELECT 1 FROM streamers WHERE guild_id=? AND user_id=?',
                                (guild_id, user_id)).fetchone() is not None
    balance = xp[0] if xp else 0
    if type(balance) is not int or balance < 0 or type(warnings) is not int or warnings < 0:
        raise ValueError('Invalid ticket summary data')
    return balance, warnings, streamer
