"""Atomic persistence of profanity strike counters."""


def record_strike(db, guild_id, user_id, now, decay_seconds):
    """Increment or reset a counter while holding SQLite's write reservation."""
    # A failed BEGIN must not roll back a transaction owned by the caller.
    db.execute('BEGIN IMMEDIATE')
    try:
        row = db.execute(
            'SELECT strikes, last_offense FROM profanity_strikes WHERE guild_id=? AND user_id=?',
            (guild_id, user_id)).fetchone()
        strikes = row[0] + 1 if row and (now - row[1]) < decay_seconds else 1
        db.execute(
            'INSERT INTO profanity_strikes (guild_id, user_id, strikes, last_offense) '
            'VALUES (?,?,?,?) ON CONFLICT(guild_id, user_id) DO UPDATE SET '
            'strikes=excluded.strikes, last_offense=excluded.last_offense',
            (guild_id, user_id, strikes, now))
        db.commit()
        return strikes
    except BaseException:
        db.rollback()
        raise
