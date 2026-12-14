"""Per-owner, team-scoped room creation/deletion intents.

Unlike the legacy guild/game ledger, this ledger permits many simultaneous
rooms for the same game while enforcing one active room per owner. It performs
SQLite work only; callers own Discord I/O and must retain uncertain outcomes.
"""
from __future__ import annotations

import math
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote


_NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
_REQUIRED_TABLES = ("room_instance_intents", "game_rooms", "smart_rooms", "temp_voices")
_ACTIVE_STATES = ("recorded", "deleting", "delete_unknown")
_PENDING_STATES = ("reserved", "dispatching", "unknown")


class RoomInstanceConflict(RuntimeError):
    """The owner or a room outcome is already active or requires review."""


def _connect(path: str) -> sqlite3.Connection:
    if not isinstance(path, str) or not path or path == ":memory:":
        raise ValueError("An explicit existing database path is required")
    uri = "file:" + quote(os.path.abspath(path), safe="/") + "?mode=rw"
    return sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)


def _identity(guild_id: int, owner_id: int) -> tuple[int, int]:
    if (type(guild_id) is not int or guild_id <= 0
            or type(owner_id) is not int or owner_id <= 0):
        raise ValueError("Invalid guild or owner")
    return guild_id, owner_id


def _nonce(value: str) -> str:
    if not isinstance(value, str) or not _NONCE_RE.fullmatch(value):
        raise ValueError("Invalid room attempt nonce")
    return value


def _required_schema(conn: sqlite3.Connection) -> None:
    existing = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if any(name not in existing for name in _REQUIRED_TABLES):
        raise RoomInstanceConflict("Room-instance schema is incomplete; no create/delete attempted")


