"""Atomic, idempotent XP gifts. No Discord or network access."""
import os
import sqlite3
from contextlib import closing
from urllib.parse import quote


class GiftConflict(RuntimeError):
    """A reused interaction ID has different transfer parameters."""


def transfer(path, guild_id, interaction_id, sender_id, recipient_id, amount, net,
             daily_limit, day, month, week):
    """Commit a gift and its receipt together; caller performs notifications later.

    Returns (status, detail, recipient_old, recipient_new). status is 'sent',
    'replay', 'limit' or 'balance'. Any exception is an unknown outcome to the
    caller until the receipt is checked; retries must use the same interaction ID.
    """
    integers = (guild_id, interaction_id, sender_id, recipient_id, amount, net, daily_limit)
    if (any(type(value) is not int or value <= 0 for value in integers)
            or sender_id == recipient_id or net > amount or amount > daily_limit
            or not all(isinstance(value, str) and value for value in (day, month, week))):
        raise ValueError('Invalid gift parameters')
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('Explicit existing database path required')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw'
    with closing(sqlite3.connect(uri, uri=True, timeout=15, isolation_level=None)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            receipt = conn.execute(
                'SELECT sender_id,recipient_id,amount,net FROM gift_transfers '
                'WHERE guild_id=? AND interaction_id=?', (guild_id, interaction_id)).fetchone()
            if receipt:
                if receipt != (sender_id, recipient_id, amount, net):
                    raise GiftConflict('Interaction already belongs to another transfer')
                conn.commit()
                return 'replay', 0, 0, 0
            row = conn.execute('SELECT amount FROM gift_daily WHERE guild_id=? AND user_id=? AND day_key=?',
                               (guild_id, sender_id, day)).fetchone()
            sent = row[0] if row else 0
            if type(sent) is not int or sent < 0:
                raise GiftConflict('Invalid daily total')
            if sent + amount > daily_limit:
                conn.rollback()
                return 'limit', max(0, daily_limit - sent), 0, 0
            sender = conn.execute('SELECT xp FROM xp WHERE guild_id=? AND user_id=?',
                                  (guild_id, sender_id)).fetchone()
            balance = sender[0] if sender else 0
            if type(balance) is not int or balance < 0:
                raise GiftConflict('Invalid sender balance')
            if balance < amount:
                conn.rollback()
                return 'balance', balance, 0, 0
            receiver = conn.execute('SELECT xp FROM xp WHERE guild_id=? AND user_id=?',
                                    (guild_id, recipient_id)).fetchone()
            old = receiver[0] if receiver else 0
            if type(old) is not int or old < 0:
                raise GiftConflict('Invalid recipient balance')
            conn.execute('UPDATE xp SET xp=xp-? WHERE guild_id=? AND user_id=?',
                         (amount, guild_id, sender_id))
            conn.execute('INSERT INTO xp (guild_id,user_id,xp) VALUES (?,?,?) '
                         'ON CONFLICT(guild_id,user_id) DO UPDATE SET xp=xp.xp+excluded.xp',
                         (guild_id, recipient_id, net))
            for table, column, period in (('xp_month', 'month', month), ('xp_week', 'week', week)):
                conn.execute(f'INSERT INTO {table} (guild_id,user_id,{column},xp) VALUES (?,?,?,?) '
                             f'ON CONFLICT(guild_id,user_id,{column}) DO UPDATE SET xp={table}.xp+excluded.xp',
                             (guild_id, recipient_id, period, net))
            conn.execute('INSERT INTO gift_daily (guild_id,user_id,day_key,amount) VALUES (?,?,?,?) '
                         'ON CONFLICT(guild_id,user_id,day_key) DO UPDATE SET amount=gift_daily.amount+excluded.amount',
                         (guild_id, sender_id, day, amount))
            conn.execute('INSERT INTO gift_transfers VALUES (?,?,?,?,?,?,?)',
                         (guild_id, interaction_id, sender_id, recipient_id, amount, net, day))
            conn.commit()
            return 'sent', 0, old, old + net
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
