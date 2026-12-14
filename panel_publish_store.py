"""Transactional panel publication ledger. The migration is deliberately manual.

No Discord operations occur here. Pending and completed rows are never deleted by
this module: a crash/unknown outcome must not automatically permit a second send.
Call these blocking functions via asyncio.to_thread from asynchronous code.
"""
import json
import os
import re
import sqlite3
from contextlib import closing
from urllib.parse import quote

_ROLE_KEYS = ("roles_countries", "roles_ranks", "roles_alerts")


def _connect(path):
    if not isinstance(path, str) or not path or path == ":memory:":
        raise ValueError("An explicit existing database path is required")
    uri = "file:" + quote(os.path.abspath(path), safe="/") + "?mode=rw"
    return sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)


def _read_cfg(conn, guild_id):
    row = conn.execute("SELECT data FROM guild_cfg WHERE guild_id=?", (guild_id,)).fetchone()
    cfg = json.loads(row[0]) if row else {}
    if not isinstance(cfg, dict) or not isinstance(cfg.get("panels", {}), dict):
        raise TypeError("Invalid guild panel configuration")
    return cfg


def _reference(panels, key):
    if key in _ROLE_KEYS:
        roles = panels.get("roles_multi") or []
        if not isinstance(roles, (list, tuple)):
            raise TypeError("Invalid role panel records")
        channels = panels.get("roles_multi_channels", [])
        if not isinstance(channels, (list, tuple)):
            raise TypeError("Invalid role panel channels")
        index = _ROLE_KEYS.index(key)
        message_id = roles[index] if index < len(roles) else None
        if not message_id:
            return None
        channel_id = channels[index] if index < len(channels) else None
        return (channel_id or None, message_id)
    entry = panels.get(key)
    if entry is not None and not isinstance(entry, dict):
        raise ValueError("Invalid panel record")
    return (entry.get("ch"), entry.get("msg")) if entry else None


def _has_ref(key, ref):
    return bool(ref and ref[1])


def _store_ref(cfg, key, channel_id, message_id):
    panels = cfg.setdefault("panels", {})
    used = [item.get("msg") for name, item in panels.items() if name != key and isinstance(item, dict)]
    roles = panels.get("roles_multi") or []
    if not isinstance(roles, (list, tuple)):
        raise TypeError("Invalid role panel records")
    used.extend(value for i, value in enumerate(roles)
                if key not in _ROLE_KEYS or i != _ROLE_KEYS.index(key))
    if message_id in used:
        raise RuntimeError("Message is already tracked by another panel")
    if key in _ROLE_KEYS:
        index = _ROLE_KEYS.index(key)
        roles = list(roles)
        while len(roles) <= index:
            roles.append(0)
        roles[index] = message_id
        panels["roles_multi"] = roles
        channels = panels.get("roles_multi_channels", [])
        if not isinstance(channels, (list, tuple)):
            raise TypeError("Invalid role panel channels")
        channels = list(channels)
        while len(channels) <= index:
            channels.append(0)
        channels[index] = channel_id
        panels["roles_multi_channels"] = channels
        hashes = panels.get("roles_multi_hashes") or []
        if not isinstance(hashes, (list, tuple)):
            raise ValueError("Invalid role panel fingerprints")
        hashes = list(hashes)
        while len(hashes) <= index:
            hashes.append("")
        hashes[index] = ""
        panels["roles_multi_hashes"] = hashes
    else:
        panels[key] = {"ch": channel_id, "msg": message_id, "hash": "", "img_sha": ""}


def _save_cfg(conn, guild_id, cfg):
    conn.execute("INSERT INTO guild_cfg (guild_id, data) VALUES (?, ?) "
                 "ON CONFLICT(guild_id) DO UPDATE SET data=excluded.data",
                 (guild_id, json.dumps(cfg, ensure_ascii=False)))


