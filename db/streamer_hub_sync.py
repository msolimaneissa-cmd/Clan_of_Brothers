"""Optimistic SQLite boundary for streamer Discord synchronization.

This module never calls Discord. A durable intent is committed before any
external mutation; completion uses a fresh BEGIN IMMEDIATE transaction and a
snapshot compare. Reserved/unknown intents are permanent fences, not leases.
"""
import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import closing
from functools import lru_cache

import migration_readiness

from db import xp


class Conflict(RuntimeError):
    """A stale snapshot or unresolved streamer effect needs manual review."""


class OutcomeUnknown(RuntimeError):
    """A Discord effect may have happened but its SQLite result is not confirmed."""


_OPEN_STATES = ("reserved", "unknown")


def _creator_snapshot_locked(conn, guild_id, user_id):
    creator = conn.execute(
        "SELECT * FROM streamers WHERE guild_id=? AND user_id=?", (guild_id, user_id),
    ).fetchone()
    channels = tuple(conn.execute(
        "SELECT * FROM streamer_channels WHERE guild_id=? AND user_id=? ORDER BY platform,kind",
        (guild_id, user_id),
    ).fetchall())
    states = tuple(conn.execute(
        "SELECT * FROM streamer_platform_state WHERE guild_id=? AND user_id=? ORDER BY platform",
        (guild_id, user_id),
    ).fetchall())
    return creator, channels, states


def _category_snapshot_locked(conn, guild_id, category_id, channel_ids=()):
    channel_ids = tuple(sorted(set(channel_ids)))
    clauses = ["category_id=?"]
    params = [guild_id, category_id]
    if channel_ids:
        placeholders = ",".join("?" for _ in channel_ids)
        clauses.append(
            f"(ch_live IN ({placeholders}) OR ch_yt IN ({placeholders}) OR ch_fans IN ({placeholders}))"
        )
        params.extend(channel_ids * 3)
    creators = tuple(conn.execute(
        "SELECT * FROM streamers WHERE guild_id=? AND (" + " OR ".join(clauses) + ") ORDER BY user_id",  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
        params,
    ).fetchall())
    mappings = ()
    if channel_ids:
        placeholders = ",".join("?" for _ in channel_ids)
        mappings = tuple(conn.execute(
            "SELECT * FROM streamer_channels WHERE guild_id=? AND channel_id IN (" + placeholders + ") "  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
            "ORDER BY user_id,platform,kind",
            (guild_id, *channel_ids),
        ).fetchall())
    return creators, mappings


def _channel_snapshot_locked(conn, guild_id, channel_id):
    creators = tuple(conn.execute(
        "SELECT * FROM streamers WHERE guild_id=? AND "
        "(ch_live=? OR ch_yt=? OR ch_fans=?) ORDER BY user_id",
        (guild_id, channel_id, channel_id, channel_id),
    ).fetchall())
    mappings = tuple(conn.execute(
        "SELECT * FROM streamer_channels WHERE guild_id=? AND channel_id=? ORDER BY user_id,platform,kind",
        (guild_id, channel_id),
    ).fetchall())
    return creators, mappings


def _guild_snapshot_locked(conn, guild_id):
    creators = tuple(conn.execute(
        "SELECT * FROM streamers WHERE guild_id=? ORDER BY user_id", (guild_id,),
    ).fetchall())
    channels = tuple(conn.execute(
        "SELECT * FROM streamer_channels WHERE guild_id=? ORDER BY user_id,platform,kind",
        (guild_id,),
    ).fetchall())
    return creators, channels


def _read_snapshot_locked(conn, kind, guild_id, user_id, resource_id, channel_ids=()):
    if kind == "creator":
        return _creator_snapshot_locked(conn, guild_id, user_id)
    if kind == "category":
        return _category_snapshot_locked(conn, guild_id, resource_id, channel_ids)
    if kind == "channel":
        return _channel_snapshot_locked(conn, guild_id, resource_id)
    if kind == "guild":
        return _guild_snapshot_locked(conn, guild_id)
    raise ValueError("Unsupported streamer snapshot kind")


