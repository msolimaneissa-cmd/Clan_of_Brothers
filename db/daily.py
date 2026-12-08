"""Atomic daily XP claim; no Discord calls or schema creation."""
from contextlib import closing
from datetime import date, timedelta

from db import xp


def claim(path, guild_id, user_id, today, base, step, maximum, interaction_id):
    """Claim once per date; XP, streak and optional shield commit together.

    Return (status, streak, reward, shield_used, old_xp, new_xp). Discord
    notifications and role grants are separate effects, after the commit.
    """
    if (type(today) is not date or any(type(n) is not int for n in (base, step, maximum))
            or base <= 0 or step < 0 or maximum < base):
        raise ValueError('Invalid daily parameters')
    day = today.isoformat()
    yesterday = (today - timedelta(days=1)).isoformat()
    two_days_ago = (today - timedelta(days=2)).isoformat()
    month = today.strftime('%Y-%m')
    week = today.strftime('%G-W%V')
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            xp.check_epoch_locked(conn, guild_id, interaction_id)
            row = conn.execute('SELECT last_claim,streak,total FROM daily_streak '
                               'WHERE guild_id=? AND user_id=?', (guild_id, user_id)).fetchone()
            if row is not None:
                if (not isinstance(row[0], str) or type(row[1]) is not int or row[1] < 0
                        or type(row[2]) is not int or row[2] < 0):
                    raise ValueError('Invalid daily streak')
                if row[0] > day:
                    raise ValueError('Daily streak date is in the future')
                if row[0] == day:
                    conn.commit()
                    return 'already', row[1], 0, False, 0, 0
            streak, shield = 1, False
            if row and row[0] == yesterday:
                streak = row[1] + 1
            elif row and row[0] == two_days_ago and row[1] > 0:
                changed = conn.execute('UPDATE user_cosmetics SET streak_shield=streak_shield-1 '
                                       'WHERE guild_id=? AND user_id=? AND streak_shield>0',
                                       (guild_id, user_id)).rowcount
                if changed:
                    streak, shield = row[1] + 1, True
            reward = min(base + (streak - 1) * step, maximum)
            old, new = xp.adjust_locked(conn, guild_id, user_id, reward, month, week)
            conn.execute('INSERT INTO daily_streak (guild_id,user_id,last_claim,streak,total) VALUES (?,?,?,?,?) '
                         'ON CONFLICT(guild_id,user_id) DO UPDATE SET last_claim=excluded.last_claim, '
                         'streak=excluded.streak,total=excluded.total',
                         (guild_id, user_id, day, streak, (row[2] if row else 0) + reward))
            conn.commit()
            return 'claimed', streak, reward, shield, old, new
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def read_streak(db, guild_id, user_id):
    """Read the current streak from a caller-owned connection."""
    return db.execute('SELECT streak FROM daily_streak WHERE guild_id=? AND user_id=?',
                      (guild_id, user_id)).fetchone()