def reserve(path, guild_id, key, channel_id, expected_ref, attempt_marker):
    """Atomically reserve one send; fail closed if table, config or reservation is unsafe."""
    if not re.fullmatch(r"[0-9a-f]{32}", attempt_marker):
        raise ValueError("Invalid publication marker")
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cfg = _read_cfg(conn, guild_id)
            ref = _reference(cfg.get("panels", {}), key)
            if ref != expected_ref or _has_ref(key, ref):
                raise RuntimeError("Panel reference changed or already exists")
            legacy = cfg.get("panel_publish_pending", {})
            if not isinstance(legacy, dict) or key in legacy:
                raise RuntimeError("Unresolved legacy publication")
            conn.execute("INSERT INTO panel_publish_attempts "
                         "(guild_id,panel_key,channel_id,status,message_id,attempt_marker) "
                         "VALUES (?,?,?,'pending',NULL,?)",
                         (guild_id, key, channel_id, attempt_marker))
            conn.execute("COMMIT")
        except BaseException:
            # [إصلاح F-12] ROLLBACK المباشر بلا معاملة نشطة يرفع OperationalError
            # ويغطي الخطأ الأصلي — الفحص أولًا يجعل التراجع آمنًا في كل المسارات.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def record_sent(path, guild_id, key, channel_id, message_id, expected_ref, attempt_marker):
    """Atomically record a response or explicitly reconciled candidate; keep the ledger row."""
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT channel_id,status,message_id,attempt_marker FROM panel_publish_attempts "
                               "WHERE guild_id=? AND panel_key=?", (guild_id, key)).fetchone()
            cfg = _read_cfg(conn, guild_id)
            current_ref = _reference(cfg.get("panels", {}), key)
            recorded_ref = (channel_id, message_id)
            if row == (channel_id, "recorded", message_id, attempt_marker) and current_ref == recorded_ref:
                conn.execute("COMMIT")
                return
            if row != (channel_id, "pending", None, attempt_marker):
                raise RuntimeError("Publication reservation changed or is missing")
            if current_ref != expected_ref or _has_ref(key, current_ref):
                raise RuntimeError("Panel reference changed after send")
            _store_ref(cfg, key, channel_id, message_id)
            _save_cfg(conn, guild_id, cfg)
            conn.execute("UPDATE panel_publish_attempts SET status='recorded',message_id=? "
                         "WHERE guild_id=? AND panel_key=?", (message_id, guild_id, key))
            conn.execute("COMMIT")
        except BaseException:
            # [إصلاح F-12] ROLLBACK المباشر بلا معاملة نشطة يرفع OperationalError
            # ويغطي الخطأ الأصلي — الفحص أولًا يجعل التراجع آمنًا في كل المسارات.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def adopt(path, guild_id, key, channel_id, message_id, expected_ref):
    """Atomically recheck and store an approved candidate unless a send is unresolved."""
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cfg = _read_cfg(conn, guild_id)
            if _reference(cfg.get("panels", {}), key) != expected_ref:
                raise RuntimeError("Panel reference changed")
            legacy = cfg.get("panel_publish_pending", {})
            if not isinstance(legacy, dict) or key in legacy:
                raise RuntimeError("Legacy send outcome needs manual review")
            row = conn.execute("SELECT channel_id,status,message_id FROM panel_publish_attempts "
                               "WHERE guild_id=? AND panel_key=?", (guild_id, key)).fetchone()
            if row is None:
                conn.execute("INSERT INTO panel_publish_attempts "
                             "(guild_id,panel_key,channel_id,status,message_id) VALUES (?,?,?,'adopted',?)",
                             (guild_id, key, channel_id, message_id))
            elif row[1] == "pending" or row[0] != channel_id or row[2] != message_id:
                raise RuntimeError("Publication outcome is unresolved or differs from the approved message")
            _store_ref(cfg, key, channel_id, message_id)
            _save_cfg(conn, guild_id, cfg)
            conn.execute("COMMIT")
        except BaseException:
            # [إصلاح F-12] ROLLBACK المباشر بلا معاملة نشطة يرفع OperationalError
            # ويغطي الخطأ الأصلي — الفحص أولًا يجعل التراجع آمنًا في كل المسارات.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def get_attempt(path, guild_id, key):
    """Read status only; a missing database or migration remains an error."""
    with closing(_connect(path)) as conn:
        return conn.execute("SELECT channel_id,status,message_id,attempt_marker FROM panel_publish_attempts "
                            "WHERE guild_id=? AND panel_key=?", (guild_id, key)).fetchone()


def adopt_without_ledger(path, guild_id, key, channel_id, message_id, expected_ref):
    """Legacy-safe adoption only while the publication ledger is absent and publishing is disabled."""
    with closing(_connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                  "AND name='panel_publish_attempts'").fetchone()
            if exists:
                raise RuntimeError("Publication ledger appeared; retry with the ledger")
            cfg = _read_cfg(conn, guild_id)
            if _reference(cfg.get("panels", {}), key) != expected_ref:
                raise RuntimeError("Panel reference changed")
            legacy = cfg.get("panel_publish_pending", {})
            if not isinstance(legacy, dict) or key in legacy:
                raise RuntimeError("Legacy send outcome needs manual review")
            _store_ref(cfg, key, channel_id, message_id)
            _save_cfg(conn, guild_id, cfg)
            conn.execute("COMMIT")
        except BaseException:
            # [إصلاح F-12] ROLLBACK المباشر بلا معاملة نشطة يرفع OperationalError
            # ويغطي الخطأ الأصلي — الفحص أولًا يجعل التراجع آمنًا في كل المسارات.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
