"""Atomic XP-backed feature operations; callers perform Discord effects later."""
import json
from contextlib import closing

from db import xp


def quest(path, guild_id, user_id, day, month, week):
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute('SELECT q1_done,q2_done,q3_done,bonus_claimed FROM daily_quests '
                               'WHERE guild_id=? AND user_id=? AND day_key=?',
                               (guild_id, user_id, day)).fetchone()
            if not row or not all(row[:3]):
                conn.rollback()
                return 'incomplete', 0, 0
            if row[3]:
                conn.rollback()
                return 'claimed', 0, 0
            old, new = xp.adjust_locked(conn, guild_id, user_id, 150, month, week)
            conn.execute('UPDATE daily_quests SET bonus_claimed=1 WHERE guild_id=? AND user_id=? AND day_key=?',
                         (guild_id, user_id, day))
            conn.commit()
            return 'ok', old, new
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def purchase(path, guild_id, user_id, kind, value, price, month, week):
    if kind not in ('title', 'shield', 'frame') or type(price) is not int or price < 0:
        raise ValueError('Invalid purchase')
    if not isinstance(value, str):
        raise TypeError('Invalid cosmetic')
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('INSERT OR IGNORE INTO user_cosmetics (guild_id,user_id) VALUES (?,?)',
                         (guild_id, user_id))
            row = conn.execute('SELECT streak_shield,owned_frames FROM user_cosmetics '
                               'WHERE guild_id=? AND user_id=?', (guild_id, user_id)).fetchone()
            owned = json.loads(row[1])
            if not isinstance(owned, list) or any(not isinstance(k, str) for k in owned):
                raise ValueError('Invalid owned frames')
            debit = 0 if kind == 'frame' and value in owned else price
            if debit:
                xp.adjust_locked(conn, guild_id, user_id, -debit, month, week)
            if kind == 'title':
                conn.execute('UPDATE user_cosmetics SET custom_title=? WHERE guild_id=? AND user_id=?',
                             (value, guild_id, user_id))
            elif kind == 'shield':
                conn.execute('UPDATE user_cosmetics SET streak_shield=streak_shield+1 WHERE guild_id=? AND user_id=?',
                             (guild_id, user_id))
            else:
                if value not in owned:
                    owned.append(value)
                conn.execute('UPDATE user_cosmetics SET frame_style=?,owned_frames=? WHERE guild_id=? AND user_id=?',
                             (value, json.dumps(owned), guild_id, user_id))
            conn.commit()
            return row[0] + 1 if kind == 'shield' else None
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def welcome(path, guild_id, message_id, user_id, day, timestamp, cap, amount, month, week):
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            exists = conn.execute('SELECT 1 FROM welcome_greets WHERE guild_id=? AND msg_id=? AND greeter_id=?',
                                  (guild_id, message_id, user_id)).fetchone()
            if exists:
                conn.rollback()
                return 'duplicate', 0, 0, 0, 0
            count = conn.execute('SELECT COUNT(*) FROM welcome_greets WHERE guild_id=? AND greeter_id=? AND day_key=?',
                                 (guild_id, user_id, day)).fetchone()[0]
            conn.execute('INSERT INTO welcome_greets (guild_id,msg_id,greeter_id,day_key,created_at) VALUES (?,?,?,?,?)',
                         (guild_id, message_id, user_id, day, timestamp))
            old, new = (xp.adjust_locked(conn, guild_id, user_id, amount, month, week)
                        if count < cap else (0, 0))
            total = conn.execute('SELECT COUNT(*) FROM welcome_greets WHERE guild_id=? AND msg_id=?',
                                 (guild_id, message_id)).fetchone()[0]
            conn.commit()
            return ('awarded' if count < cap else 'capped'), count, total, old, new
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
