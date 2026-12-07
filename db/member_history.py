"""Transactional member history and invite departure accounting.

No Discord I/O or schema initialization. Join events have no durable event ID,
so each invocation retains the legacy behavior of incrementing the join count.
"""
from contextlib import closing

from db import xp


def record_join(path, guild_id, user_id, timestamp):
    """Record a join and return whether this member had previously joined or left."""
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute('SELECT join_count,last_left_at FROM member_history '
                               'WHERE guild_id=? AND user_id=?', (guild_id, user_id)).fetchone()
            returning = bool(row and (row[0] >= 1 or row[1] > 0))
            if row:
                conn.execute('UPDATE member_history SET join_count=join_count+1 WHERE guild_id=? AND user_id=?',
                             (guild_id, user_id))
            else:
                conn.execute('INSERT INTO member_history (guild_id,user_id,first_joined_at,join_count,last_left_at) '
                             'VALUES (?,?,?,1,0)', (guild_id, user_id, timestamp))
            conn.commit()
            return returning
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def record_departure(path, guild_id, user_id, joined_at, timestamp):
    """Record a departure and mark an active invite left once in one transaction."""
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('INSERT INTO member_history (guild_id,user_id,first_joined_at,join_count,last_left_at) '
                         'VALUES (?,?,?,1,?) ON CONFLICT(guild_id,user_id) '
                         'DO UPDATE SET last_left_at=excluded.last_left_at',
                         (guild_id, user_id, joined_at, timestamp))
            invite = conn.execute('SELECT inviter_id,is_left,is_fake FROM invite_members '
                                  'WHERE guild_id=? AND member_id=?', (guild_id, user_id)).fetchone()
            if invite and not invite[1]:
                inviter, _, fake = invite
                conn.execute('UPDATE invite_members SET is_left=1 WHERE guild_id=? AND member_id=?',
                             (guild_id, user_id))
                if not fake:
                    conn.execute('UPDATE personal_invites SET left_joins=left_joins+1, '
                                 'real_joins=MAX(real_joins-1,0),updated_at=? WHERE guild_id=? AND user_id=?',
                                 (timestamp, guild_id, inviter))
                else:
                    conn.execute('UPDATE personal_invites SET left_joins=left_joins+1,updated_at=? '
                                 'WHERE guild_id=? AND user_id=?', (timestamp, guild_id, inviter))
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
