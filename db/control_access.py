"""Trusted founder role lookup; no implicit database creation."""
import os
import sqlite3
from contextlib import closing
from urllib.parse import quote


def founder_role_id(path, guild_id, founder_name):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('Explicit database path required')
    if type(guild_id) is not int or guild_id <= 0 or not isinstance(founder_name, str):
        raise ValueError('Invalid role lookup')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as conn:
        rows = conn.execute('SELECT role_id FROM trusted_staff_roles WHERE guild_id=? AND role_name=? LIMIT 2',
                            (guild_id, founder_name)).fetchall()
    if len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] <= 0:
        return None
    return rows[0][0]