def reserve(path: str, guild_id: int, owner_id: int, game: str, *,
            channel_count: int, max_channels: int, max_active: int) -> str:
    """Lock one owner before Discord create; concurrent teams may choose same game.

    ``channel_count`` must be the caller's current cached guild-channel count;
    pending attempts are added transactionally so simultaneous creates cannot
    overbook the configured channel budget. Legacy room types also block owner
    reuse until their records are resolved.
    """
    key = _identity(guild_id, owner_id)
    if (not isinstance(game, str) or not game.strip() or len(game) > 100
            or "\x00" in game):
        raise ValueError("Invalid game name")
    if (type(channel_count) is not int or channel_count < 0
            or type(max_channels) is not int or max_channels < 1
            or type(max_active) is not int or max_active < 1):
        raise ValueError("Invalid room capacity")
    now = time.time()
    if not math.isfinite(now) or now <= 0:
        raise ValueError("Invalid system clock")
    attempt = secrets.token_hex(16)

    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            if conn.execute(
                    "SELECT 1 FROM room_instance_intents WHERE guild_id=? AND owner_id=?",
                    key).fetchone():
                raise RoomInstanceConflict("Owner already has an active or unresolved room")

            # Existing rooms from older creation systems are not silently adopted
            # or deleted; the shared owner cap applies across all room types.
            for table in ("game_rooms", "smart_rooms", "temp_voices"):
                if conn.execute(
                        f"SELECT 1 FROM {table} WHERE guild_id=? AND owner_id=? LIMIT 1",  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                        key).fetchone():
                    raise RoomInstanceConflict("Owner has a room in a legacy room system")

            # A pending intent in the old per-game protocol can represent an
            # in-flight Discord create with an unknown result. Block rather than
            # risk creating around it. Recorded legacy rooms are handled by the
            # owner checks above and do not reserve the whole game forever.
            if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='game_room_reservations'").fetchone():
                if conn.execute(
                        "SELECT 1 FROM game_room_reservations WHERE guild_id=? "
                        "AND state IN ('reserved','unknown') LIMIT 1", (guild_id,)
                ).fetchone():
                    raise RoomInstanceConflict("A legacy room-create outcome requires review")
            if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='game_room_creation_guards'").fetchone() and conn.execute(
                    "SELECT 1 FROM game_room_creation_guards WHERE guild_id=? LIMIT 1",
                    (guild_id,),
            ).fetchone():
                raise RoomInstanceConflict("A legacy room-create guard requires review")
            if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='game_room_owner_reservations'").fetchone():
                if conn.execute(
                        "SELECT 1 FROM game_room_owner_reservations "
                        "WHERE guild_id=? AND owner_id=? LIMIT 1", key
                ).fetchone():
                    raise RoomInstanceConflict("Owner has an unresolved legacy reservation")

            # إصلاح M27: السعة تشمل كل أنظمة الرومات المرصودة للسيرفر
            # (game_rooms + smart_rooms + temp_voices) لا جدول واحد فقط.
            active_rooms = conn.execute(
                "SELECT (SELECT COUNT(*) FROM game_rooms WHERE guild_id=?) "
                "+ (SELECT COUNT(*) FROM smart_rooms WHERE guild_id=?) "
                "+ (SELECT COUNT(*) FROM temp_voices WHERE guild_id=?)",
                (guild_id, guild_id, guild_id),
            ).fetchone()[0]
            pending_rooms = conn.execute(
                "SELECT COUNT(*) FROM room_instance_intents WHERE guild_id=? "
                "AND state IN ('reserved','dispatching','unknown')", (guild_id,)
            ).fetchone()[0]
            if active_rooms + pending_rooms >= max_active:
                raise RoomInstanceConflict("Active room capacity reached")
            if channel_count + pending_rooms >= max_channels:
                raise RoomInstanceConflict("Guild channel budget reached")

            conn.execute(
                "INSERT INTO room_instance_intents "
                "(guild_id,owner_id,attempt_nonce,game,state,channel_id,created_at,updated_at) "
                "VALUES (?,?,?,?,'reserved',NULL,?,?)",
                (guild_id, owner_id, attempt, game.strip(), now, now),
            )
            conn.commit()
            return attempt
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def begin_create(path: str, guild_id: int, owner_id: int, attempt: str) -> None:
    """Commit the no-retry fence immediately before dispatching Discord create."""
    key = _identity(guild_id, owner_id)
    attempt = _nonce(attempt)
    now = time.time()
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            changed = conn.execute(
                "UPDATE room_instance_intents SET state='dispatching',updated_at=? "
                "WHERE guild_id=? AND owner_id=? AND attempt_nonce=? AND state='reserved'",
                (now, *key, attempt),
            ).rowcount
            if changed != 1:
                raise RoomInstanceConflict("Room-create reservation changed; Discord create blocked")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def mark_create_unknown(path: str, guild_id: int, owner_id: int, attempt: str,
                        channel_id: int | None = None) -> None:
    """Retain an unresolved create and optional observed channel ID permanently."""
    key = _identity(guild_id, owner_id)
    attempt = _nonce(attempt)
    if channel_id is not None and (type(channel_id) is not int or channel_id <= 0):
        raise ValueError("Invalid observed channel")
    now = time.time()
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            row = conn.execute(
                "SELECT state,channel_id FROM room_instance_intents "
                "WHERE guild_id=? AND owner_id=? AND attempt_nonce=?", (*key, attempt)
            ).fetchone()
            if row is None or row[0] not in ("reserved", "dispatching", "unknown"):
                raise RoomInstanceConflict("Room-create outcome changed")
            if row[1] is not None and channel_id is not None and row[1] != channel_id:
                raise RoomInstanceConflict("Observed channel does not match the unresolved intent")
            saved_channel = channel_id if channel_id is not None else row[1]
            changed = conn.execute(
                "UPDATE room_instance_intents SET state='unknown',channel_id=?,updated_at=? "
                "WHERE guild_id=? AND owner_id=? AND attempt_nonce=? "
                "AND state IN ('reserved','dispatching','unknown')",
                (saved_channel, now, *key, attempt),
            ).rowcount
            if changed != 1:
                raise RoomInstanceConflict("Room-create outcome changed")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def record_created(path: str, guild_id: int, owner_id: int, attempt: str,
                   room: dict) -> None:
    """Atomically record a confirmed Discord channel and finish its owner lock."""
    import json as _json

    key = _identity(guild_id, owner_id)
    attempt = _nonce(attempt)
    if not isinstance(room, dict) or room.get("guild_id") != guild_id or room.get("owner_id") != owner_id:
        raise ValueError("Room does not match the reservation")
    channel_id = room.get("channel_id")
    if type(channel_id) is not int or channel_id <= 0:
        raise ValueError("Invalid room channel")
    required = (
        "game", "emoji", "mode", "limit_n", "locked", "name_pinned", "status_text",
        "panel_msg_id", "lfg_msg_id", "lfg_channel_id", "permitted_ids", "blocked_ids",
        "peak", "joined_ever", "empty_since", "created_at",
    )
    if any(name not in room for name in required):
        raise ValueError("Incomplete room record")
    now = time.time()
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            intent = conn.execute(
                "SELECT state,attempt_nonce,channel_id FROM room_instance_intents "
                "WHERE guild_id=? AND owner_id=?", key
            ).fetchone()
            if (intent is None or intent[0] not in ("dispatching", "unknown")
                    or intent[1] != attempt
                    or (intent[2] is not None and intent[2] != channel_id)):
                raise RoomInstanceConflict("Room-create intent is not recordable")
            if conn.execute(
                    "SELECT 1 FROM game_rooms WHERE guild_id=? AND owner_id=? LIMIT 1", key
            ).fetchone():
                raise RoomInstanceConflict("A room already exists for this owner")
            if conn.execute(
                    "SELECT 1 FROM game_rooms WHERE guild_id=? AND channel_id=? LIMIT 1",
                    (guild_id, channel_id),
            ).fetchone():
                raise RoomInstanceConflict("Channel is already assigned to a room")
            conn.execute(
                "INSERT INTO game_rooms "
                "(channel_id,guild_id,owner_id,game,emoji,mode,limit_n,locked,name_pinned,status_text,"
                "panel_msg_id,lfg_msg_id,lfg_channel_id,permitted_ids,blocked_ids,peak,joined_ever,"
                "empty_since,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (channel_id, guild_id, owner_id, room["game"], room["emoji"], room["mode"],
                 int(room["limit_n"]), int(bool(room["locked"])), int(bool(room["name_pinned"])),
                 str(room["status_text"]), int(room["panel_msg_id"]), int(room["lfg_msg_id"]),
                 int(room["lfg_channel_id"]), _json.dumps(room["permitted_ids"]),
                 _json.dumps(room["blocked_ids"]), int(room["peak"]),
                 int(bool(room["joined_ever"])), float(room["empty_since"]), float(room["created_at"])),
            )
            changed = conn.execute(
                "UPDATE room_instance_intents SET state='recorded',channel_id=?,updated_at=? "
                "WHERE guild_id=? AND owner_id=? AND attempt_nonce=? "
                "AND state IN ('dispatching','unknown')",
                (channel_id, now, *key, attempt),
            ).rowcount
            if changed != 1:
                raise RoomInstanceConflict("Room-create intent changed before record")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def transfer_owner(path: str, guild_id: int, channel_id: int,
                   old_owner_id: int, new_owner_id: int, *,
                   require_legacy_reservation: bool = False) -> None:
    """Transfer a room only when the new owner has no room in any supported system.

    Membership is deliberately irrelevant: only explicit ownership records hold
    the cross-system one-room limit. The game-room row and its intent (when this
    is a new tracked room) move together under one SQLite write lock. Older
    game rooms can transfer only against an exact, recorded legacy reservation
    when guarded persistence is active; pending cleanup/create operations fail closed.
    """
    _identity(guild_id, old_owner_id)
    _identity(guild_id, new_owner_id)
    if type(require_legacy_reservation) is not bool:
        raise ValueError("Invalid legacy reservation policy")
    if (type(channel_id) is not int or channel_id <= 0
            or old_owner_id == new_owner_id):
        if old_owner_id == new_owner_id and type(channel_id) is int and channel_id > 0:
            return
        raise ValueError("Invalid room transfer")
    now = time.time()
    if not math.isfinite(now) or now <= 0:
        raise ValueError("Invalid system clock")

    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            room = conn.execute(
                "SELECT owner_id,game FROM game_rooms WHERE guild_id=? AND channel_id=?",
                (guild_id, channel_id),
            ).fetchone()
            if room is None or room[0] != old_owner_id:
                raise RoomInstanceConflict("Room owner changed before transfer")

            old_intent = conn.execute(
                "SELECT owner_id,attempt_nonce,state,channel_id FROM room_instance_intents "
                "WHERE guild_id=? AND owner_id=?", (guild_id, old_owner_id),
            ).fetchone()
            channel_intent = conn.execute(
                "SELECT owner_id,attempt_nonce,state,channel_id FROM room_instance_intents "
                "WHERE guild_id=? AND channel_id=?", (guild_id, channel_id),
            ).fetchone()
            tracked = old_intent is not None or channel_intent is not None
            if tracked and (
                    old_intent is None or channel_intent is None
                    or old_intent != channel_intent
                    or old_intent[2] != "recorded"
                    or old_intent[3] != channel_id):
                raise RoomInstanceConflict("Room transfer requires one exact recorded intent")

            if conn.execute(
                    "SELECT 1 FROM room_instance_intents WHERE guild_id=? AND owner_id=?",
                    (guild_id, new_owner_id),
            ).fetchone():
                raise RoomInstanceConflict("New owner already has an active or unresolved room")
            if conn.execute(
                    "SELECT 1 FROM game_rooms WHERE guild_id=? AND owner_id=? AND channel_id<>? LIMIT 1",
                    (guild_id, new_owner_id, channel_id),
            ).fetchone():
                raise RoomInstanceConflict("New owner already owns a game room")
            for table in ("smart_rooms", "temp_voices"):
                if conn.execute(
                        f"SELECT 1 FROM {table} WHERE guild_id=? AND owner_id=? LIMIT 1",  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                        (guild_id, new_owner_id),
                ).fetchone():
                    raise RoomInstanceConflict("New owner has a room in a legacy room system")

            old_reservations = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='game_room_reservations'",
            ).fetchone()
            if require_legacy_reservation and not tracked and not old_reservations:
                raise RoomInstanceConflict("Legacy room reservation ledger is unavailable")
            if old_reservations:
                if conn.execute(
                        "SELECT 1 FROM game_room_reservations WHERE guild_id=? "
                        "AND state IN ('reserved','unknown') LIMIT 1", (guild_id,),
                ).fetchone():
                    raise RoomInstanceConflict("A legacy room-create outcome requires review")
            legacy_guards = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='game_room_creation_guards'",
            ).fetchone()
            if legacy_guards and conn.execute(
                    "SELECT 1 FROM game_room_creation_guards WHERE guild_id=? LIMIT 1",
                    (guild_id,),
            ).fetchone():
                raise RoomInstanceConflict("A legacy room-create guard requires review")
            if old_reservations:
                by_channel = conn.execute(
                    "SELECT game_id,state,attempt_nonce,channel_id FROM game_room_reservations "
                    "WHERE guild_id=? AND channel_id=?", (guild_id, channel_id),
                ).fetchall()
                if tracked:
                    if by_channel:
                        raise RoomInstanceConflict("Tracked room also has a legacy reservation")
                else:
                    import game_room_identity

                    legacy_game_id = game_room_identity.identify(room[1])
                    legacy_by_game = (conn.execute(
                        "SELECT game_id,state,attempt_nonce,channel_id FROM game_room_reservations "
                        "WHERE guild_id=? AND game_id=?", (guild_id, legacy_game_id),
                    ).fetchall() if legacy_game_id is not None else [])
                    if not legacy_by_game:
                        if require_legacy_reservation or by_channel:
                            raise RoomInstanceConflict(
                                "Legacy game room requires a reviewed reservation")
                    elif (len(legacy_by_game) != 1 or len(by_channel) != 1
                          or legacy_by_game[0] != by_channel[0]
                          or legacy_by_game[0][0] != legacy_game_id
                          or legacy_by_game[0][1] != "recorded"
                          or legacy_by_game[0][2] is None
                          or not _NONCE_RE.fullmatch(legacy_by_game[0][2])
                          or legacy_by_game[0][3] != channel_id):
                        raise RoomInstanceConflict(
                            "Legacy game reservation does not match the room")
                    if legacy_game_id is None and (require_legacy_reservation or by_channel):
                        raise RoomInstanceConflict(
                            "Legacy game identity requires manual review")
                    if legacy_game_id is not None and legacy_by_game:
                        owner_lock_table = conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='game_room_owner_reservations'",
                        ).fetchone()
                        if owner_lock_table and conn.execute(
                                "SELECT 1 FROM game_room_owner_reservations "
                                "WHERE guild_id=? AND game_id=? LIMIT 1",
                                (guild_id, legacy_game_id),
                        ).fetchone():
                            raise RoomInstanceConflict(
                                "Legacy game owner reservation requires review")
                        create_guard_table = conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='game_room_creation_guards'",
                        ).fetchone()
                        if create_guard_table and conn.execute(
                                "SELECT 1 FROM game_room_creation_guards "
                                "WHERE guild_id=? AND game_id=? LIMIT 1",
                                (guild_id, legacy_game_id),
                        ).fetchone():
                            raise RoomInstanceConflict(
                                "Legacy game-create guard requires review")
            old_cleanup_attempts = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='game_room_cleanup_attempts'",
            ).fetchone()
            if old_cleanup_attempts and conn.execute(
                    "SELECT 1 FROM game_room_cleanup_attempts "
                    "WHERE guild_id=? AND channel_id=? LIMIT 1",
                    (guild_id, channel_id),
            ).fetchone():
                raise RoomInstanceConflict("Room cleanup is pending")
            old_owner_locks = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='game_room_owner_reservations'",
            ).fetchone()
            if old_owner_locks and conn.execute(
                    "SELECT 1 FROM game_room_owner_reservations WHERE guild_id=? AND owner_id=? LIMIT 1",
                    (guild_id, new_owner_id),
            ).fetchone():
                raise RoomInstanceConflict("New owner has an unresolved legacy reservation")

            changed_room = conn.execute(
                "UPDATE game_rooms SET owner_id=? WHERE guild_id=? AND channel_id=? AND owner_id=?",
                (new_owner_id, guild_id, channel_id, old_owner_id),
            ).rowcount
            if changed_room != 1:
                raise RoomInstanceConflict("Room changed during owner transfer")
            if tracked:
                changed_intent = conn.execute(
                    "UPDATE room_instance_intents SET owner_id=?,updated_at=? "
                    "WHERE guild_id=? AND owner_id=? AND channel_id=? "
                    "AND attempt_nonce=? AND state='recorded'",
                    (new_owner_id, now, guild_id, old_owner_id, channel_id, old_intent[1]),
                ).rowcount
                if changed_intent != 1:
                    raise RoomInstanceConflict("Room intent changed during owner transfer")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def transfer_legacy_owner(path: str, guild_id: int, room_system: str,
                          resource_id: int, old_owner_id: int,
                          new_owner_id: int) -> None:
    """Transfer an old smart/temp room without bypassing the shared owner cap."""
    resource_columns = {"smart_rooms": "category_id", "temp_voices": "channel_id"}
    resource_column = resource_columns.get(room_system)
    _identity(guild_id, old_owner_id)
    _identity(guild_id, new_owner_id)
    if (resource_column is None or type(resource_id) is not int or resource_id <= 0
            or old_owner_id == new_owner_id):
        if (resource_column is not None and type(resource_id) is int and resource_id > 0
                and old_owner_id == new_owner_id):
            return
        raise ValueError("Invalid legacy room transfer")
    now = time.time()
    if not math.isfinite(now) or now <= 0:
        raise ValueError("Invalid system clock")

    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            source = conn.execute(
                f"SELECT owner_id FROM {room_system} WHERE guild_id=? AND {resource_column}=?",  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                (guild_id, resource_id),
            ).fetchone()
            if source != (old_owner_id,):
                raise RoomInstanceConflict("Legacy room owner changed before transfer")
            smart_intent = None
            if room_system == "smart_rooms":
                by_owner = conn.execute(
                    "SELECT owner_id,attempt_nonce,state,channel_id FROM room_instance_intents "
                    "WHERE guild_id=? AND owner_id=?", (guild_id, old_owner_id),
                ).fetchone()
                by_resource = conn.execute(
                    "SELECT owner_id,attempt_nonce,state,channel_id FROM room_instance_intents "
                    "WHERE guild_id=? AND channel_id=?", (guild_id, resource_id),
                ).fetchone()
                if by_owner is not None or by_resource is not None:
                    if (by_owner is None or by_resource is None or by_owner != by_resource
                            or by_owner[3] != resource_id or by_owner[2] != "recorded"):
                        raise RoomInstanceConflict(
                            "Smart-room owner intent is conflicting, deleting, or unresolved")
                    smart_intent = by_owner
            if room_system == "temp_voices":
                delete_ledger = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='temp_voice_delete_intents'",
                ).fetchone()
                if delete_ledger and conn.execute(
                        "SELECT 1 FROM temp_voice_delete_intents WHERE guild_id=? "
                        "AND channel_id=? AND state IN ('dispatching','unknown','deleted') LIMIT 1",
                        (guild_id, resource_id),
                ).fetchone():
                    raise RoomInstanceConflict(
                        "Temporary voice deletion is in progress or unresolved")

            if conn.execute(
                    "SELECT 1 FROM room_instance_intents WHERE guild_id=? AND owner_id=? LIMIT 1",
                    (guild_id, new_owner_id),
            ).fetchone():
                raise RoomInstanceConflict("New owner already has an active or unresolved room")
            for table in ("game_rooms", "smart_rooms", "temp_voices"):
                if conn.execute(
                        f"SELECT 1 FROM {table} WHERE guild_id=? AND owner_id=? LIMIT 1",  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                        (guild_id, new_owner_id),
                ).fetchone():
                    raise RoomInstanceConflict("New owner already owns a room in another system")

            old_reservations = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='game_room_reservations'",
            ).fetchone()
            if old_reservations and conn.execute(
                    "SELECT 1 FROM game_room_reservations WHERE guild_id=? "
                    "AND state IN ('reserved','unknown') LIMIT 1", (guild_id,),
            ).fetchone():
                raise RoomInstanceConflict("A legacy room-create outcome requires review")
            legacy_guards = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='game_room_creation_guards'",
            ).fetchone()
            if legacy_guards and conn.execute(
                    "SELECT 1 FROM game_room_creation_guards WHERE guild_id=? LIMIT 1",
                    (guild_id,),
            ).fetchone():
                raise RoomInstanceConflict("A legacy room-create guard requires review")
            owner_locks = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='game_room_owner_reservations'",
            ).fetchone()
            if owner_locks and conn.execute(
                    "SELECT 1 FROM game_room_owner_reservations "
                    "WHERE guild_id=? AND owner_id=? LIMIT 1",
                    (guild_id, new_owner_id),
            ).fetchone():
                raise RoomInstanceConflict("New owner has an unresolved legacy reservation")

            changed = conn.execute(
                f"UPDATE {room_system} SET owner_id=? WHERE guild_id=? "  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                f"AND {resource_column}=? AND owner_id=?",
                (new_owner_id, guild_id, resource_id, old_owner_id),
            ).rowcount
            if changed != 1:
                raise RoomInstanceConflict("Legacy room changed during owner transfer")
            if smart_intent is not None:
                changed_intent = conn.execute(
                    "UPDATE room_instance_intents SET owner_id=?,updated_at=? "
                    "WHERE guild_id=? AND owner_id=? AND channel_id=? "
                    "AND attempt_nonce=? AND state='recorded'",
                    (new_owner_id, now, guild_id, old_owner_id, resource_id, smart_intent[1]),
                ).rowcount
                if changed_intent != 1:
                    raise RoomInstanceConflict("Smart-room intent changed during owner transfer")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def for_channel(path: str, guild_id: int, channel_id: int) -> dict | None:
    if type(guild_id) is not int or guild_id <= 0 or type(channel_id) is not int or channel_id <= 0:
        raise ValueError("Invalid room identity")
    with closing(_connect(path)) as conn:
        _required_schema(conn)
        row = conn.execute(
            "SELECT owner_id,attempt_nonce,game,state,channel_id FROM room_instance_intents "
            "WHERE guild_id=? AND channel_id=?", (guild_id, channel_id)
        ).fetchone()
    if row is None:
        return None
    return {"guild_id": guild_id, "owner_id": row[0], "attempt_nonce": row[1],
            "game": row[2], "state": row[3], "channel_id": row[4]}


