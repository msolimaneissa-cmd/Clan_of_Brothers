"""One-click, identity-bound ticket ratings written to the existing vouches ledger."""
import math
import os
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote


_REQUEST_TTL = 7 * 24 * 60 * 60


class TicketRatingConflict(RuntimeError):
    """A ticket or rating request no longer matches the recorded snapshot."""


def _connect(path):
    if not isinstance(path, str) or not path or path == ":memory:":
        raise ValueError("An explicit existing database path is required")
    uri = "file:" + quote(os.path.abspath(path), safe="/") + "?mode=rw"
    return sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)


def _id(value, *, allow_zero=False):
    low = 0 if allow_zero else 1
    if type(value) is not int or not low <= value <= 2**63 - 1:
        raise ValueError("Invalid ticket rating identity")
    return value


def _stamp(value):
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(value) or not 0 < value < 2**40):
        raise ValueError("Invalid ticket rating timestamp")
    return float(value)


def create_request(path, guild_id, channel_id, user_id, service_id, seller_id, *,
                   created_at=None, expires_at=None):
    """Reserve a single request for a closed ticket; does not send a Discord DM.

    [I10] الصفقات المخصصة (service_id=0، صفقة بدون خدمة مسجلة) تُقيَّم وتُخزَّن
    على نطاق التذكرة نفسه: مخطط phase16 يمنع service_id=0 ويسمح فقط بقيم موجبة
    (خدمة حقيقية) أو سالبة (نطاق التذكرة)، لذا تُخزَّن على معرّف القناة السالب
    مع seller_id=0 — نفس أسلوب تقييمات الدعم.
    """
    _id(guild_id)
    _id(channel_id)
    _id(user_id)
    _id(seller_id, allow_zero=True)
    if type(service_id) is not int or abs(service_id) > 2**63 - 1:
        raise ValueError("Invalid rating subject")
    if service_id == 0:
        service_id = -channel_id
        seller_id = 0
    now = _stamp(time.time() if created_at is None else created_at)
    expiry = _stamp(now + _REQUEST_TTL if expires_at is None else expires_at)
    if not now < expiry <= now + _REQUEST_TTL:
        raise ValueError("Invalid rating expiry")
    # Real store listings have positive IDs and sellers; negative IDs are a
    # ticket-scoped namespace for support feedback and custom deals (seller_id=0).
    if (service_id > 0 and seller_id == 0) or (service_id < 0 and seller_id != 0):
        raise ValueError("Rating subject and seller do not match")
    token = secrets.token_hex(16)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            lifecycle = conn.execute(
                "SELECT opener_id,state FROM ticket_lifecycle WHERE guild_id=? AND channel_id=?",
                (guild_id, channel_id),
            ).fetchone()
            if lifecycle != (user_id, "closed"):
                raise TicketRatingConflict("Only the recorded ticket owner can rate after confirmed closure")
            inserted = conn.execute(
                "INSERT OR IGNORE INTO ticket_rating_requests "
                "(token,guild_id,channel_id,user_id,service_id,seller_id,created_at,expires_at,message_id,state,stars) "
                "VALUES (?,?,?,?,?,?,?,?,NULL,'reserved',NULL)",
                (token, guild_id, channel_id, user_id, service_id, seller_id, now, expiry),
            ).rowcount
            conn.commit()
            return token if inserted == 1 else None
        except BaseException:
            conn.rollback()
            raise


def mark_sent(path, token, message_id):
    if not isinstance(token, str) or len(token) != 32 or any(ch not in "0123456789abcdef" for ch in token):
        raise ValueError("Invalid ticket rating token")
    _id(message_id)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(
                "UPDATE ticket_rating_requests SET state='sent',message_id=? "
                "WHERE token=? AND state='reserved' AND message_id IS NULL",
                (message_id, token),
            ).rowcount
            if changed != 1:
                raise TicketRatingConflict("Ticket rating request changed")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def mark_unknown(path, token):
    if not isinstance(token, str) or len(token) != 32 or any(ch not in "0123456789abcdef" for ch in token):
        raise ValueError("Invalid ticket rating token")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(
                "UPDATE ticket_rating_requests SET state='unknown' "
                "WHERE token=? AND state='reserved' AND message_id IS NULL",
                (token,),
            ).rowcount
            if changed != 1:
                raise TicketRatingConflict("Ticket rating request changed")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def submit(path, message_id, user_id, stars, *, submitted_at=None):
    """Write one verified star rating and consume its request atomically."""
    _id(message_id)
    _id(user_id)
    if type(stars) is not int or not 1 <= stars <= 5:
        raise ValueError("Stars must be an integer from 1 to 5")
    stamp = _stamp(time.time() if submitted_at is None else submitted_at)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT guild_id,channel_id,user_id,service_id,seller_id,expires_at,state "
                "FROM ticket_rating_requests WHERE message_id=?",
                (message_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return "unavailable"
            guild_id, channel_id, requested_user, service_id, seller_id, expires_at, state = row
            if requested_user != user_id:
                conn.rollback()
                return "forbidden"
            if state == "submitted":
                conn.rollback()
                return "already"
            if state != "sent":
                conn.rollback()
                return "unavailable"
            if (type(expires_at) not in (int, float) or isinstance(expires_at, bool)
                    or not math.isfinite(expires_at) or expires_at <= stamp):
                conn.execute("UPDATE ticket_rating_requests SET state='expired' WHERE message_id=? AND state='sent'",
                             (message_id,))
                conn.commit()
                return "expired"
            lifecycle = conn.execute(
                "SELECT opener_id,state FROM ticket_lifecycle WHERE guild_id=? AND channel_id=?",
                (guild_id, channel_id),
            ).fetchone()
            if lifecycle != (user_id, "closed"):
                conn.rollback()
                return "unavailable"
            previous = conn.execute(
                "SELECT seller_id FROM vouches WHERE guild_id=? AND service_id=? AND buyer_id=?",
                (guild_id, service_id, user_id),
            ).fetchone()
            if previous is not None and previous[0] != seller_id:
                conn.rollback()
                return "conflict"
            conn.execute(
                "INSERT INTO vouches (guild_id,service_id,seller_id,buyer_id,stars,created_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(guild_id,service_id,buyer_id) "
                "DO UPDATE SET stars=excluded.stars,created_at=excluded.created_at",
                (guild_id, service_id, seller_id, user_id, stars, stamp),
            )
            changed = conn.execute(
                "UPDATE ticket_rating_requests SET state='submitted',stars=? "
                "WHERE message_id=? AND state='sent'",
                (stars, message_id),
            ).rowcount
            if changed != 1:
                raise TicketRatingConflict("Ticket rating request changed during submission")
            conn.commit()
            return "submitted"
        except BaseException:
            conn.rollback()
            raise
