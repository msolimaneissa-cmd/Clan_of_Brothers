"""Small maintenance and cache snapshots; no Discord I/O."""
from contextlib import closing

from db import xp


def purge_expired(path, cutoff_day):
    """Delete both expired tables and run SQLite optimization in one transaction."""
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('DELETE FROM welcome_greets WHERE day_key < ?', (cutoff_day,))
            conn.execute('DELETE FROM gift_daily WHERE day_key < ?', (cutoff_day,))
            conn.execute('PRAGMA optimize')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def table_count(db):
    return db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]


def smart_room_categories(db):
    return {row[0] for row in db.execute('SELECT category_id FROM smart_rooms')}


def game_room_channels(db):
    return {row[0] for row in db.execute('SELECT channel_id FROM game_rooms')}


def table_names_count(db):
    """Preserve the boot path's original enumeration of schema names."""
    return len(list(db.execute("SELECT name FROM sqlite_master WHERE type='table'")))