def identity_change_status(path: str, guild_id: int, owner_id: int, channel_id: int) -> bool | None:
    """Check an instance's current identity and conflicting legacy fences, read-only.

    None means no instance exists for this channel (callers must use legacy guards).
    This snapshot is not a distributed lock over a subsequent Discord edit.
    """
    _identity(guild_id, owner_id)
    if type(channel_id) is not int or channel_id <= 0:
        raise ValueError("Invalid room channel")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN")
        _required_schema(conn)
        row = conn.execute(
            "SELECT owner_id,state FROM room_instance_intents WHERE guild_id=? AND channel_id=?",
            (guild_id, channel_id)).fetchone()
        if row is None:
            # An owner with a different or pending instance cannot be treated as
            # an unfenced legacy room before editing Discord.
            owner_intent = conn.execute(
                "SELECT 1 FROM room_instance_intents WHERE guild_id=? AND owner_id=?",
                (guild_id, owner_id)).fetchone()
            return False if owner_intent is not None else None
        if row != (owner_id, "recorded"):
            return False
        room = conn.execute("SELECT owner_id FROM game_rooms WHERE guild_id=? AND channel_id=?",
                            (guild_id, channel_id)).fetchone()
        if room != (owner_id,):
            return False
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        checks = (
            ("game_room_reservations", "guild_id=? AND (channel_id=? OR state IN ('reserved','unknown'))", (guild_id, channel_id)),
            ("game_room_owner_reservations", "guild_id=? AND owner_id=?", (guild_id, owner_id)),
            ("game_room_creation_guards", "guild_id=?", (guild_id,)),
            ("game_room_cleanup_attempts", "guild_id=? AND channel_id=?", (guild_id, channel_id)),
        )
        for table, condition, args in checks:
            if table in tables and conn.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1", args).fetchone():  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                return False
        return True


