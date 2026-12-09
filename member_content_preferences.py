"""Explicit per-member content subscriptions and at-most-once DM receipts.

This module performs no Discord or source I/O and never initializes a database.
Only six reviewed Steam-news game IDs may be subscribed to. Receipt rows are
claimed before dispatch so an uncertain DM is never automatically resent.
"""
import math
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote

import safe_source_fetch

MAX_PER_USER_PER_HOUR = 1
MAX_PER_GUILD_PER_HOUR = 40
MAX_RECIPIENT_PAGE = 100
_NEWS_ID = re.compile(r"[0-9]{1,30}")
_APP_ID = re.compile(r"[1-9][0-9]{0,9}")
_NONCE = re.compile(r"[0-9a-f]{32}")


def _timestamp(value, label):
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(value) or not 0 < value < 2**40):
        raise ValueError(f"Invalid {label}")
    return float(value)


def _identity(guild_id, user_id, game_id):
    if (type(guild_id) is not int or guild_id <= 0 or type(user_id) is not int or user_id <= 0
            or not isinstance(game_id, str) or game_id not in safe_source_fetch.supported_news_games()):
        raise ValueError("Invalid member content identity")
    return guild_id, user_id, game_id


def _connect(path):
    if not isinstance(path, str) or not path or path == ":memory:":
        raise ValueError("An explicit existing database path is required")
    uri = "file:" + quote(os.path.abspath(path), safe="/") + "?mode=rw"
    return sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)


def _notification_key(guild_id, user_id, game_id, source, external_id, published_at):
    _identity(guild_id, user_id, game_id)
    if not isinstance(external_id, str):
        raise ValueError("Invalid member content item")
    if source == f"steamnews-{game_id}":
        if not _NEWS_ID.fullmatch(external_id) or published_at is None:
            raise ValueError("Invalid Steam news identity")
        published_at = _timestamp(published_at, "news timestamp")
    elif source == "steam-free":
        expected = str(safe_source_fetch._news_app(game_id))
        if external_id != expected or published_at is not None or not _APP_ID.fullmatch(external_id):
            raise ValueError("Invalid Steam offer identity")
    else:
        raise ValueError("Unsupported member content source")
    return (guild_id, user_id, game_id, source, external_id, published_at)


def subscribe(path, guild_id, user_id, game_id, *, now=None):
    """Persist the caller's opt-in; repeated subscribe calls do not reset its start time."""
    identity = _identity(guild_id, user_id, game_id)
    subscribed_at = _timestamp(time.time() if now is None else now, "subscription timestamp")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT subscribed_at FROM member_content_subscriptions "
                "WHERE guild_id=? AND user_id=? AND game_id=? LIMIT 2", identity,
            ).fetchall()
            if len(rows) > 1:
                raise ValueError("Ambiguous member content preference")
            if rows:
                _timestamp(rows[0][0], "stored subscription timestamp")
                conn.commit()
                return False
            inserted = conn.execute(
                "INSERT INTO member_content_subscriptions "
                "(guild_id,user_id,game_id,subscribed_at) VALUES (?,?,?,?)",
                (*identity, subscribed_at),
            ).rowcount
            conn.commit()
            return inserted == 1
        except BaseException:
            conn.rollback()
            raise


def unsubscribe(path, guild_id, user_id, game_id):
    identity = _identity(guild_id, user_id, game_id)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT 1 FROM member_content_subscriptions "
                "WHERE guild_id=? AND user_id=? AND game_id=? LIMIT 2", identity,
            ).fetchall()
            if len(rows) > 1:
                raise ValueError("Ambiguous member content preference")
            if not rows:
                conn.commit()
                return False
            removed = conn.execute(
                "DELETE FROM member_content_subscriptions WHERE guild_id=? AND user_id=? AND game_id=?",
                identity,
            ).rowcount
            if removed != 1:
                raise ValueError("Member content preference changed")
            conn.commit()
            return True
        except BaseException:
            conn.rollback()
            raise


def unsubscribe_all(path, guild_id, user_id):
    if type(guild_id) is not int or guild_id <= 0 or type(user_id) is not int or user_id <= 0:
        raise ValueError("Invalid member content identity")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            removed = conn.execute(
                "DELETE FROM member_content_subscriptions WHERE guild_id=? AND user_id=?",
                (guild_id, user_id),
            ).rowcount
            conn.commit()
            return removed
        except BaseException:
            conn.rollback()
            raise


def list_games(path, guild_id, user_id):
    if type(guild_id) is not int or guild_id <= 0 or type(user_id) is not int or user_id <= 0:
        raise ValueError("Invalid member content identity")
    known = safe_source_fetch.supported_news_games()
    with closing(_connect(path)) as conn:
        rows = conn.execute(
            "SELECT game_id,subscribed_at FROM member_content_subscriptions "
            "WHERE guild_id=? AND user_id=? ORDER BY game_id LIMIT ?",
            (guild_id, user_id, len(known) + 1),
        ).fetchall()
    if len(rows) > len(known):
        raise ValueError("Too many member content preferences")
    result, seen = [], set()
    for game_id, subscribed_at in rows:
        if (game_id not in known or game_id in seen
                or type(subscribed_at) not in (int, float) or isinstance(subscribed_at, bool)):
            raise ValueError("Invalid stored member content preference")
        _timestamp(subscribed_at, "stored subscription timestamp")
        result.append(game_id)
        seen.add(game_id)
    return result


