"""MVP candidate and run storage, without Discord or schema initialization."""
from contextlib import closing

from db import xp


def candidates(db, guild_id, period_kind, period_key, fallback_month):
    """Preserve legacy ranking fallback (fallback only when no rows exist)."""
    if period_kind == 'weekly':
        rows = db.execute('SELECT user_id,xp FROM xp_week WHERE guild_id=? AND week=? '
                          'ORDER BY xp DESC LIMIT 15', (guild_id, period_key)).fetchall()
        if not rows:
            rows = db.execute('SELECT user_id,xp FROM xp_month WHERE guild_id=? AND month=? '
                              'ORDER BY xp DESC LIMIT 15', (guild_id, fallback_month())).fetchall()
    else:
        rows = db.execute('SELECT user_id,xp FROM xp_month WHERE guild_id=? AND month=? '
                          'ORDER BY xp DESC LIMIT 15', (guild_id, period_key)).fetchall()
    if not rows:
        rows = db.execute('SELECT user_id,xp FROM xp WHERE guild_id=? ORDER BY xp DESC LIMIT 15',
                          (guild_id,)).fetchall()
    return rows


def load(db, guild_id, period_kind, period_key):
    return db.execute('SELECT winner_id,points,status,announcement_channel_id,message_id,send_attempted_at, '
                      'lease_until,reward_applied,legacy_reward_unknown,channel_resolution_required '
                      'FROM mvp_period_runs WHERE guild_id=? AND period_kind=? AND period_key=?',
                      (guild_id, period_kind, period_key)).fetchone()


def create(path, guild_id, period_kind, period_key, winner_id, points, channel_id, now):
    """Serialize first-writer-wins creation, never overwrite an existing run."""
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('INSERT OR IGNORE INTO mvp_period_runs '
                         '(guild_id,period_kind,period_key,winner_id,points,announcement_channel_id,status,created_at,updated_at) '
                         "VALUES (?,?,?,?,?,?,'pending',?,?)",
                         (guild_id, period_kind, period_key, winner_id, points, channel_id, now, now))
            row = load(conn, guild_id, period_kind, period_key)
            conn.commit()
            return row
        except BaseException:
            conn.rollback()
            raise


def unfinished(db, guild_id):
    return db.execute("SELECT period_kind,period_key FROM mvp_period_runs "
                      "WHERE guild_id=? AND status IN ('pending','sending','sent') ORDER BY created_at",
                      (guild_id,)).fetchall()
