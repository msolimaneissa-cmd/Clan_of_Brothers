"""Read-only streamer hub references; Discord cache validation remains in callers."""


def tracked_ids(db, guild_id):
    channels = db.execute('SELECT channel_id FROM streamer_channels WHERE guild_id=?', (guild_id,)).fetchall()
    legacy = db.execute('SELECT ch_live,ch_yt,ch_fans FROM streamers WHERE guild_id=?', (guild_id,)).fetchall()
    ids = {int(row[0]) for row in channels if row[0]}
    for row in legacy:
        ids.update(int(channel_id) for channel_id in row if channel_id)
    return ids


def categories(db, guild_id, *, ordered=False):
    sql = 'SELECT user_id,category_id FROM streamers WHERE guild_id=?'
    if ordered:
        sql += ' ORDER BY user_id'
    return db.execute(sql, (guild_id,)).fetchall()


def creator(db, guild_id, user_id):
    return db.execute('SELECT platforms,category_id,ch_live,ch_yt,ch_fans FROM streamers '
                      'WHERE guild_id=? AND user_id=?', (guild_id, user_id)).fetchone()


def mappings(db, guild_id, user_id):
    return db.execute('SELECT platform,kind,channel_id,active FROM streamer_channels '
                      'WHERE guild_id=? AND user_id=?', (guild_id, user_id)).fetchall()


def category_owned_by_other(db, category_id, guild_id, user_id):
    return db.execute('SELECT 1 FROM streamers WHERE category_id=? AND (guild_id<>? OR user_id<>?) LIMIT 1',
                      (category_id, guild_id, user_id)).fetchone() is not None


def channel_mapping_owned_by_other(db, channel_id, guild_id, user_id, platform, kind):
    return db.execute('SELECT 1 FROM streamer_channels WHERE channel_id=? '
                      'AND (guild_id<>? OR user_id<>? OR platform<>? OR kind<>?) LIMIT 1',
                      (channel_id, guild_id, user_id, platform, kind)).fetchone() is not None


def legacy_channel_owned_by_other(db, channel_id, guild_id, user_id):
    return db.execute('SELECT 1 FROM streamers WHERE (guild_id<>? OR user_id<>?) '
                      'AND (ch_live=? OR ch_yt=? OR ch_fans=?) LIMIT 1',
                      (guild_id, user_id, channel_id, channel_id, channel_id)).fetchone() is not None


def category_shared(db, guild_id, category_id, user_id):
    return db.execute('SELECT 1 FROM streamers WHERE guild_id=? AND category_id=? AND user_id!=? LIMIT 1',
                      (guild_id, category_id, user_id)).fetchone() is not None


def creator_ids(db, guild_id):
    return db.execute('SELECT user_id FROM streamers WHERE guild_id=? ORDER BY user_id', (guild_id,)).fetchall()


def guild_channels(db, guild_id):
    return db.execute('SELECT user_id,platform,kind,channel_id FROM streamer_channels WHERE guild_id=?',
                      (guild_id,)).fetchall()


def active_count(db, guild_id):
    return db.execute('SELECT COUNT(*) FROM streamer_channels WHERE guild_id=? AND active=1',
                      (guild_id,)).fetchone()[0]


def creator_legacy(db, guild_id, user_id):
    return db.execute('SELECT followers_role_id,ch_live,ch_yt,ch_fans FROM streamers WHERE guild_id=? AND user_id=?',
                      (guild_id, user_id)).fetchone()


def creator_channels(db, guild_id, user_id, *, active_only=False):
    sql = 'SELECT platform,kind,channel_id FROM streamer_channels WHERE guild_id=? AND user_id=?'
    if active_only:
        sql += ' AND active=1 ORDER BY platform,kind'
    return db.execute(sql, (guild_id, user_id)).fetchall()


def all_creators(db):
    return db.execute('SELECT guild_id,user_id FROM streamers').fetchall()


def removal_snapshot(db, guild_id, user_id):
    """Capture relevant state; cache and Discord resources are not verified."""
    streamer = db.execute('SELECT * FROM streamers WHERE guild_id=? AND user_id=?', (guild_id, user_id)).fetchone()
    channels = db.execute('SELECT * FROM streamer_channels WHERE guild_id=? AND user_id=? ORDER BY platform,kind',
                          (guild_id, user_id)).fetchall()
    states = db.execute('SELECT * FROM streamer_platform_state WHERE guild_id=? AND user_id=? ORDER BY platform',
                        (guild_id, user_id)).fetchall()
    return streamer, tuple(channels), tuple(states)


def remove_if_unchanged(path, guild_id, user_id, expected):
    """Delete the three related records atomically, only if the snapshot still matches.

    The snapshot check doesn't lock Discord or stop a later legacy upsert; the
    caller must report conflicts and partial external effects for manual review.
    """
    from contextlib import closing

    from db import xp

    if not isinstance(expected, tuple) or len(expected) != 3 or expected[0] is None:
        raise ValueError('Invalid streamer snapshot')
    with closing(xp.connect(path)) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            if removal_snapshot(db, guild_id, user_id) != expected:
                db.rollback()
                return False
            db.execute('DELETE FROM streamer_channels WHERE guild_id=? AND user_id=?', (guild_id, user_id))
            db.execute('DELETE FROM streamer_platform_state WHERE guild_id=? AND user_id=?', (guild_id, user_id))
            db.execute('DELETE FROM streamers WHERE guild_id=? AND user_id=?', (guild_id, user_id))
            db.commit()
            return True
        except BaseException:
            db.rollback()
            raise
