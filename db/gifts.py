"""Atomic, idempotent XP gifts. No Discord or network access."""
from contextlib import closing

from db import xp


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
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            xp.check_epoch_locked(conn, guild_id, interaction_id)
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
            xp.adjust_locked(conn, guild_id, sender_id, -amount, month, week)
            old, new = xp.adjust_locked(conn, guild_id, recipient_id, net, month, week)
            conn.execute('INSERT INTO gift_daily (guild_id,user_id,day_key,amount) VALUES (?,?,?,?) '
                         'ON CONFLICT(guild_id,user_id,day_key) DO UPDATE SET amount=gift_daily.amount+excluded.amount',
                         (guild_id, sender_id, day, amount))
            conn.execute('INSERT INTO gift_transfers VALUES (?,?,?,?,?,?,?)',
                         (guild_id, interaction_id, sender_id, recipient_id, amount, net, day))
            conn.commit()
            return 'sent', 0, old, new
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