def list_active_games(path, guild_id):
    """Return only validated news games with at least one explicit member opt-in."""
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Invalid guild")
    known = safe_source_fetch.supported_news_games()
    with closing(_connect(path)) as conn:
        rows = conn.execute(
            "SELECT DISTINCT game_id FROM member_content_subscriptions "
            "WHERE guild_id=? ORDER BY game_id LIMIT ?", (guild_id, len(known) + 1),
        ).fetchall()
    if len(rows) > len(known) or any(row[0] not in known for row in rows):
        raise ValueError("Invalid stored member content preferences")
    return [row[0] for row in rows]


def is_subscribed(path, guild_id, user_id, game_id):
    identity = _identity(guild_id, user_id, game_id)
    with closing(_connect(path)) as conn:
        rows = conn.execute(
            "SELECT subscribed_at FROM member_content_subscriptions "
            "WHERE guild_id=? AND user_id=? AND game_id=? LIMIT 2", identity,
        ).fetchall()
    if not rows:
        return False
    if len(rows) != 1:
        raise ValueError("Ambiguous member content preference")
    _timestamp(rows[0][0], "stored subscription timestamp")
    return True


def list_recipients(path, guild_id, game_id, source, external_id, *, published_at=None,
                    after_user_id=0, now=None, limit=50):
    """Return a bounded keyset page of subscribed users who are currently rate-eligible."""
    if (type(guild_id) is not int or guild_id <= 0 or type(after_user_id) is not int or after_user_id < 0
            or type(limit) is not int or not 1 <= limit <= MAX_RECIPIENT_PAGE):
        raise ValueError("Invalid member recipient page")
    _notification_key(guild_id, 1, game_id, source, external_id, published_at)
    reference = _timestamp(time.time() if now is None else now, "reference timestamp")
    freshness = None if published_at is None else _timestamp(published_at, "publication timestamp")
    with closing(_connect(path)) as conn:
        # إصلاح M16: ميزانية الساعة تَعُدّ الإيصالات المُسلّمة (sent) فقط؛
        # أسوار reserved/unknown ليست رسائل وصلت فلا تُحتسب ضد الحد الساعي.
        guild_count = conn.execute(
            "SELECT COUNT(*) FROM member_content_notification_receipts "
            "WHERE guild_id=? AND state='sent' AND created_at>?", (guild_id, reference - 3600),
        ).fetchone()[0]
        if type(guild_count) is not int or guild_count >= MAX_PER_GUILD_PER_HOUR:
            return []
        rows = conn.execute(
            "SELECT s.user_id,s.subscribed_at FROM member_content_subscriptions AS s "
            "WHERE s.guild_id=? AND s.game_id=? AND s.user_id>? "
            "AND (? IS NULL OR s.subscribed_at<?) "
            "AND NOT EXISTS (SELECT 1 FROM member_content_notification_receipts AS item "
            "WHERE item.guild_id=s.guild_id AND item.user_id=s.user_id "
            "AND item.source=? AND item.external_id=?) "
            "AND (SELECT COUNT(*) FROM member_content_notification_receipts AS recent "
            "WHERE recent.user_id=s.user_id AND recent.created_at>?)<? "
            "ORDER BY s.user_id LIMIT ?",
            (guild_id, game_id, after_user_id, freshness, freshness, source, external_id,
             reference - 3600, MAX_PER_USER_PER_HOUR, limit),
        ).fetchall()
    result, seen_users = [], set()
    for user_id, subscribed_at in rows:
        if type(user_id) is not int or user_id <= 0 or user_id in seen_users:
            raise ValueError("Invalid or duplicate stored member content user")
        subscribed_at = _timestamp(subscribed_at, "stored subscription timestamp")
        if freshness is not None and subscribed_at >= freshness:
            raise ValueError("Subscription predates no news item")
        result.append((user_id, subscribed_at))
        seen_users.add(user_id)
    return result


