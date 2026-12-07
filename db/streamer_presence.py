"""Compare-and-set the recorded outcome of a presence-triggered stream notice.

The external announcement is not transactional with this database operation.
No schema initialization or Discord I/O occurs in this module.
"""
import json
from contextlib import closing

from db import streamer_accounts, xp


def _snapshot_locked(conn, guild_id, user_id, platform):
    account = conn.execute('SELECT followers_role_id,platforms FROM streamers WHERE guild_id=? AND user_id=?',
                           (guild_id, user_id)).fetchone()
    channel = conn.execute("SELECT channel_id FROM streamer_channels WHERE guild_id=? AND user_id=? "
                           "AND platform=? AND kind='live' AND active=1", (guild_id, user_id, platform)).fetchone()
    state = conn.execute('SELECT is_live,auto_live,live_until,last_video_id FROM streamer_platform_state '
                         'WHERE guild_id=? AND user_id=? AND platform=?', (guild_id, user_id, platform)).fetchone()
    if account is None or channel is None or (state is not None and state[0]):
        return None
    try:
        platforms = json.loads(account[1] or '{}')
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(platforms, dict) or not platforms.get(platform):
        return None
    return account, channel, state


def snapshot(path, guild_id, user_id, platform):
    """Read a consistent pending notice snapshot, without authorizing a send."""
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN')
        try:
            result = _snapshot_locked(conn, guild_id, user_id, platform)
            conn.commit()
            return result
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def record_sent(path, guild_id, user_id, platform, expected, until, platform_order):
    """Record an acknowledged send only if its exact account/channel/state still match."""
    if expected is None:
        raise ValueError('A snapshot is required')
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            if _snapshot_locked(conn, guild_id, user_id, platform) != expected:
                conn.rollback()
                return False
            conn.execute('INSERT INTO streamer_platform_state '
                         '(guild_id,user_id,platform,is_live,auto_live,live_until) VALUES (?,?,?,1,1,?) '
                         'ON CONFLICT(guild_id,user_id,platform) DO UPDATE SET '
                         'is_live=1,auto_live=1,live_until=excluded.live_until', (guild_id, user_id, platform, until))
            streamer_accounts.refresh_live_summary_locked(conn, guild_id, user_id, platform_order)
            conn.commit()
            return True
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
