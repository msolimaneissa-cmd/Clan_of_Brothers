"""Guarded invite-card deletion storage; never touches Discord.

A reserved intent survives crashes. Unknown and done identities cannot be
reserved again. The caller must treat an absent Discord resource as ambiguous,
not proof that deletion was successful.
"""
import secrets
import sqlite3
import time
from contextlib import closing

from db import xp


class Conflict(ValueError):
    """Reference changed, is shared, or has already been attempted."""


def _id(value):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ValueError('Invalid identity')


def candidates(path, guild_id):
    _id(guild_id)
    with closing(xp.connect(path)) as db:
        return db.execute('SELECT user_id,message_id,channel_id FROM personal_invites '
                          'WHERE guild_id=? AND (message_id!=0 OR channel_id!=0)', (guild_id,)).fetchall()


def _matches(db, guild_id, channel_id, message_id, user_id):
    references = db.execute('SELECT user_id FROM personal_invites WHERE guild_id=? AND channel_id=? AND message_id=?',
                            (guild_id, channel_id, message_id)).fetchall()
    return references == ([(user_id,)] if user_id is not None else [])


def reserve(path, guild_id, channel_id, message_id, user_id):
    """Verify ownership/reference snapshot and durably reserve before deletion."""
    for value in (guild_id, channel_id, message_id):
        _id(value)
    if user_id is not None:
        _id(user_id)
    with closing(xp.connect(path)) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            if not _matches(db, guild_id, channel_id, message_id, user_id):
                raise Conflict('Reference changed or shared')
            token, now = secrets.token_hex(16), time.time()
            try:
                db.execute("INSERT INTO legacy_effect_intents VALUES (?,'invite_delete',?,?,?,?,'reserved',?,?)",
                           (guild_id, channel_id, message_id, user_id, token, now, now))
            except sqlite3.IntegrityError as exc:
                raise Conflict('Already attempted; review required') from exc
            db.commit()
            return token
        except BaseException:
            db.rollback()
            raise


def mark_unknown(path, guild_id, channel_id, message_id, token):
    with closing(xp.connect(path)) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            changed = db.execute("UPDATE legacy_effect_intents SET state='unknown',updated_at=? "
                                 "WHERE guild_id=? AND kind='invite_delete' AND channel_id=? AND message_id=? "
                                 "AND token=? AND state='reserved'",
                                 (time.time(), guild_id, channel_id, message_id, token)).rowcount
            if changed != 1:
                raise Conflict('Attempt changed')
            db.commit()
        except BaseException:
            db.rollback()
            raise


def finish(path, guild_id, channel_id, message_id, user_id, token):
    """Commit success only when the exact reviewed reference still matches."""
    with closing(xp.connect(path)) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            row = db.execute("SELECT user_id,state,token FROM legacy_effect_intents WHERE guild_id=? "
                             "AND kind='invite_delete' AND channel_id=? AND message_id=?",
                             (guild_id, channel_id, message_id)).fetchone()
            if row != (user_id, 'reserved', token):
                raise Conflict('Attempt changed')
            matches = _matches(db, guild_id, channel_id, message_id, user_id)
            if matches and user_id is not None:
                changed = db.execute('UPDATE personal_invites SET message_id=0,channel_id=0 '
                                     'WHERE guild_id=? AND user_id=? AND message_id=? AND channel_id=?',
                                     (guild_id, user_id, message_id, channel_id)).rowcount
                if changed != 1:
                    raise Conflict('Reference changed')
            db.execute('UPDATE legacy_effect_intents SET state=?,updated_at=? WHERE guild_id=? '
                       "AND kind='invite_delete' AND channel_id=? AND message_id=? AND token=?",
                       ('done' if matches else 'unknown', time.time(), guild_id, channel_id, message_id, token))
            db.commit()
            return matches
        except BaseException:
            db.rollback()
            raise


def pending(path, guild_id, *, limit=20):
    """Read a bounded guild-scoped sample; no action or reconciliation."""
    _id(guild_id)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid limit')
    with closing(xp.connect(path)) as db:
        rows = db.execute("SELECT channel_id,message_id,user_id,token,state,created_at,updated_at "
                          "FROM legacy_effect_intents WHERE guild_id=? AND kind='invite_delete' "
                          "AND state IN ('reserved','unknown') ORDER BY created_at LIMIT ?",
                          (guild_id, limit + 1)).fetchall()
    return rows[:limit], len(rows) > limit