def claim_notification(path, guild_id, user_id, game_id, source, external_id, *, published_at=None, now=None):
    """Reserve a unique DM before network I/O; ambiguous receipts are not retried."""
    key = _notification_key(guild_id, user_id, game_id, source, external_id, published_at)
    reference = _timestamp(time.time() if now is None else now, "claim timestamp")
    _nonce = secrets.token_hex(16)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT subscribed_at FROM member_content_subscriptions "
                "WHERE guild_id=? AND user_id=? AND game_id=? LIMIT 2", key[:3],
            ).fetchall()
            if len(rows) > 1:
                raise ValueError("Ambiguous member content preference")
            if not rows:
                conn.rollback()
                return None
            subscribed_at = _timestamp(rows[0][0], "stored subscription timestamp")
            freshness = key[-1]
            if freshness is not None and subscribed_at >= freshness:
                conn.rollback()
                return None
            receipts = conn.execute(
                "SELECT 1 FROM member_content_notification_receipts "
                "WHERE guild_id=? AND user_id=? AND source=? AND external_id=? LIMIT 2",
                (guild_id, user_id, source, external_id),
            ).fetchall()
            if len(receipts) > 1:
                raise ValueError("Ambiguous member content notification receipt")
            if receipts:
                conn.rollback()
                return None
            recent = conn.execute(
                "SELECT COUNT(*) FROM member_content_notification_receipts "
                "WHERE user_id=? AND created_at>?", (user_id, reference - 3600),
            ).fetchone()[0]
            if type(recent) is not int or recent >= MAX_PER_USER_PER_HOUR:
                conn.rollback()
                return None
            count = conn.execute(
                "SELECT COUNT(*) FROM member_content_notification_receipts "
                "WHERE guild_id=? AND state='sent' AND created_at>?", (guild_id, reference - 3600),
            ).fetchone()[0]
            if type(count) is not int or count >= MAX_PER_GUILD_PER_HOUR:
                conn.rollback()
                return None
            inserted = conn.execute(
                "INSERT OR IGNORE INTO member_content_notification_receipts "
                "(guild_id,user_id,game_id,source,external_id,state,attempt_nonce,message_id,created_at,updated_at) "
                "VALUES (?,?,?,?,?,'reserved',?,NULL,?,?)",
                (guild_id, user_id, game_id, source, external_id, _nonce, reference, reference),
            ).rowcount
            conn.commit()
            return _nonce if inserted == 1 else None
        except BaseException:
            conn.rollback()
            raise


def _finish(path, guild_id, user_id, game_id, source, external_id, nonce, state, message_id=None, *, now=None):
    _notification_key(guild_id, user_id, game_id, source, external_id,
                      None if source == "steam-free" else 1)
    if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
        raise ValueError("Invalid notification nonce")
    if state not in ("sent", "unknown"):
        raise ValueError("Invalid notification receipt state")
    if state == "sent" and (type(message_id) is not int or message_id <= 0):
        raise ValueError("Invalid notification message")
    if state == "unknown" and message_id is not None:
        raise ValueError("Unknown notification cannot have a message ID")
    reference = _timestamp(time.time() if now is None else now, "receipt timestamp")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(
                "UPDATE member_content_notification_receipts SET state=?,message_id=?,updated_at=? "
                "WHERE guild_id=? AND user_id=? AND game_id=? AND source=? AND external_id=? "
                "AND attempt_nonce=? AND state='reserved'",
                (state, message_id, reference, guild_id, user_id, game_id, source, external_id, nonce),
            ).rowcount
            if changed != 1:
                raise ValueError("Notification receipt is unavailable or changed")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def mark_sent(path, guild_id, user_id, game_id, source, external_id, nonce, message_id, *, now=None):
    return _finish(path, guild_id, user_id, game_id, source, external_id, nonce,
                   "sent", message_id, now=now)


def mark_unknown(path, guild_id, user_id, game_id, source, external_id, nonce, *, now=None):
    return _finish(path, guild_id, user_id, game_id, source, external_id, nonce,
                   "unknown", now=now)


def release_unstarted(path, guild_id, user_id, game_id, source, external_id, nonce):
    """Release only a claim known not to have reached Discord yet."""
    _notification_key(guild_id, user_id, game_id, source, external_id,
                      None if source == "steam-free" else 1)
    if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
        raise ValueError("Invalid notification nonce")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            removed = conn.execute(
                "DELETE FROM member_content_notification_receipts "
                "WHERE guild_id=? AND user_id=? AND game_id=? AND source=? AND external_id=? "
                "AND attempt_nonce=? AND state='reserved'",
                (guild_id, user_id, game_id, source, external_id, nonce),
            ).rowcount
            conn.commit()
            return removed == 1
        except BaseException:
            conn.rollback()
            raise


def remove_member(path, guild_id, user_id):
    """Erase subscriptions and minimal delivery receipts when a member leaves the guild."""
    if type(guild_id) is not int or guild_id <= 0 or type(user_id) is not int or user_id <= 0:
        raise ValueError("Invalid member content identity")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            subscriptions = conn.execute(
                "DELETE FROM member_content_subscriptions WHERE guild_id=? AND user_id=?",
                (guild_id, user_id),
            ).rowcount
            receipts = conn.execute(
                "DELETE FROM member_content_notification_receipts WHERE guild_id=? AND user_id=?",
                (guild_id, user_id),
            ).rowcount
            conn.commit()
            return subscriptions + receipts
        except BaseException:
            conn.rollback()
            raise
