"""Streamer record lookups on the caller's existing connection."""


def is_registered(conn, guild_id, user_id):
    return conn.execute('SELECT 1 FROM streamers WHERE guild_id=? AND user_id=?',
                        (guild_id, user_id)).fetchone() is not None


def channel_owner(conn, guild_id, channel_id):
    row = conn.execute('SELECT user_id FROM streamer_channels '
                       'WHERE guild_id=? AND channel_id=? AND active=1 LIMIT 1',
                       (guild_id, channel_id)).fetchone()
    if row:
        return int(row[0])
    row = conn.execute('SELECT user_id FROM streamers WHERE guild_id=? '
                       'AND (ch_live=? OR ch_yt=? OR ch_fans=?)',
                       (guild_id, channel_id, channel_id, channel_id)).fetchone()
    return int(row[0]) if row else None


def dashboard_record(conn, guild_id, user_id):
    return conn.execute('SELECT platforms, category_id, followers_role_id, theme_key '
                        'FROM streamers WHERE guild_id=? AND user_id=?',
                        (guild_id, user_id)).fetchone()