def prepare_delete(path: str, guild_id: int, channel_id: int, owner_id: int) -> str:
    """Fence a known room before Discord deletion; uncertain states are never retried."""
    _identity(guild_id, owner_id)
    if type(channel_id) is not int or channel_id <= 0:
        raise ValueError("Invalid room channel")
    now = time.time()
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            row = conn.execute(
                "SELECT attempt_nonce,state FROM room_instance_intents "
                "WHERE guild_id=? AND owner_id=? AND channel_id=?", (guild_id, owner_id, channel_id)
            ).fetchone()
            room = conn.execute(
                "SELECT owner_id FROM game_rooms WHERE guild_id=? AND channel_id=?",
                (guild_id, channel_id),
            ).fetchone()
            if row is None or room != (owner_id,):
                raise RoomInstanceConflict("Room and owner ledger do not match")
            if row[1] != "recorded":
                raise RoomInstanceConflict("Room deletion is already uncertain or in progress")
            changed = conn.execute(
                "UPDATE room_instance_intents SET state='deleting',updated_at=? "
                "WHERE guild_id=? AND owner_id=? AND channel_id=? AND attempt_nonce=? AND state='recorded'",
                (now, guild_id, owner_id, channel_id, row[0]),
            ).rowcount
            if changed != 1:
                raise RoomInstanceConflict("Room changed before deletion")
            conn.commit()
            return row[0]
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def mark_delete_unknown(path: str, guild_id: int, owner_id: int, channel_id: int,
                        attempt: str) -> None:
    _identity(guild_id, owner_id)
    if type(channel_id) is not int or channel_id <= 0:
        raise ValueError("Invalid room channel")
    attempt = _nonce(attempt)
    now = time.time()
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            changed = conn.execute(
                "UPDATE room_instance_intents SET state='delete_unknown',updated_at=? "
                "WHERE guild_id=? AND owner_id=? AND channel_id=? AND attempt_nonce=? AND state='deleting'",
                (now, guild_id, owner_id, channel_id, attempt),
            ).rowcount
            if changed != 1:
                raise RoomInstanceConflict("Room-delete outcome changed")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def record_deleted(path: str, guild_id: int, owner_id: int, channel_id: int,
                   attempt: str) -> None:
    """Release the owner lock only after Discord acknowledged deletion."""
    _identity(guild_id, owner_id)
    if type(channel_id) is not int or channel_id <= 0:
        raise ValueError("Invalid room channel")
    attempt = _nonce(attempt)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            intent = conn.execute(
                "SELECT state,attempt_nonce FROM room_instance_intents "
                "WHERE guild_id=? AND owner_id=? AND channel_id=?", (guild_id, owner_id, channel_id)
            ).fetchone()
            if intent not in (("deleting", attempt),):
                raise RoomInstanceConflict("Room-delete intent is not confirmed")
            removed = conn.execute(
                "DELETE FROM game_rooms WHERE guild_id=? AND channel_id=? AND owner_id=?",
                (guild_id, channel_id, owner_id),
            ).rowcount
            unlocked = conn.execute(
                "DELETE FROM room_instance_intents WHERE guild_id=? AND owner_id=? "
                "AND channel_id=? AND attempt_nonce=? AND state='deleting'",
                (guild_id, owner_id, channel_id, attempt),
            ).rowcount
            if removed != 1 or unlocked != 1:
                raise RoomInstanceConflict("Room changed during confirmed deletion")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def prepare_smart_delete(path: str, guild_id: int, category_id: int,
                         owner_id: int) -> str:
    """Persist or resume a confirmed smart-room deletion before Discord I/O.

    A smart room spans a category and multiple channels, so the category ID is
    its stable resource key in the shared owner-intent ledger. Retried deletes
    reuse the nonce and remain fenced; only a recent in-progress attempt is
    rejected as concurrent. A stale ``deleting`` state can be resumed after a
    process crash, while an unknown outcome is rechecked by the Discord caller.
    """
    _identity(guild_id, owner_id)
    if type(category_id) is not int or category_id <= 0:
        raise ValueError("Invalid smart-room category")
    now = time.time()
    if not math.isfinite(now) or now <= 0:
        raise ValueError("Invalid system clock")
    attempt = secrets.token_hex(16)

    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            source = conn.execute(
                "SELECT owner_id,game FROM smart_rooms WHERE guild_id=? AND category_id=?",
                (guild_id, category_id),
            ).fetchone()
            if source is None or source[0] != owner_id:
                raise RoomInstanceConflict("Smart room owner or record changed before deletion")

            by_owner = conn.execute(
                "SELECT owner_id,attempt_nonce,state,channel_id FROM room_instance_intents "
                "WHERE guild_id=? AND owner_id=?", (guild_id, owner_id),
            ).fetchone()
            by_resource = conn.execute(
                "SELECT owner_id,attempt_nonce,state,channel_id FROM room_instance_intents "
                "WHERE guild_id=? AND channel_id=?", (guild_id, category_id),
            ).fetchone()
            if by_owner is not None or by_resource is not None:
                if (by_owner is None or by_resource is None or by_owner != by_resource
                        or by_owner[0] != owner_id or by_owner[3] != category_id
                        or by_owner[2] not in ("recorded", "deleting", "delete_unknown")):
                    raise RoomInstanceConflict("Smart room has a conflicting owner or delete intent")
                nonce = by_owner[1]
                if by_owner[2] == "deleting":
                    updated = conn.execute(
                        "SELECT updated_at FROM room_instance_intents "
                        "WHERE guild_id=? AND owner_id=? AND attempt_nonce=?",
                        (guild_id, owner_id, nonce),
                    ).fetchone()
                    if (updated is None or type(updated[0]) not in (int, float)
                            or not math.isfinite(updated[0]) or now - updated[0] < 300):
                        raise RoomInstanceConflict("Smart-room deletion is already in progress")
                changed = conn.execute(
                    "UPDATE room_instance_intents SET state='deleting',updated_at=? "
                    "WHERE guild_id=? AND owner_id=? AND attempt_nonce=? "
                    "AND channel_id=? AND state IN ('recorded','deleting','delete_unknown')",
                    (now, guild_id, owner_id, nonce, category_id),
                ).rowcount
                if changed != 1:
                    raise RoomInstanceConflict("Smart-room delete intent changed")
                conn.commit()
                return nonce

            # A legacy smart room may predate the shared intent table's use for
            # this resource. Create a durable fence before attempting any delete.
            try:
                conn.execute(
                    "INSERT INTO room_instance_intents "
                    "(guild_id,owner_id,attempt_nonce,game,state,channel_id,created_at,updated_at) "
                    "VALUES (?,?,?,?, 'deleting',?,?,?)",
                    (guild_id, owner_id, attempt, "legacy-smart-room", category_id, now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise RoomInstanceConflict("Smart-room delete intent conflicts with another room") from exc
            conn.commit()
            return attempt
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def record_smart_deleted(path: str, guild_id: int, category_id: int,
                         owner_id: int, attempt: str) -> None:
    """Atomically release a smart-room record and owner fence after verification."""
    _identity(guild_id, owner_id)
    if type(category_id) is not int or category_id <= 0:
        raise ValueError("Invalid smart-room category")
    attempt = _nonce(attempt)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            intent = conn.execute(
                "SELECT state,attempt_nonce FROM room_instance_intents "
                "WHERE guild_id=? AND owner_id=? AND channel_id=?",
                (guild_id, owner_id, category_id),
            ).fetchone()
            if intent != ("deleting", attempt):
                raise RoomInstanceConflict("Smart-room deletion is not confirmed")
            removed = conn.execute(
                "DELETE FROM smart_rooms WHERE guild_id=? AND category_id=? AND owner_id=?",
                (guild_id, category_id, owner_id),
            ).rowcount
            unlocked = conn.execute(
                "DELETE FROM room_instance_intents WHERE guild_id=? AND owner_id=? "
                "AND channel_id=? AND attempt_nonce=? AND state='deleting'",
                (guild_id, owner_id, category_id, attempt),
            ).rowcount
            if removed != 1 or unlocked != 1:
                raise RoomInstanceConflict("Smart room changed during confirmed deletion")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def audit(path: str, guild_id: int, *, limit: int = 200) -> tuple[dict, list[dict], bool]:
    """Read-only bounded room-intent health summary; no channel/cache claims.

    إصلاح M27: العدادات تُحسب بتجميع COUNT كامل للسيرفر لا من عينة مقطوعة؛
    قائمة الصفوف المعروضة تبقى عينة مقيدة بـ ``limit`` مع وسم القطع.
    """
    if type(guild_id) is not int or guild_id <= 0 or type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("Invalid audit request")
    with closing(_connect(path)) as conn:
        _required_schema(conn)
        rows = conn.execute(
            "SELECT owner_id,game,state,channel_id,created_at,updated_at "
            "FROM room_instance_intents WHERE guild_id=? ORDER BY updated_at DESC LIMIT ?",
            (guild_id, limit + 1),
        ).fetchall()
        counts = {state: 0 for state in (
            "reserved", "dispatching", "unknown", "recorded", "deleting", "delete_unknown")}
        for state, total in conn.execute(
                "SELECT state, COUNT(*) FROM room_instance_intents "
                "WHERE guild_id=? GROUP BY state", (guild_id,)).fetchall():
            if state in counts:
                counts[state] = int(total)
    truncated = len(rows) > limit
    rows = rows[:limit]
    return counts, [
        {"owner_id": row[0], "game": row[1], "state": row[2], "channel_id": row[3],
         "created_at": row[4], "updated_at": row[5]}
        for row in rows if row[2] != "recorded"
    ], truncated


def pending_intents(path: str, guild_id: int, *,
                    states: tuple[str, ...] = _PENDING_STATES,
                    older_than: float | None = None,
                    now: float | None = None,
                    limit: int = 200) -> list[dict]:
    """Read-only bounded list of pending create intents for one guild.

    ``older_than`` (seconds) filters on ``updated_at`` so callers can target
    intents stuck since their last transition. No Discord I/O and no claims.
    """
    if type(guild_id) is not int or guild_id <= 0:
        raise ValueError("Invalid guild")
    if (not isinstance(states, tuple) or not states
            or any(state not in _PENDING_STATES for state in states)):
        raise ValueError("Invalid pending states")
    if older_than is not None and (type(older_than) is not int
                                   and type(older_than) is not float or older_than <= 0):
        raise ValueError("Invalid stale age")
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("Invalid pending limit")
    if now is None:
        now = time.time()
    if type(now) not in (int, float) or not math.isfinite(now) or now <= 0:
        raise ValueError("Invalid system clock")
    placeholders = ",".join("?" for _ in states)
    with closing(_connect(path)) as conn:
        _required_schema(conn)
        rows = conn.execute(
            f"SELECT owner_id,attempt_nonce,game,state,channel_id,created_at,updated_at "  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
            f"FROM room_instance_intents WHERE guild_id=? AND state IN ({placeholders}) "
            f"ORDER BY updated_at LIMIT ?",
            (guild_id, *states, limit),
        ).fetchall()
    out = []
    for owner_id, nonce, game, state, channel_id, created_at, updated_at in rows:
        if older_than is not None:
            if type(updated_at) not in (int, float) or not math.isfinite(updated_at):
                continue
            if now - updated_at < older_than:
                continue
        out.append({"owner_id": owner_id, "attempt_nonce": nonce, "game": game,
                    "state": state, "channel_id": channel_id,
                    "created_at": created_at, "updated_at": updated_at})
        if len(out) >= limit:
            break
    return out


def release_stuck_intent(path: str, guild_id: int, owner_id: int,
                         attempt_nonce: str) -> None:
    """حذف نية إنشاء عالقة (reserved/dispatching/unknown) بعد أن يؤكد المستدعي غياب القناة حيًا.

    النتائج المؤكدة فقط (recorded/deleting/delete_unknown) لا تُمس هنا أبدًا؛
    مسار الحذف الموثّق هو المسار الوحيد لتحريرها. أي تغيير متزامن يفشل العملية كاملة.
    """
    key = _identity(guild_id, owner_id)
    attempt_nonce = _nonce(attempt_nonce)
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _required_schema(conn)
            row = conn.execute(
                "SELECT state FROM room_instance_intents "
                "WHERE guild_id=? AND owner_id=? AND attempt_nonce=?",
                (*key, attempt_nonce),
            ).fetchone()
            if row is None or row[0] not in _PENDING_STATES:
                raise RoomInstanceConflict("Intent is missing or its outcome is already certain")
            changed = conn.execute(
                "DELETE FROM room_instance_intents WHERE guild_id=? AND owner_id=? "
                "AND attempt_nonce=? AND state IN ('reserved','dispatching','unknown')",
                (*key, attempt_nonce),
            ).rowcount
            if changed != 1:
                raise RoomInstanceConflict("Intent changed during release")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


__all__ = [
    "RoomInstanceConflict", "reserve", "begin_create", "mark_create_unknown",
    "record_created", "transfer_owner", "transfer_legacy_owner", "for_channel", "prepare_delete",
    "mark_delete_unknown", "record_deleted", "prepare_smart_delete",
    "record_smart_deleted", "audit", "pending_intents", "release_stuck_intent",
]
