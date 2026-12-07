"""SQLite access for streamer dashboard and follower-role registration.

No implicit schema setup and no Discord/network operations.
"""
from contextlib import closing

from db import xp


def platform_row(path, guild_id, user_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute('SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?',
                            (guild_id, user_id)).fetchone()


def theme_row(path, guild_id, user_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute('SELECT theme_key FROM streamers WHERE guild_id=? AND user_id=?',
                            (guild_id, user_id)).fetchone()


def follower_role_row(path, guild_id, user_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute('SELECT followers_role_id FROM streamers WHERE guild_id=? AND user_id=?',
                            (guild_id, user_id)).fetchone()


def set_theme(path, guild_id, user_id, theme_key):
    """Change an existing account's theme; do not resurrect a removed account."""
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            changed = conn.execute('UPDATE streamers SET theme_key=? WHERE guild_id=? AND user_id=?',
                                   (theme_key, guild_id, user_id)).rowcount
            conn.commit()
            return changed == 1
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def register_role(path, guild_id, user_id, expected, role_id):
    """Store a role only if the old account/role still matches the preflight snapshot."""
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            current = conn.execute('SELECT followers_role_id FROM streamers WHERE guild_id=? AND user_id=?',
                                   (guild_id, user_id)).fetchone()
            if current == (role_id,):
                conn.rollback()
                return True
            if current != expected:
                conn.rollback()
                return False
            conn.execute('INSERT INTO streamers(guild_id,user_id,followers_role_id,live_until) VALUES(?,?,?,0) '
                         'ON CONFLICT(guild_id,user_id) DO UPDATE SET followers_role_id=excluded.followers_role_id',
                         (guild_id, user_id, role_id))
            conn.commit()
            return True
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
