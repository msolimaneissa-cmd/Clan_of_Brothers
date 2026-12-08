"""Durable service controls; no implicit migration or Discord interaction.

An attempt blocks edits until it is explicitly finished. Callers must never
finish an ambiguous network operation just because it timed out. Existing
services without a control row are enabled for compatibility, but all writes
and reservations require the manual phase12 schema.
"""
import os
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote


class Conflict(ValueError):
    """An old snapshot or an in-flight operation requires review."""


def _connect(path):
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('Explicit existing database required')
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=rw'
    return sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)


def _id(value):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ValueError('Invalid identifier')
    return value


def _values(seller_id, title, description, price, contact):
    _id(seller_id)
    values = (title, description, price, contact)
    if any(not isinstance(value, str) or not value.strip() or len(value) > maximum
           or any(ord(ch) < 32 and ch not in '\n\t' for ch in value)
           for value, maximum in zip(values, (100, 1000, 100, 100), strict=True)):
        raise ValueError('Invalid service fields')
    return (seller_id, *(value.strip() for value in values))


def _read(conn, guild_id, service_id):
    row = conn.execute('SELECT s.seller_id,s.title,s.description,s.price,s.contact,s.message_id,s.channel_id, '
                       'COALESCE(c.enabled,1),COALESCE(c.revision,0) FROM services s '
                       'LEFT JOIN shop_service_controls c ON c.guild_id=s.guild_id AND c.service_id=s.id '
                       'WHERE s.guild_id=? AND s.id=?', (guild_id, service_id)).fetchone()
    return row


def read(path, guild_id, service_id):
    _id(guild_id)
    _id(service_id)
    with closing(_connect(path)) as conn:
        return _read(conn, guild_id, service_id)


def create(path, guild_id, seller_id, title, description, price, contact):
    _id(guild_id)
    values = _values(seller_id, title, description, price, contact)
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            cur = conn.execute('INSERT INTO services (guild_id,seller_id,title,description,price,contact,created_at) '
                               'VALUES (?,?,?,?,?,?,?)', (guild_id, *values, time.time()))
            service_id = cur.lastrowid
            conn.execute('INSERT INTO shop_service_controls (guild_id,service_id,enabled,revision) VALUES (?,?,0,1)',
                         (guild_id, service_id))
            conn.commit()
            return service_id
        except BaseException:
            conn.rollback()
            raise


def update(path, guild_id, service_id, expected, *, seller_id, title, description, price, contact, enabled):
    _id(guild_id)
    _id(service_id)
    values = _values(seller_id, title, description, price, contact)
    if not isinstance(expected, tuple) or len(expected) != 9 or type(enabled) is not bool:
        raise ValueError('Invalid snapshot or enabled state')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            if _read(conn, guild_id, service_id) != expected:
                raise Conflict('Service changed since preview')
            if conn.execute('SELECT 1 FROM shop_service_attempts WHERE guild_id=? AND service_id=? LIMIT 1',
                            (guild_id, service_id)).fetchone():
                raise Conflict('Deal creation is in flight or unresolved')
            conn.execute('UPDATE services SET seller_id=?,title=?,description=?,price=?,contact=? '
                         'WHERE guild_id=? AND id=?', (*values, guild_id, service_id))
            conn.execute('INSERT INTO shop_service_controls (guild_id,service_id,enabled,revision) VALUES (?,?,?,1) '
                         'ON CONFLICT(guild_id,service_id) DO UPDATE SET enabled=excluded.enabled, '
                         'revision=shop_service_controls.revision+1', (guild_id, service_id, int(enabled)))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def reserve(path, guild_id, service_id):
    """Reserve before a Discord deal side effect and capture authoritative fields."""
    _id(guild_id)
    _id(service_id)
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = _read(conn, guild_id, service_id)
            if row is None or row[7] != 1:
                raise Conflict('Service unavailable')
            if conn.execute('SELECT 1 FROM shop_service_attempts WHERE guild_id=? AND service_id=? LIMIT 1',
                            (guild_id, service_id)).fetchone():
                raise Conflict('Deal creation is in flight or unresolved')
            attempt = secrets.token_hex(16)
            conn.execute('INSERT INTO shop_service_attempts VALUES (?,?,?,?)',
                         (guild_id, service_id, attempt, time.time()))
            conn.commit()
            return attempt, row
        except BaseException:
            conn.rollback()
            raise


def finish(path, guild_id, service_id, attempt):
    """Finish only after known completion or before any request was dispatched."""
    _id(guild_id)
    _id(service_id)
    if not isinstance(attempt, str) or len(attempt) != 32:
        raise ValueError('Invalid attempt')
    with closing(_connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            changed = conn.execute('DELETE FROM shop_service_attempts WHERE guild_id=? AND service_id=? AND attempt_id=?',
                                   (guild_id, service_id, attempt)).rowcount
            if changed != 1:
                raise Conflict('Attempt not found')
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
