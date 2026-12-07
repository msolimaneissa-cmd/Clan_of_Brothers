"""Transactional XP primitives, without Discord or implicit schema changes.

This service is not yet wired to legacy awards or purchases. SQLite serializes
writers only when every operation's balance check and mutation are in the same
transaction; using these primitives alone does not make a purchase atomic.
"""
import os
import sqlite3
from contextlib import closing
from urllib.parse import quote


class InsufficientXP(ValueError):
    """A debit exceeds the current transaction's balance."""


def connect(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw'
    return sqlite3.connect(uri, uri=True, timeout=15, isolation_level=None)


def adjust_locked(conn, guild_id, user_id, delta, month, week):
    """Adjust total and positive period XP within the caller's write transaction.

    The caller must have acquired BEGIN IMMEDIATE before the balance read, and
    must commit/roll back. Never perform network I/O inside that transaction.
    """
    if not conn.in_transaction:
        raise RuntimeError('An existing write transaction is required')
    if (type(guild_id) is not int or guild_id <= 0 or type(user_id) is not int or user_id <= 0
            or type(delta) is not int or not isinstance(month, str) or not month
            or not isinstance(week, str) or not week):
        raise ValueError('Invalid XP adjustment')
    row = conn.execute('SELECT xp FROM xp WHERE guild_id=? AND user_id=?', (guild_id, user_id)).fetchone()
    old = row[0] if row else 0
    if type(old) is not int or old < 0:
        raise ValueError('Invalid XP balance')
    new = old + delta
    if new < 0:
        raise InsufficientXP('Insufficient XP')
    conn.execute('INSERT INTO xp (guild_id,user_id,xp) VALUES (?,?,?) '
                 'ON CONFLICT(guild_id,user_id) DO UPDATE SET xp=excluded.xp', (guild_id, user_id, new))
    if delta > 0:
        for table, column, period in (('xp_month', 'month', month), ('xp_week', 'week', week)):
            conn.execute(f'INSERT INTO {table} (guild_id,user_id,{column},xp) VALUES (?,?,?,?) '
                         f'ON CONFLICT(guild_id,user_id,{column}) DO UPDATE SET xp={table}.xp+excluded.xp',
                         (guild_id, user_id, period, delta))
    return old, new


def adjust(path, guild_id, user_id, delta, month, week):
    """Execute one standalone adjustment in a serialized SQLite transaction."""
    with closing(connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            result = adjust_locked(conn, guild_id, user_id, delta, month, week)
            conn.commit()
            return result
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