def _read_snapshot(path, kind, guild_id, user_id=0, resource_id=None, channel_ids=()):
    with closing(xp.connect(path)) as conn:
        conn.execute("BEGIN")
        try:
            snapshot = _read_snapshot_locked(conn, kind, guild_id, user_id, resource_id, channel_ids)
            conn.commit()
            return snapshot
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


@lru_cache(maxsize=1)
def _protocol_expected():
    # The migration inventory is generated in an isolated in-memory database.
    # Verify definitions, not merely object names: a no-op trigger is not a guard.
    return {name: (kind, migration_readiness._sql_tokens(sql))
            for name, (kind, sql) in migration_readiness._proposed_schema().items()
            if name.startswith("streamer_effect_")}


def _protocol_ready_locked(conn):
    expected = _protocol_expected()
    if len(expected) != 12:
        return False
    rows = conn.execute(
        "SELECT name,type,sql FROM sqlite_master WHERE name LIKE 'streamer_effect_%'"
    ).fetchall()
    actual = {name: (kind, migration_readiness._sql_tokens(sql)) for name, kind, sql in rows}
    return all(actual.get(name) == definition for name, definition in expected.items())


def protocol_ready(path):
    """Check the phase15 definitions; this does not verify in-flight Discord calls."""
    with closing(xp.connect(path)) as conn:
        return _protocol_ready_locked(conn)


def creator_blocked(path, guild_id, user_id):
    """Check whether a durable reserved/unknown attempt fences this creator."""
    with closing(xp.connect(path)) as conn:
        return conn.execute(
            "SELECT 1 FROM streamer_effect_intents WHERE guild_id=? AND user_id=? "
            "AND state IN ('reserved','unknown') LIMIT 1", (guild_id, user_id),
        ).fetchone() is not None


def creator_snapshot(path, guild_id, user_id):
    """Read a consistent creator, channel-map and platform-state snapshot."""
    return _read_snapshot(path, "creator", guild_id, user_id)


def category_snapshot(path, guild_id, category_id, channel_ids=()):
    """Read creator rows and mapped channel owners for a Discord category."""
    return _read_snapshot(
        path, "category", guild_id, resource_id=category_id,
        channel_ids=_resource_ids(channel_ids),
    )


def channel_snapshot(path, guild_id, channel_id):
    """Read every legacy or normalized DB reference to one Discord channel."""
    return _read_snapshot(path, "channel", guild_id, resource_id=channel_id)


def guild_snapshot(path, guild_id):
    """Read the guild's creator and channel registries in one short snapshot."""
    return _read_snapshot(path, "guild", guild_id)


def _snapshot_digest(snapshot):
    payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), default=list)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _resource_key(value):
    if not isinstance(value, str) or not value or len(value) > 240 or "\x00" in value:
        raise ValueError("Invalid streamer effect resource key")
    return value


def _resource_ids(values):
    ids = tuple(sorted(set(values)))
    if any(type(identifier) is not int or identifier <= 0 for identifier in ids):
        raise ValueError("Invalid streamer channel ID snapshot")
    return ids


