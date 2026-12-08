"""Read-only, bounded MVP review; never releases an ambiguous send."""
import os
import sqlite3
from contextlib import closing
from urllib.parse import quote


def pending_cases(path, guild_id, limit=20):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('Explicit existing database path required')
    if type(guild_id) is not int or guild_id <= 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError('Invalid review request')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        rows = conn.execute(
            "SELECT period_kind,period_key,status,announcement_channel_id,send_attempted_at,lease_until "
            "FROM mvp_period_runs WHERE guild_id=? AND "
            "(status='sending' OR (status='pending' AND send_attempted_at IS NOT NULL)) "
            "ORDER BY created_at,period_kind,period_key LIMIT ?", (guild_id, limit + 1)).fetchall()
    return rows[:limit], len(rows) > limit
