"""Bounded, consistent SQLite snapshot for the quick-level card."""
from contextlib import closing

from db import xp


def quick_level(path, guild_id, user_id):
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN')
        try:
            row = conn.execute('SELECT xp FROM xp WHERE guild_id=? AND user_id=?',
                               (guild_id, user_id)).fetchone()
            balance = int(row[0]) if row else 0
            rank = conn.execute('SELECT COUNT(*) FROM xp WHERE guild_id=? AND xp>?',
                                (guild_id, balance)).fetchone()[0] + 1
            row = conn.execute('SELECT streak FROM daily_streak WHERE guild_id=? AND user_id=?',
                               (guild_id, user_id)).fetchone()
            streak = int(row[0]) if row else 0
            conn.commit()
            return balance, rank, streak
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