def reserve(path, guild_id, user_id, operation, expected, resource_keys, *,
            snapshot_kind="creator", resource_id=None, snapshot_channel_ids=()):
    """Persist an intent after rechecking a snapshot and before Discord mutation.

    A caller supplies all creator/category/channel resource keys it will touch.
    Open intents never expire. Repeated or concurrent reservations fail closed.
    """
    if (type(guild_id) is not int or guild_id <= 0 or type(user_id) is not int or user_id < 0
            or not isinstance(operation, str) or not operation or len(operation) > 80):
        raise ValueError("Invalid streamer intent identity")
    keys = tuple(dict.fromkeys(_resource_key(key) for key in resource_keys))
    channel_ids = _resource_ids(snapshot_channel_ids)
    if channel_ids and snapshot_kind != "category":
        raise ValueError("Related channel snapshots are supported only for category reservations")
    if not keys:
        raise ValueError("At least one streamer resource must be reserved")
    token = secrets.token_hex(16)
    now = time.time()
    digest = _snapshot_digest(expected)
    with closing(xp.connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _protocol_ready_locked(conn):
                raise Conflict("Streamer safety protocol missing or altered; manual review required")
            current = _read_snapshot_locked(
                conn, snapshot_kind, guild_id, user_id, resource_id, channel_ids,
            )
            if current != expected:
                raise Conflict("Streamer snapshot changed before reservation")
            if user_id and conn.execute(
                "SELECT 1 FROM streamer_effect_intents WHERE guild_id=? AND user_id=? "
                "AND state IN ('reserved','unknown') LIMIT 1", (guild_id, user_id),
            ).fetchone():
                raise Conflict("An unresolved streamer effect already fences this creator")
            for key in keys:
                if conn.execute(
                    "SELECT 1 FROM streamer_effect_intents WHERE guild_id=? AND resource_key=? "
                    "AND state IN ('reserved','unknown') LIMIT 1", (guild_id, key),
                ).fetchone():
                    raise Conflict("An unresolved streamer effect already fences this resource")
            conn.executemany(
                "INSERT INTO streamer_effect_intents "
                "(intent_id,guild_id,user_id,operation,resource_key,state,snapshot_hash,detail,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'reserved',?,'',?,?)",
                [(token, guild_id, user_id, operation, key, digest, now, now) for key in keys],
            )
            conn.commit()
            return token
        except Conflict:
            if conn.in_transaction:
                conn.rollback()
            raise
        except sqlite3.IntegrityError as ex:
            if conn.in_transaction:
                conn.rollback()
            raise Conflict("Streamer intent reservation raced with another operation") from ex
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def _update_intent_state_locked(conn, guild_id, token, state, detail):
    return conn.execute(
        "UPDATE streamer_effect_intents SET state=?,detail=?,updated_at=? "
        "WHERE guild_id=? AND intent_id=? AND state='reserved'",
        (state, str(detail)[:1000], time.time(), guild_id, token),
    ).rowcount


def mark_unknown(path, guild_id, token, detail):
    """Permanently fence a possibly-applied Discord effect; never release by age."""
    with closing(xp.connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = _update_intent_state_locked(conn, guild_id, token, "unknown", detail)
            conn.commit()
            return changed > 0
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def _mark_unknown_best_effort(path, guild_id, token, detail):
    try:
        mark_unknown(path, guild_id, token, detail)
    except Exception:
        # A still-reserved row is itself a permanent retry fence.
        return False
    return True


def _finish_or_fence_locked(conn, guild_id, token, expected, kind, user_id, resource_id, channel_ids=()):
    row = conn.execute(
        "SELECT state FROM streamer_effect_intents WHERE guild_id=? AND intent_id=? LIMIT 1",
        (guild_id, token),
    ).fetchone()
    if row is None or row[0] != "reserved":
        return False, "Streamer intent is missing or no longer reserved"
    current = _read_snapshot_locked(conn, kind, guild_id, user_id, resource_id, channel_ids)
    if current != expected:
        _update_intent_state_locked(
            conn, guild_id, token, "unknown", "database snapshot changed after Discord effect",
        )
        return False, "Streamer database snapshot changed after Discord effect"
    return True, ""


def finish_resource(path, guild_id, token, expected, *, snapshot_kind, user_id=0, resource_id=None,
                    snapshot_channel_ids=()):
    """Finish a side effect that has no associated streamer-row mutation."""
    channel_ids = _resource_ids(snapshot_channel_ids)
    if channel_ids and snapshot_kind != "category":
        raise ValueError("Related channel snapshots are supported only for category finalization")
    with closing(xp.connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ok, reason = _finish_or_fence_locked(
                conn, guild_id, token, expected, snapshot_kind, user_id, resource_id, channel_ids,
            )
            if not ok:
                conn.commit()
                return False
            _update_intent_state_locked(conn, guild_id, token, "done", "Discord effect verified")
            conn.commit()
            return True
        except BaseException as ex:
            if conn.in_transaction:
                conn.rollback()
            _mark_unknown_best_effort(path, guild_id, token, f"database finalization uncertain: {ex}")
            raise OutcomeUnknown("Streamer Discord effect could not be finalized; manual review required") from ex


def _mark_conflict_locked(conn, guild_id, token, detail):
    _update_intent_state_locked(conn, guild_id, token, "unknown", detail)


def finish_sync(path, guild_id, user_id, token, expected, *, upserts=(), inactive=(), creator_update=None):
    """Compare and save streamer channel mappings in one BEGIN IMMEDIATE transaction."""
    with closing(xp.connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ok, reason = _finish_or_fence_locked(
                conn, guild_id, token, expected, "creator", user_id, None,
            )
            if not ok:
                conn.commit()
                return False
            if creator_update is not None:
                category_id = creator_update[0]
                owner = conn.execute(
                    "SELECT 1 FROM streamers WHERE guild_id=? AND category_id=? AND user_id<>? LIMIT 1",
                    (guild_id, category_id, user_id),
                ).fetchone()
                if owner:
                    _mark_conflict_locked(conn, guild_id, token, "category acquired by another creator")
                    conn.commit()
                    return False
            for platform, kind, channel_id in upserts:
                mapping_owner = conn.execute(
                    "SELECT 1 FROM streamer_channels WHERE channel_id=? AND NOT "
                    "(guild_id=? AND user_id=? AND platform=? AND kind=?) LIMIT 1",
                    (channel_id, guild_id, user_id, platform, kind),
                ).fetchone()
                legacy_owner = conn.execute(
                    "SELECT 1 FROM streamers WHERE (guild_id<>? OR user_id<>?) "
                    "AND (ch_live=? OR ch_yt=? OR ch_fans=?) LIMIT 1",
                    (guild_id, user_id, channel_id, channel_id, channel_id),
                ).fetchone()
                if mapping_owner or legacy_owner:
                    _mark_conflict_locked(conn, guild_id, token, "channel acquired by another creator")
                    conn.commit()
                    return False
            # Mark complete before row writes so migration triggers can protect every
            # unrelated writer while still allowing this transaction's CAS result.
            _update_intent_state_locked(conn, guild_id, token, "done", "Discord sync verified")
            upsert_keys = {(platform, kind) for platform, kind, _channel_id in upserts}
            for platform, kind in set(inactive) - upsert_keys:
                conn.execute(
                    "UPDATE streamer_channels SET active=0 WHERE guild_id=? AND user_id=? "
                    "AND platform=? AND kind=?",
                    (guild_id, user_id, platform, kind),
                )
            for platform, kind, channel_id in upserts:
                conn.execute(
                    "INSERT INTO streamer_channels(guild_id,user_id,platform,kind,channel_id,active) "
                    "VALUES(?,?,?,?,?,1) ON CONFLICT(guild_id,user_id,platform,kind) DO UPDATE SET "
                    "channel_id=excluded.channel_id,active=1",
                    (guild_id, user_id, platform, kind, channel_id),
                )
            if creator_update is not None:
                category_id, live_id, youtube_id, fans_id = creator_update
                changed = conn.execute(
                    "UPDATE streamers SET category_id=?,ch_live=?,ch_yt=?,ch_fans=? "
                    "WHERE guild_id=? AND user_id=?",
                    (category_id, live_id, youtube_id, fans_id, guild_id, user_id),
                ).rowcount
                if changed != 1:
                    raise Conflict("Creator row disappeared during sync")
            conn.commit()
            return True
        except BaseException as ex:
            if conn.in_transaction:
                conn.rollback()
            _mark_unknown_best_effort(path, guild_id, token, f"database sync finalization uncertain: {ex}")
            if isinstance(ex, (KeyboardInterrupt, SystemExit)):
                raise
            raise OutcomeUnknown("Streamer Discord effects may have happened; review before retrying") from ex


def finish_channel_deactivation(path, guild_id, user_id, token, expected, platform, kind):
    """Deactivate one stale mapping only if its entire creator snapshot is unchanged."""
    return finish_sync(
        path, guild_id, user_id, token, expected, inactive=((platform, kind),),
    )


def finish_role_registration(path, guild_id, user_id, token, expected, role_id):
    """Record a Discord role only if the creator snapshot still matches."""
    if type(role_id) is not int or role_id <= 0:
        raise ValueError("Invalid follower role ID")
    with closing(xp.connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ok, _reason = _finish_or_fence_locked(
                conn, guild_id, token, expected, "creator", user_id, None,
            )
            if not ok:
                conn.commit()
                return False
            role_owner = conn.execute(
                "SELECT 1 FROM streamers WHERE followers_role_id=? "
                "AND (guild_id<>? OR user_id<>?) LIMIT 1",
                (role_id, guild_id, user_id),
            ).fetchone()
            if role_owner:
                _mark_conflict_locked(conn, guild_id, token, "follower role acquired by another creator")
                conn.commit()
                return False
            _update_intent_state_locked(conn, guild_id, token, "done", "follower role verified")
            if expected[0] is None:
                conn.execute(
                    "INSERT INTO streamers(guild_id,user_id,followers_role_id,live_until) VALUES(?,?,?,0)",
                    (guild_id, user_id, role_id),
                )
            else:
                changed = conn.execute(
                    "UPDATE streamers SET followers_role_id=? WHERE guild_id=? AND user_id=?",
                    (role_id, guild_id, user_id),
                ).rowcount
                if changed != 1:
                    raise Conflict("Creator row disappeared during role registration")
            conn.commit()
            return True
        except BaseException as ex:
            if conn.in_transaction:
                conn.rollback()
            _mark_unknown_best_effort(path, guild_id, token, f"role registration result uncertain: {ex}")
            if isinstance(ex, (KeyboardInterrupt, SystemExit)):
                raise
            raise OutcomeUnknown("Follower role effect could not be finalized") from ex


def finish_creator_removal(path, guild_id, user_id, token, expected):
    """Remove a creator's rows only after archived Discord state and CAS match."""
    with closing(xp.connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ok, _reason = _finish_or_fence_locked(
                conn, guild_id, token, expected, "creator", user_id, None,
            )
            if not ok:
                conn.commit()
                return False
            _update_intent_state_locked(conn, guild_id, token, "done", "creator removal verified")
            conn.execute("DELETE FROM streamer_channels WHERE guild_id=? AND user_id=?", (guild_id, user_id))
            conn.execute("DELETE FROM streamer_platform_state WHERE guild_id=? AND user_id=?", (guild_id, user_id))
            conn.execute("DELETE FROM streamers WHERE guild_id=? AND user_id=?", (guild_id, user_id))
            conn.commit()
            return True
        except BaseException as ex:
            if conn.in_transaction:
                conn.rollback()
            _mark_unknown_best_effort(path, guild_id, token, f"creator removal database result uncertain: {ex}")
            if isinstance(ex, (KeyboardInterrupt, SystemExit)):
                raise
            raise OutcomeUnknown("Creator removal outcome uncertain; manual review required") from ex


def finish_legacy_delete(path, guild_id, channel_id, token, expected):
    """Clear legacy references only after a confirmed delete and matching snapshot."""
    with closing(xp.connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ok, _reason = _finish_or_fence_locked(
                conn, guild_id, token, expected, "channel", 0, channel_id,
            )
            if not ok:
                conn.commit()
                return False
            creators, mappings = expected
            if creators or mappings:
                _mark_conflict_locked(conn, guild_id, token, "legacy channel became DB-referenced")
                conn.commit()
                return False
            _update_intent_state_locked(conn, guild_id, token, "done", "legacy channel delete verified")
            conn.execute(
                "UPDATE streamer_channels SET active=0 WHERE guild_id=? AND channel_id=?",
                (guild_id, channel_id),
            )
            conn.execute(
                "UPDATE streamers SET ch_live=CASE WHEN ch_live=? THEN NULL ELSE ch_live END, "
                "ch_yt=CASE WHEN ch_yt=? THEN NULL ELSE ch_yt END, "
                "ch_fans=CASE WHEN ch_fans=? THEN NULL ELSE ch_fans END "
                "WHERE guild_id=? AND (ch_live=? OR ch_yt=? OR ch_fans=?)",
                (channel_id, channel_id, channel_id, guild_id, channel_id, channel_id, channel_id),
            )
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sticky_state'",
            ).fetchone()
            if table:
                conn.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
            conn.commit()
            return True
        except BaseException as ex:
            if conn.in_transaction:
                conn.rollback()
            _mark_unknown_best_effort(path, guild_id, token, f"legacy channel result uncertain: {ex}")
            if isinstance(ex, (KeyboardInterrupt, SystemExit)):
                raise
            raise OutcomeUnknown("Legacy channel was deleted but DB finalization is uncertain") from ex


def clear_sticky(path, channel_id):
    """Delete sticky metadata in its own short transaction after Discord returns."""
    with closing(xp.connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sticky_state'",
            ).fetchone()
            if table:
                conn.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def track_ids(path, guild_id):
    """Return all creator-channel IDs from one standalone read snapshot."""
    creators, channels = _read_snapshot(path, "guild", guild_id)
    ids = {int(row[4]) for row in channels if row[4]}
    for row in creators:
        ids.update(int(channel_id) for channel_id in row[4:7] if channel_id)
    return ids


def categories(path, guild_id, *, ordered=False):
    sql = "SELECT user_id,category_id FROM streamers WHERE guild_id=?"
    if ordered:
        sql += " ORDER BY user_id"
    with closing(xp.connect(path)) as conn:
        return conn.execute(sql, (guild_id,)).fetchall()


def creator_ids(path, guild_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute(
            "SELECT user_id FROM streamers WHERE guild_id=? ORDER BY user_id", (guild_id,),
        ).fetchall()


def guild_channels(path, guild_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute(
            "SELECT user_id,platform,kind,channel_id FROM streamer_channels WHERE guild_id=? "
            "ORDER BY user_id,platform,kind", (guild_id,),
        ).fetchall()


def active_count(path, guild_id):
    with closing(xp.connect(path)) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM streamer_channels WHERE guild_id=? AND active=1", (guild_id,),
        ).fetchone()
        return row[0]


def category_owned_by_other(path, category_id, guild_id, user_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute(
            "SELECT 1 FROM streamers WHERE category_id=? AND (guild_id<>? OR user_id<>?) LIMIT 1",
            (category_id, guild_id, user_id),
        ).fetchone() is not None


def channel_mapping_owned_by_other(path, channel_id, guild_id, user_id, platform, kind):
    with closing(xp.connect(path)) as conn:
        return conn.execute(
            "SELECT 1 FROM streamer_channels WHERE channel_id=? AND "
            "(guild_id<>? OR user_id<>? OR platform<>? OR kind<>?) LIMIT 1",
            (channel_id, guild_id, user_id, platform, kind),
        ).fetchone() is not None


def legacy_channel_owned_by_other(path, channel_id, guild_id, user_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute(
            "SELECT 1 FROM streamers WHERE (guild_id<>? OR user_id<>?) "
            "AND (ch_live=? OR ch_yt=? OR ch_fans=?) LIMIT 1",
            (guild_id, user_id, channel_id, channel_id, channel_id),
        ).fetchone() is not None


def category_shared(path, guild_id, category_id, user_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute(
            "SELECT 1 FROM streamers WHERE guild_id=? AND category_id=? AND user_id!=? LIMIT 1",
            (guild_id, category_id, user_id),
        ).fetchone() is not None


def creator_legacy(path, guild_id, user_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute(
            "SELECT followers_role_id,ch_live,ch_yt,ch_fans FROM streamers WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        ).fetchone()


def creator_channels(path, guild_id, user_id):
    with closing(xp.connect(path)) as conn:
        return conn.execute(
            "SELECT platform,kind,channel_id FROM streamer_channels WHERE guild_id=? AND user_id=? "
            "ORDER BY platform,kind", (guild_id, user_id),
        ).fetchall()
