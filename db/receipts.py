"""Read-only, guild-local personal transaction history; no implicit migrations."""
import os
import sqlite3
from contextlib import closing
from urllib.parse import quote


def recent(path, guild_id, user_id, limit=10):
    """Return a bounded snapshot, newest interaction first, without counterpart IDs.

    Cosmetic receipts store the requested/listed price, not necessarily the actual
    debit (an already-owned frame can be selected for free). They also lack a
    timestamp, so ordering is by the recorded Discord interaction snowflake.
    """
    if (not isinstance(path, str) or not path or path == ':memory:'
            or type(guild_id) is not int or guild_id <= 0
            or type(user_id) is not int or user_id <= 0
            or type(limit) is not int or not 1 <= limit <= 20):
        raise ValueError('Invalid receipt query')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as conn:
        rows = conn.execute('''
            SELECT interaction_id, category, amount FROM (
              SELECT interaction_id, 'sent' AS category, amount FROM gift_transfers
                WHERE guild_id=? AND sender_id=?
              UNION ALL
              SELECT interaction_id, 'received', net FROM gift_transfers
                WHERE guild_id=? AND recipient_id=?
              UNION ALL
              SELECT interaction_id, 'purchase', price FROM cosmetic_purchase_receipts
                WHERE guild_id=? AND user_id=?
            ) ORDER BY interaction_id DESC LIMIT ?
        ''', (guild_id, user_id, guild_id, user_id, guild_id, user_id, limit)).fetchall()
    if any(type(event_id) is not int or event_id <= 0 or category not in {'sent', 'received', 'purchase'}
           or type(amount) is not int or amount < 0 for event_id, category, amount in rows):
        raise ValueError('Invalid stored receipt')
    return rows
