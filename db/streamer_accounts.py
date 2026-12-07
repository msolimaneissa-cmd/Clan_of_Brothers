"""Transactional streamer platform account edits; no Discord I/O or schema creation."""
import json
from contextlib import closing

from db import xp


def merge_platforms(path, guild_id, user_id, found):
    """Merge current platform handles and reset YouTube cursors only when changed."""
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute('SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?',
                               (guild_id, user_id)).fetchone()
            merged = json.loads(row[0] or '{}') if row else {}
            yt_changed = 'youtube' in found and merged.get('youtube') != found['youtube']
            merged.update(found)
            conn.execute('INSERT INTO streamers (guild_id,user_id,platforms) VALUES (?,?,?) '
                         'ON CONFLICT(guild_id,user_id) DO UPDATE SET platforms=excluded.platforms',
                         (guild_id, user_id, json.dumps(merged, ensure_ascii=False)))
            if yt_changed:
                conn.execute('UPDATE streamers SET last_video_id=NULL WHERE guild_id=? AND user_id=?',
                             (guild_id, user_id))
                conn.execute("UPDATE streamer_platform_state SET last_video_id=NULL "
                             "WHERE guild_id=? AND user_id=? AND platform='youtube'", (guild_id, user_id))
            conn.commit()
            return merged
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def disconnect(path, guild_id, user_id, platform, platform_order):
    """Disconnect one/all platforms and refresh the legacy aggregate in one transaction.

    Returns a status, the old handle and the keys whose in-memory polling state
    the caller should clear after commit. Repeated requests do not reapply edits.
    """
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute('SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?',
                               (guild_id, user_id)).fetchone()
            if not row:
                conn.rollback()
                return 'missing', None, []
            platforms = json.loads(row[0] or '{}')
            if not platforms:
                conn.rollback()
                return 'empty', None, []
            old_handle = platforms.get(platform)
            if platform != 'all' and platform not in platforms:
                conn.rollback()
                return 'not_linked', None, []
            selected = list(platforms) if platform == 'all' else [platform]
            for key in selected:
                if key != 'all':
                    conn.execute('UPDATE streamer_platform_state SET is_live=0,auto_live=0,live_until=0 '
                                 'WHERE guild_id=? AND user_id=? AND platform=?', (guild_id, user_id, key))
                platforms.pop(key, None)
            conn.execute('UPDATE streamers SET platforms=? WHERE guild_id=? AND user_id=?',
                         (json.dumps(platforms, ensure_ascii=False), guild_id, user_id))
            if platform == 'all':
                conn.execute('UPDATE streamer_platform_state SET is_live=0,auto_live=0,live_until=0 '
                             'WHERE guild_id=? AND user_id=?', (guild_id, user_id))
            refresh_live_summary_locked(conn, guild_id, user_id, platform_order)
            conn.commit()
            return 'ok', old_handle, selected
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def active_channels(path, guild_id, user_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute('SELECT platform,kind,channel_id FROM streamer_channels '
                            'WHERE guild_id=? AND user_id=? AND active=1 ORDER BY platform,kind',
                            (guild_id, user_id)).fetchall()


def refresh_live_summary_locked(conn, guild_id, user_id, platform_order):
    """Update the legacy aggregate inside the caller's write transaction."""
    if not conn.in_transaction:
        raise RuntimeError('A write transaction is required')
    states = conn.execute('SELECT platform,is_live,auto_live,live_until,last_video_id '
                          'FROM streamer_platform_state WHERE guild_id=? AND user_id=?',
                          (guild_id, user_id)).fetchall()
    live = [state for state in states if state[1]]
    order = {key: index for index, key in enumerate(platform_order)}
    live.sort(key=lambda state: order.get(state[0], 999))
    youtube = next((state for state in states if state[0] == 'youtube'), None)
    conn.execute('UPDATE streamers SET is_live=?,auto_live=?,live_platform=?,live_until=?,last_video_id=? '
                 'WHERE guild_id=? AND user_id=?',
                 (int(bool(live)), int(any(state[2] for state in live)), live[0][0] if live else None,
                  max((float(state[3] or 0) for state in live), default=0.0),
                  youtube[4] if youtube else None, guild_id, user_id))
