# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════
#   bot.py — محرك بوت Clan of Brothers (النسخة الاحترافية)
#   البنية: config.py (الإعدادات) + SQLite (clan_brothers.db — WAL)
#   تخزن جداول SQLite الدائمة بيانات السيرفرات والأعضاء وXP والميزات،
#   بما فيها سجل إصدار MVP الدوري القابل للاستئناف.
# ════════════════════════════════════════════════════════════════

import asyncio
import gzip
import functools
import hashlib
import io
import json
import logging
import ssl
import sys
import urllib.parse
import urllib.request
import math
import os
import random
import secrets
import re
import sqlite3
import time
from datetime import timedelta, datetime, timezone
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import config as C
import main as update_recovery
import panel_publish_store
import game_room_identity
import game_room_reservations
import guild_content_settings
import streamer_audit
import safe_source_fetch
import content_outbox
import content_game_preferences
import migration_readiness
import runtime_health

log = logging.getLogger(__name__)


# لا يُشغّل مُحدّث الملفات أو التنزيل التلقائي قبل اختبار التكامل والموافقة الصريحة.
_AUTO_UPDATER_ENABLED = False
# النسخ الحالية خام أو gzip وليست مشفّرة، وقد تحذف نسخًا سابقة؛ لا تُفعّل قبل بديل مُتحقق.
_LEGACY_PLAINTEXT_BACKUP_ENABLED = False
# Automatic room cleanup is not safe until integration and recovery are verified.
_AUTO_ROOM_CLEANUP_ENABLED = False
# Administrative room-ledger import requires separately approved staging first.
_GAME_ROOM_BACKFILL_ENABLED = False
# The reservation-backed creation path requires reviewed migration and staging.
_GAME_ROOM_RESERVATIONS_ENABLED = False
# Legacy pending-offer retries cannot distinguish an uncertain successful send.
_LEGACY_FREE_GAME_PUBLISH_ENABLED = False


def _bootstrap_features_module():
    """توقف بأمان إن نقص ملف الميزات؛ لا تنزّل أو تستبدل كودًا عند الاستيراد."""
    fpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "features.py")
    if not os.path.isfile(fpath):
        raise FileNotFoundError("features.py missing; restore a verified project copy")


_bootstrap_features_module()
import features as F


def _format_outgoing_text(text: str) -> str:
    """يضبط اتجاه الرسائل الصادرة مع الحفاظ على حد Discord البالغ 2,000 حرف."""
    fixed = C.bidi_fix(text)
    return fixed if len(fixed) <= 2000 else text


def _format_outgoing_view(view) -> None:
    """يضبط اتجاه تسميات الأزرار والقوائم دون تجاوز حدود Discord."""
    if view is None:
        return
    try:
        items = getattr(view, "children", ()) or ()
    except (AttributeError, TypeError, ValueError):
        log.warning("Unable to read UI formatting properties")
        return
    for item in items:
        for attr, limit in (("label", 80), ("placeholder", 150)):
            try:
                value = getattr(item, attr, None)
            except (AttributeError, TypeError, ValueError):
                log.warning("Unable to read UI formatting property")
                continue
            if isinstance(value, str):
                fixed = C.bidi_fix(value)
                if len(fixed) <= limit:
                    try:
                        setattr(item, attr, fixed)
                    except (AttributeError, TypeError, ValueError):
                        log.warning("Unable to update UI formatting property")
        try:
            options = getattr(item, "options", ()) or ()
        except (AttributeError, TypeError, ValueError):
            log.warning("Unable to read UI formatting options")
            options = ()
        for option in options:
            for attr in ("label", "description"):
                try:
                    value = getattr(option, attr, None)
                except (AttributeError, TypeError, ValueError):
                    log.warning("Unable to read UI formatting option")
                    continue
                if isinstance(value, str):
                    fixed = C.bidi_fix(value)
                    if len(fixed) <= 100:
                        try:
                            setattr(option, attr, fixed)
                        except (AttributeError, TypeError, ValueError):
                            log.warning("Unable to update UI formatting option")


def _format_outgoing_modal(modal) -> None:
    """يضبط عنوان ونصوص حقول النماذج المنبثقة مع احترام حدود Discord."""
    if modal is None:
        return
    try:
        title = getattr(modal, "title", None)
        if isinstance(title, str):
            fixed = C.bidi_fix(title)
            if len(fixed) <= 45:
                modal.title = fixed
        children = getattr(modal, "children", ()) or ()
    except (AttributeError, TypeError, ValueError):
        log.warning("Unable to read UI formatting properties")
        return
    for item in children:
        if isinstance(item, discord.ui.Label):
            fixed_text = C.bidi_fix(item.text)
            if len(fixed_text) <= 45:
                item.text = fixed_text
            item = item.component
        for attr, limit in (("placeholder", 100),):
            try:
                value = getattr(item, attr, None)
            except (AttributeError, TypeError, ValueError):
                log.warning("Unable to read UI formatting property")
                continue
            if isinstance(value, str):
                fixed = C.bidi_fix(value)
                if len(fixed) <= limit:
                    try:
                        setattr(item, attr, fixed)
                    except (AttributeError, TypeError, ValueError):
                        log.warning("Unable to update UI formatting property")
        try:
            default = getattr(item, "default", None)
            max_length = int(getattr(item, "max_length", 4000) or 4000)
        except (AttributeError, TypeError, ValueError):
            log.warning("Unable to read UI formatting property")
            continue
        if isinstance(default, str):
            fixed_default = C.bidi_fix(default)
            if len(fixed_default) <= max_length:
                try:
                    item.default = fixed_default
                except (AttributeError, TypeError, ValueError):
                    log.warning("Unable to update UI formatting property")


def _install_outbound_bidi_formatting() -> None:
    """يطبّق تنسيق RTL/LTR مركزيًا على كل رسالة/إيمبد يرسلها أو يعدّلها البوت."""
    targets = (
        (discord.abc.Messageable, "send", 0),
        (discord.Webhook, "send", 0),
        (discord.Message, "edit", None),
        (discord.Webhook, "edit_message", None),
        (discord.InteractionResponse, "send_message", 0),
        (discord.InteractionResponse, "send_modal", None),
        (discord.InteractionResponse, "edit_message", None),
        (discord.Interaction, "edit_original_response", None),
    )
    for owner, method_name, content_pos in targets:
        original = getattr(owner, method_name, None)
        if original is None or getattr(original, "_cb_bidi_wrapped", False):
            continue

        @functools.wraps(original)
        async def _wrapped(self, *args, _original=original,
                           _content_pos=content_pos, _method_name=method_name, **kwargs):
            args = list(args)
            if (_content_pos is not None and len(args) > _content_pos
                    and isinstance(args[_content_pos], str)):
                args[_content_pos] = _format_outgoing_text(args[_content_pos])
            elif isinstance(kwargs.get("content"), str):
                kwargs["content"] = _format_outgoing_text(kwargs["content"])

            if _method_name == "send_modal":
                modal = args[0] if args else kwargs.get("modal")
                _format_outgoing_modal(modal)

            embed = kwargs.get("embed")
            if isinstance(embed, discord.Embed):
                C.bidi_fix_embed(embed)
            embeds = kwargs.get("embeds")
            if isinstance(embeds, (list, tuple)):
                for item in embeds:
                    if isinstance(item, discord.Embed):
                        C.bidi_fix_embed(item)
            _format_outgoing_view(kwargs.get("view"))
            return await _original(self, *args, **kwargs)

        _wrapped._cb_bidi_wrapped = True
        setattr(owner, method_name, _wrapped)


_install_outbound_bidi_formatting()

# ══════════════════════ قاعدة البيانات (SQLite — WAL) ══════════════════════
_db = sqlite3.connect(C.DB_FILE, timeout=15.0, check_same_thread=False)
_db.execute("PRAGMA journal_mode=WAL")
_db.execute("PRAGMA synchronous=NORMAL")
_db.execute("PRAGMA busy_timeout=15000")
_db.execute("PRAGMA temp_store=MEMORY")
_db.execute("PRAGMA cache_size=-16000")
_db.execute("""CREATE TABLE IF NOT EXISTS guild_cfg (
    guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL DEFAULT '{}')""")


def _migrate_mvp_period_schema(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(mvp_period_runs)")}
    if "announcement_channel_id" not in columns:
        db.execute(
            "ALTER TABLE mvp_period_runs ADD COLUMN announcement_channel_id INTEGER NOT NULL DEFAULT 0")
    if "legacy_reward_unknown" not in columns:
        db.execute(
            "ALTER TABLE mvp_period_runs ADD COLUMN legacy_reward_unknown INTEGER NOT NULL DEFAULT 0")
    if "channel_resolution_required" not in columns:
        db.execute(
            "ALTER TABLE mvp_period_runs ADD COLUMN channel_resolution_required INTEGER NOT NULL DEFAULT 0")
    # Open runs that have no recorded destination must not be allowed to dereference
    # channel ID 0. Pending/unattempted rows may bind the currently configured channel;
    # ambiguous in-flight rows require manual reconciliation instead.
    db.execute(
        "UPDATE mvp_period_runs SET channel_resolution_required=1 "
        "WHERE COALESCE(announcement_channel_id, 0)<=0 AND status IN ('pending', 'sending')")


_db.execute("""CREATE TABLE IF NOT EXISTS mvp_period_runs (
    guild_id INTEGER NOT NULL,
    period_kind TEXT NOT NULL CHECK (period_kind IN ('weekly', 'monthly')),
    period_key TEXT NOT NULL,
    winner_id INTEGER NOT NULL,
    points INTEGER NOT NULL,
    announcement_channel_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sending', 'sent', 'done')),
    message_id INTEGER,
    send_attempted_at REAL,
    lease_until REAL NOT NULL DEFAULT 0,
    reward_applied INTEGER NOT NULL DEFAULT 0,
    legacy_reward_unknown INTEGER NOT NULL DEFAULT 0,
    channel_resolution_required INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, period_kind, period_key))""")
_migrate_mvp_period_schema(_db)
_db.commit()
_db.execute("""CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL, reason TEXT NOT NULL,
    by_id INTEGER NOT NULL, created_at REAL NOT NULL)""")
_db.execute("""CREATE TABLE IF NOT EXISTS xp (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, xp INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS services (
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
    seller_id INTEGER NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
    price TEXT NOT NULL, contact TEXT NOT NULL,
    message_id INTEGER, channel_id INTEGER, created_at REAL NOT NULL)""")
_db.execute("""CREATE TABLE IF NOT EXISTS streamers (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    followers_role_id INTEGER, category_id INTEGER,
    ch_live INTEGER, ch_yt INTEGER, ch_fans INTEGER, ch_ideas INTEGER,
    live_until REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id))""")
_st_cols = {r[1] for r in _db.execute("PRAGMA table_info(streamers)")}
for _c, _ddl in (
    ("platforms", "ALTER TABLE streamers ADD COLUMN platforms TEXT NOT NULL DEFAULT '{}'"),
    ("is_live", "ALTER TABLE streamers ADD COLUMN is_live INTEGER NOT NULL DEFAULT 0"),
    ("auto_live", "ALTER TABLE streamers ADD COLUMN auto_live INTEGER NOT NULL DEFAULT 0"),
    ("live_platform", "ALTER TABLE streamers ADD COLUMN live_platform TEXT"),
    ("last_video_id", "ALTER TABLE streamers ADD COLUMN last_video_id TEXT"),
    ("theme_key", "ALTER TABLE streamers ADD COLUMN theme_key TEXT NOT NULL DEFAULT 'platform'"),
):
    if _c not in _st_cols:
        _db.execute(_ddl)
_db.commit()
_db.execute("""CREATE TABLE IF NOT EXISTS streamer_applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    ticket_channel_id INTEGER NOT NULL UNIQUE,
    channel_url TEXT NOT NULL,
    followers TEXT NOT NULL,
    platforms_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approving', 'approved', 'rejected', 'cancelled')),
    created_at REAL NOT NULL,
    reviewed_by INTEGER,
    reviewed_at REAL
)""")
_db.execute(
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_streamer_applications_one_pending "
    "ON streamer_applications(guild_id,user_id) WHERE status IN ('pending','approving')"
)
_db.commit()
_db.execute("""CREATE TABLE IF NOT EXISTS streamer_channels (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    kind TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (guild_id, user_id, platform, kind),
    UNIQUE (channel_id)
)""")
_db.execute("""CREATE TABLE IF NOT EXISTS streamer_platform_state (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    is_live INTEGER NOT NULL DEFAULT 0,
    auto_live INTEGER NOT NULL DEFAULT 0,
    live_until REAL NOT NULL DEFAULT 0,
    last_video_id TEXT,
    PRIMARY KEY (guild_id, user_id, platform)
)""")
# Migrate the former single-platform live state into a per-platform model so one
# creator can be live on Facebook and Kick simultaneously without suppressing either alert.
for _gid, _uid, _plats_json, _old_live, _old_auto, _old_plat, _old_until, _old_vid in _db.execute(
        "SELECT guild_id,user_id,platforms,is_live,auto_live,live_platform,live_until,last_video_id "
        "FROM streamers").fetchall():
    try:
        _platform_keys = json.loads(_plats_json or "{}")
    except Exception:
        _platform_keys = {}
    for _platform in _platform_keys:
        if _platform not in C.PLATFORM_META:
            continue
        _db.execute(
            "INSERT OR IGNORE INTO streamer_platform_state "
            "(guild_id,user_id,platform,is_live,auto_live,live_until,last_video_id) "
            "VALUES(?,?,?,?,?,?,?)",
            (_gid, _uid, _platform,
             int(bool(_old_live) and _old_plat == _platform),
             int(bool(_old_auto) and _old_plat == _platform),
             float(_old_until or 0) if _old_plat == _platform else 0,
             _old_vid if _platform == "youtube" else None),
        )
_db.commit()
_db.execute("""CREATE TABLE IF NOT EXISTS suggestions (
    guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL, thread_id INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    up_votes TEXT NOT NULL DEFAULT '[]', down_votes TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (guild_id, message_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS temp_voices (
    guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL, created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, channel_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS smart_rooms (
    guild_id INTEGER NOT NULL, category_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL, voice_ids TEXT NOT NULL DEFAULT '[]',
    owner_id INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT 'game',
    game TEXT NOT NULL DEFAULT '', limit_n INTEGER NOT NULL DEFAULT 0,
    locked INTEGER NOT NULL DEFAULT 0, peak INTEGER NOT NULL DEFAULT 0,
    card_id INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, category_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS invite_cache (
    guild_id INTEGER NOT NULL, code TEXT NOT NULL, uses INTEGER DEFAULT 0,
    inviter_id INTEGER DEFAULT 0,
    PRIMARY KEY (guild_id, code))""")
_db.execute("""CREATE TABLE IF NOT EXISTS invite_stats (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, uses INTEGER DEFAULT 0,
    PRIMARY KEY (guild_id, user_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS personal_invites (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    code TEXT NOT NULL, message_id INTEGER NOT NULL DEFAULT 0,
    channel_id INTEGER NOT NULL DEFAULT 0, tier TEXT NOT NULL DEFAULT 'member',
    total_joins INTEGER NOT NULL DEFAULT 0, real_joins INTEGER NOT NULL DEFAULT 0,
    left_joins INTEGER NOT NULL DEFAULT 0, fake_joins INTEGER NOT NULL DEFAULT 0,
    milestone_awarded INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS invite_members (
    guild_id INTEGER NOT NULL, member_id INTEGER NOT NULL,
    inviter_id INTEGER NOT NULL, code TEXT NOT NULL DEFAULT '',
    joined_at REAL NOT NULL DEFAULT 0,
    is_left INTEGER NOT NULL DEFAULT 0, is_fake INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, member_id))""")
_db.execute("CREATE INDEX IF NOT EXISTS idx_personal_invites_code ON personal_invites(guild_id, code)")
_db.execute("CREATE INDEX IF NOT EXISTS idx_invite_members_inviter ON invite_members(guild_id, inviter_id)")
_db.execute("CREATE INDEX IF NOT EXISTS idx_warnings_guild_user ON warnings(guild_id, user_id)")
_db.execute("""CREATE TABLE IF NOT EXISTS trusted_staff_roles (
    guild_id INTEGER NOT NULL,
    role_name TEXT NOT NULL,
    role_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, role_name),
    UNIQUE (guild_id, role_id)
)""")
_db.execute("""CREATE TABLE IF NOT EXISTS xp_month (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, month TEXT NOT NULL,
    xp INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id, month))""")
_db.execute("""CREATE TABLE IF NOT EXISTS xp_week (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, week TEXT NOT NULL,
    xp INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id, week))""")
_db.execute("""CREATE TABLE IF NOT EXISTS member_history (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    first_joined_at REAL NOT NULL, join_count INTEGER NOT NULL DEFAULT 1,
    last_left_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS welcome_greets (
    guild_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
    greeter_id INTEGER NOT NULL, day_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, msg_id, greeter_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS intro_done (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, user_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS daily_streak (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    last_claim TEXT NOT NULL DEFAULT '', streak INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS vouches (
    guild_id INTEGER NOT NULL, service_id INTEGER NOT NULL,
    seller_id INTEGER NOT NULL, buyer_id INTEGER NOT NULL,
    stars INTEGER NOT NULL, created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, service_id, buyer_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS profanity_strikes (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    strikes INTEGER NOT NULL DEFAULT 0,
    last_offense REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS shop_deals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL, service_id INTEGER NOT NULL DEFAULT 0,
    buyer_id INTEGER NOT NULL, seller_id INTEGER NOT NULL DEFAULT 0,
    details TEXT NOT NULL DEFAULT '', price TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    buyer_ok INTEGER NOT NULL DEFAULT 0, seller_ok INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL)""")
_db.execute("""CREATE TABLE IF NOT EXISTS game_rooms (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL,
    game TEXT NOT NULL DEFAULT 'General',
    emoji TEXT NOT NULL DEFAULT '🌐',
    mode TEXT NOT NULL DEFAULT 'general',
    limit_n INTEGER NOT NULL DEFAULT 0,
    locked INTEGER NOT NULL DEFAULT 0,
    name_pinned INTEGER NOT NULL DEFAULT 0,
    status_text TEXT NOT NULL DEFAULT '',
    panel_msg_id INTEGER NOT NULL DEFAULT 0,
    lfg_msg_id INTEGER NOT NULL DEFAULT 0,
    lfg_channel_id INTEGER NOT NULL DEFAULT 0,
    permitted_ids TEXT NOT NULL DEFAULT '[]',
    blocked_ids TEXT NOT NULL DEFAULT '[]',
    peak INTEGER NOT NULL DEFAULT 0,
    joined_ever INTEGER NOT NULL DEFAULT 0,
    empty_since REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL)""")
_db.execute("""CREATE TABLE IF NOT EXISTS game_room_presets (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    game TEXT NOT NULL DEFAULT 'General',
    emoji TEXT NOT NULL DEFAULT '🌐',
    mode TEXT NOT NULL DEFAULT 'squad',
    status_text TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, user_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS applied_updates (
    guild_id INTEGER NOT NULL,
    update_id TEXT NOT NULL,
    applied_at REAL NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (guild_id, update_id))""")
_db.execute("""CREATE TABLE IF NOT EXISTS free_game_sync_state (
    guild_id INTEGER PRIMARY KEY,
    initial_scan_at REAL NOT NULL
)""")
_db.execute("""CREATE TABLE IF NOT EXISTS free_game_posts (
    guild_id INTEGER NOT NULL,
    offer_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    message_id INTEGER,
    first_seen_at REAL NOT NULL,
    posted_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, offer_id)
)""")
# فهارس ثانوية لتسريع الاستعلامات الساخنة تحت الضغط العالي
for _idx_ddl in (
    "CREATE INDEX IF NOT EXISTS idx_services_msg ON services(message_id)",
    "CREATE INDEX IF NOT EXISTS idx_services_seller ON services(guild_id, seller_id)",
    "CREATE INDEX IF NOT EXISTS idx_deals_channel ON shop_deals(channel_id)",
    "CREATE INDEX IF NOT EXISTS idx_deals_buyer ON shop_deals(guild_id, buyer_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_warnings_user ON warnings(guild_id, user_id)",
    "CREATE INDEX IF NOT EXISTS idx_xp_rank ON xp(guild_id, xp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_xp_month_rank ON xp_month(guild_id, month, xp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_xp_week_rank ON xp_week(guild_id, week, xp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_welcome_greets_day ON welcome_greets(guild_id, greeter_id, day_key)",
    "CREATE INDEX IF NOT EXISTS idx_smart_chat ON smart_rooms(chat_id)",
    "CREATE INDEX IF NOT EXISTS idx_smart_owner ON smart_rooms(guild_id, owner_id)",
    "CREATE INDEX IF NOT EXISTS idx_temp_voices_ch ON temp_voices(channel_id)",
    "CREATE INDEX IF NOT EXISTS idx_vouches_seller ON vouches(guild_id, seller_id)",
    "CREATE INDEX IF NOT EXISTS idx_invite_stats_top ON invite_stats(guild_id, uses DESC)",
    "CREATE INDEX IF NOT EXISTS idx_game_rooms_guild ON game_rooms(guild_id)",
    "CREATE INDEX IF NOT EXISTS idx_game_rooms_owner ON game_rooms(guild_id, owner_id)",
):
    _db.execute(_idx_ddl)
_db.commit()

# أقفال التزامن ومنع التكرار + وقت بدء التشغيل للـ /health
_BOT_STARTED_AT: float = time.time()
_LOCKDOWN_LOCKS: dict[int, asyncio.Lock] = {}
_USER_CREATE_INFLIGHT: set[tuple[str, int, int]] = set()
_STREAMER_REVIEW_INFLIGHT: set[tuple[int, int]] = set()
_CLOSING_CHANNELS: set[int] = set()
TEMP_VOICE_COOLDOWN: dict[tuple[int, int], float] = {}
_BOOT_RECONCILED: set[int] = set()
_STAFF_AUTH_RECONCILED: set[int] = set()


def _sqlite_backup_sync(dest: str):
    """نسخ احتياطي آمن لـ SQLite (WAL) داخل thread منفصل بدون تعطيل event loop."""
    with closing(sqlite3.connect(C.DB_FILE, timeout=10)) as src, closing(sqlite3.connect(dest)) as out:
        src.backup(out)


def get_cfg(guild_id: int) -> dict:
    row = _db.execute("SELECT data FROM guild_cfg WHERE guild_id=?",
                      (guild_id,)).fetchone()
    try:
        return json.loads(row[0]) if row else {}
    except Exception:
        return {}


def save_cfg(guild_id: int, data: dict):
    _db.execute("INSERT INTO guild_cfg (guild_id, data) VALUES (?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET data=excluded.data",
                (guild_id, json.dumps(data, ensure_ascii=False)))
    _db.commit()


def cfg_update(guild_id: int, fn):
    """يعدّل الـ cfg ويعيد الحفظ في خطوة واحدة."""
    data = get_cfg(guild_id)
    fn(data)
    save_cfg(guild_id, data)
    return data

# ══════════════════════ مساعدات عامة ══════════════════════

def get_role(guild, name):
    if guild is None or not name:
        return None
    r = discord.utils.get(guild.roles, name=name)
    if r is not None:
        return r
    target = C.normalize_discord_name(name)
    for role in guild.roles:
        if C.normalize_discord_name(role.name) == target:
            return role
    return None


def find_category(guild, name):
    if guild is None or not name:
        return None
    cat = discord.utils.get(guild.categories, name=name)
    if cat is not None:
        return cat
    target = C.normalize_discord_name(name)
    for c in guild.categories:
        if C.normalize_discord_name(c.name) == target:
            return c
    return None


def find_text_channel(guild, name, cat=None):
    pool = cat.text_channels if cat is not None else (guild.text_channels if guild else [])
    if not pool or not name:
        return None
    ch = discord.utils.get(pool, name=name)
    if ch is not None:
        return ch
    target = C.normalize_discord_name(name)
    for c in pool:
        if C.normalize_discord_name(c.name) == target:
            return c
    return None


def find_voice_channel(guild, name, cat=None):
    pool = cat.voice_channels if cat is not None else (guild.voice_channels if guild else [])
    if not pool or not name:
        return None
    ch = discord.utils.get(pool, name=name)
    if ch is not None:
        return ch
    target = C.normalize_discord_name(name)
    for c in pool:
        if C.normalize_discord_name(c.name) == target:
            return c
    return None


def _staff_role_records(guild_id: int) -> dict[str, int]:
    """يرجع معرّفات رتب الإدارة الموثوقة؛ أسماء الرتب وحدها ليست حدًا أمنيًا."""
    try:
        rows = _db.execute(
            "SELECT role_name,role_id FROM trusted_staff_roles WHERE guild_id=?",
            (guild_id,),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {
        str(name): int(role_id)
        for name, role_id in rows
        if name in C.STAFF_LEVELS and role_id
    }


def _trusted_staff_role(guild, role_name: str):
    if guild is None or role_name not in C.STAFF_LEVELS:
        return None
    role_id = _staff_role_records(guild.id).get(role_name)
    return guild.get_role(role_id) if role_id else None


def _trusted_staff_roles(guild, min_level: int = 1) -> list[tuple[str, int, discord.Role]]:
    if guild is None:
        return []
    records = _staff_role_records(guild.id)
    result = []
    for name, level in C.STAFF_LEVELS.items():
        role_id = records.get(name)
        if level < min_level or not role_id:
            continue
        role = guild.get_role(role_id)
        if role is not None:
            result.append((name, level, role))
    return result


def _is_trusted_staff_role(guild, role) -> bool:
    if guild is None or role is None:
        return False
    return getattr(role, "id", None) in set(_staff_role_records(guild.id).values())


def _register_trusted_staff_role(guild_id: int, role_name: str, role_id: int) -> None:
    if role_name not in C.STAFF_LEVELS or int(role_id) <= 0:
        raise ValueError("رتبة الإدارة أو معرّفها غير صالح")
    _db.execute(
        "INSERT INTO trusted_staff_roles(guild_id,role_name,role_id) VALUES(?,?,?) "
        "ON CONFLICT(guild_id,role_name) DO UPDATE SET role_id=excluded.role_id",
        (guild_id, role_name, int(role_id)),
    )
    _db.commit()


def _bootstrap_trusted_staff_roles(guild) -> int:
    """يعتمد فقط دورًا وحيدًا يطابق اسم الرتبة وصلاحياتها المتوقعة؛ عند الالتباس يفشل مغلقًا."""
    if guild is None:
        return 0
    records = _staff_role_records(guild.id)
    registered = 0
    for role_name, _color, _hoist, permission_names in C.STAFF_ROLE_DEFS:
        saved_id = records.get(role_name)
        if saved_id and guild.get_role(saved_id) is not None:
            continue
        expected = discord.Permissions(**{key: True for key in permission_names}).value
        normalized_name = C.normalize_discord_name(role_name)
        matches = [
            role for role in guild.roles
            if C.normalize_discord_name(role.name) == normalized_name
            and role.permissions.value == expected
        ]
        if len(matches) == 1:
            try:
                _register_trusted_staff_role(guild.id, role_name, matches[0].id)
                records[role_name] = matches[0].id
                registered += 1
            except (sqlite3.Error, ValueError) as ex:
                log.warning("لم تُسجّل رتبة الإدارة %s في السيرفر %s: %s", role_name, guild.id, ex)
        elif len(matches) > 1:
            log.warning(
                "لم تُعتمد رتبة الإدارة %s في السيرفر %s لوجود أكثر من دور مطابق؛ شغّل /setup بعد إزالة الالتباس",
                role_name, guild.id,
            )
    return registered


async def _reconcile_untrusted_staff_access(guild) -> list[str]:
    """يزيل صلاحيات الوصول والاستثناءات القديمة الممنوحة لدور إداري مقلّد بالاسم فقط."""
    errors: list[str] = []
    trusted_ids = set(_staff_role_records(guild.id).values())
    staff_names = {C.normalize_discord_name(name) for name in C.STAFF_LEVELS}
    untrusted_ids = {
        role.id for role in guild.roles
        if C.normalize_discord_name(role.name) in staff_names and role.id not in trusted_ids
    }
    if untrusted_ids:
        # لا نعدّل صلاحيات Discord المباشرة تلقائيًا: قد يكون الدور شرعيًا
        # في حالة التباس الأسماء. نبّه المالك لمراجعتها يدويًا، خصوصًا Administrator.
        for role in guild.roles:
            if role.id in untrusted_ids and role.permissions.value:
                errors.append(
                    f"الدور غير الموثوق {role.name} (ID {role.id}) يحتفظ بصلاحيات Discord "
                    "مباشرة؛ راجعها وأزل الخطير منها يدويًا"
                )
        for channel in list(getattr(guild, "channels", ()) or ()):
            overwrites = dict(getattr(channel, "overwrites", {}) or {})
            stale_roles = [
                target for target in overwrites
                if getattr(target, "id", None) in untrusted_ids
            ]
            if not stale_roles:
                continue
            for role in stale_roles:
                overwrites.pop(role, None)
            try:
                await channel.edit(
                    overwrites=overwrites,
                    reason="إزالة وصول موروث من رتبة إدارية غير موثوقة",
                )
            except Exception as ex:
                errors.append(f"صلاحيات {getattr(channel, 'name', channel.id)}: {ex}")

    # إصلاح قواعد AutoMod الموجودة كذلك؛ إنشاء قاعدة جديدة فقط لا يزيل استثناء دور مزيّف قديم.
    try:
        rules = await guild.fetch_automod_rules()
        trusted_ids = {role.id for _name, _level, role in _trusted_staff_roles(guild)}
        upper_ids = {
            role.id for _name, level, role in _trusted_staff_roles(guild, min_level=4)
        }
        expected_by_name = {
            "🛡️・منشن فيضاني | Mention flood": trusted_ids,
            "🔕・منع منشن الجميع | Block @everyone/@here": upper_ids,
            "🛡️・منع الروابط الاحتيالية والدعوات | Anti-Scam & Invites": trusted_ids,
        }
        for rule in rules:
            expected = expected_by_name.get(rule.name)
            if expected is None:
                continue
            actual = {role.id for role in rule.exempt_roles}
            if actual == expected:
                continue
            try:
                await rule.edit(
                    exempt_roles=[guild.get_role(role_id) for role_id in sorted(expected)
                                  if guild.get_role(role_id) is not None],
                    reason="إزالة استثناء AutoMod من رتبة غير موثوقة",
                )
            except Exception as ex:
                errors.append(f"AutoMod {rule.name}: {ex}")
    except Exception as ex:
        errors.append(f"AutoMod trusted-role reconciliation: {ex}")
    return errors


def staff_level(member) -> int:
    """5 مؤسس/مالك — 4 رئيس أدمن — 3 مشرف — 2 دعم — 1 عضو.
    صلاحية الدور تُمنح بمعرّف مسجّل، لا بمجرد تطابق اسم قابل للتزوير."""
    if member is None:
        return 1
    try:
        if member.id in C.OWNER_IDS or (member.guild and member.id == member.guild.owner_id):
            return 5
    except Exception:
        pass
    guild = getattr(member, "guild", None)
    if guild is None:
        return 1
    trusted_levels = {
        role_id: C.STAFF_LEVELS[role_name]
        for role_name, role_id in _staff_role_records(guild.id).items()
    }
    return max(
        (trusted_levels.get(getattr(role, "id", None), 1)
         for role in getattr(member, "roles", ())),
        default=1,
    )


def need_level(level: int):
    async def predicate(interaction: discord.Interaction) -> bool:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("❌ الأمر ده للسيرفرات فقط.",
                                                    ephemeral=True)
            return False
        if staff_level(interaction.user) >= level:
            return True
        await interaction.response.send_message("❌ صلاحيتك مش كفاية للأمر ده.",
                                                ephemeral=True)
        return False
    return app_commands.check(predicate)


def level_of(xp: int) -> int:
    return int(math.sqrt(max(xp, 0) / 50))


def next_level_xp(lvl: int) -> int:
    return 50 * (lvl + 1) ** 2


def member_level(guild_id: int, user_id: int) -> tuple[int, int]:
    """يرجع (المستوى الحالي، إجمالي الخبرة) للعضو في السيرفر."""
    row = _db.execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?",
                      (guild_id, user_id)).fetchone()
    xp = row[0] if row else 0
    return level_of(xp), xp


def ov(**kw):
    return discord.PermissionOverwrite(**kw)


def asset_path(name: str):
    """مسار ملف GIF محلي لو موجود في assets/ (warning/verify/rules/...)."""
    p = os.path.join(C.ASSETS_DIR, f"{name}.gif")
    return p if os.path.exists(p) else None


async def send_asset_gif(target, *, embed=None, asset=None, **kw):
    """يرسل embed مع GIF محلي لو موجود (idempotent ومش بيطلع وقت الانتهاء)."""
    path = asset_path(asset) if asset else None
    if path:
        try:
            file = discord.File(path, filename=os.path.basename(path))
            if embed:
                embed.set_image(url=f"attachment://{file.filename}")
            return await target.send(file=file, embed=embed, **kw)
        except Exception:
            pass
    if embed is not None:
        kw.setdefault("embed", embed)
    return await target.send(**kw)


async def log_channel(guild, name: str):
    if guild is None:
        return None
    return find_text_channel(guild, name)


async def log_action(guild, title, desc, color=0x95A5A6, channel_name=C.CH_PUNISH_LOG):
    ch = await log_channel(guild, channel_name)
    if ch is None:
        return
    try:
        e = discord.Embed(title=title, description=desc, color=color,
                          timestamp=discord.utils.utcnow())
        await ch.send(embed=e)
    except Exception:
        pass

# ══════════════════════ نصوص وألواح ══════════════════════

def _progression_thresholds_text() -> str:
    """ينشئ شروط الترقية الفعلية من الإعدادات، بصياغة بلا أسهم مختلطة الاتجاه."""
    rank_labels = {
        C.ACTIVE_ROLE: "متفاعل",
        C.VETERAN_ROLE: "محترف",
        C.BROTHER_ROLE: "أخ",
        C.LEGEND_ROLE: "أسطورة",
    }
    return "\n".join(
        f"• {rank_labels[role]}: المستوى {required}، أو L{early} مع استمرارية لمدة "
        f"{days} {'أيام' if days <= 10 else 'يومًا'} في السيرفر أو ستريك {streak}."
        for required, early, days, streak, role in C.LEVEL_PROGRESSION
        if required > 0 and role in rank_labels
    )


def roles_panel_embeds():
    rank_details = _progression_thresholds_text()
    e1 = discord.Embed(
        title="🌍 الدول والجنسيات",
        description=C.bilingual_text(
            "**اختر دولتك**\n"
            "• اختر دولة عربية من القائمة الأولى.\n"
            "• اختر دولة أخرى من القائمة الثانية، أو حدّد «دولي» إذا لم تجدها.",
            "Choose an Arab country from the first menu. Use the second menu for other countries, or select International if yours is not listed.",
        ),
        color=0x3498DB)
    e2 = discord.Embed(
        title="🎮 الرتب والتقديمات",
        description=C.bilingual_text(
            "**الترقي التلقائي**\n"
            "• تبدأ بعد التحقق برتبة اللاعب.\n"
            f"{rank_details}\n\n"
            "**التقديم على الرتب الخاصة**\n"
            "• استخدم أزرار التقديم لصانع المحتوى أو الرتبة الخاصة.\n"
            "• تراجع الإدارة الطلبات يدويًا؛ رتب الإدارة يمنحها المؤسس فقط.",
            "Activity unlocks ranks automatically. Special roles require an application and staff review. The founder assigns staff roles.",
        ),
        color=0x5865F2)
    e3 = discord.Embed(
        title="📺 المتابعة والتنبيهات",
        description=C.bilingual_text(
            "**خصّص التنبيهات**\n"
            "• تابع صانع المحتوى المفضّل لتصلك إشعارات البث.\n"
            "• استخدم الأزرار لتشغيل تنبيهات الأخبار أو العامة، واضغط مرة أخرى لإيقافها.",
            "Follow a creator for live alerts. Use the buttons to subscribe to news or general alerts; press again to unsubscribe.",
        ),
        color=0xE74C3C)
    return [e1, e2, e3]


def ticket_panel_embed():
    return discord.Embed(
        title="🎫 الدعم والتذاكر",
        description=C.bilingual_text(
            "**اختر نوع التذكرة**\n"
            "• **دعم فني:** مشكلة أو استفسار.\n"
            "• **صانع محتوى / رتبة خاصة:** تقديم للمراجعة.\n"
            "• **صفقة:** وثّق البيع أو الشراء بإشراف الإدارة.\n"
            "• **استئناف:** اطلب مراجعة عقوبة.",
            "Open a support request, creator or special-role application, deal, or punishment appeal. Staff review applications and deal tickets.",
        ),
        color=0xE74C3C)


def shop_panel_embed():
    return discord.Embed(
        title="🛒 سوق الخدمات",
        description=C.bilingual_text(
            "**البيع والشراء بأمان**\n"
            f"• للأعضاء من المستوى {C.SHOP_MIN_LEVEL} فأعلى نشر حتى {C.MAX_SERVICES_PER_SELLER} خدمات.\n"
            "• استخدم **تذكرة صفقة** لكل عملية؛ تتم بإشراف الإدارة ويُحفظ سجلها.\n"
            "• الاحتيال يؤدي إلى حظر دائم.",
            f"Members at level {C.SHOP_MIN_LEVEL}+ may list up to {C.MAX_SERVICES_PER_SELLER} services. Use a Deal Ticket for every trade. Scams result in a permanent ban.",
        ),
        color=0x2ECC71)


def suggest_card_embed(message: discord.Message):
    e = discord.Embed(
        title="💡 اقتراح | Suggestion",
        description=message.content or "*(بدون نص | no text)*",
        color=0xF1C40F, timestamp=discord.utils.utcnow())
    e.add_field(name="✍️ صاحب الاقتراح | Author",
                value=message.author.mention, inline=True)
    e.add_field(name="🗳️ التصويت | Votes",
                value="👍 0  •  👎 0", inline=True)
    e.set_footer(text=f"user:{message.author.id}")
    return e
# ══════════════════════ الألواح التفاعلية (Persistent Views) ══════════════════════
async def reply_with_asset(interaction, embed, asset):
    """يرسل embed مع GIF محلي كـ reply إبدالي (assets/verify.gif وغيره) مع دعم defer المسبق."""
    p = asset_path(asset)
    sender = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    try:
        if p:
            embed.set_image(url=f"attachment://{os.path.basename(p)}")
            await sender(embed=embed, file=discord.File(p, os.path.basename(p)), ephemeral=True)
        else:
            await sender(embed=embed, ephemeral=True)
    except Exception:
        try:
            sender = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
            await sender(embed=embed, ephemeral=True)
        except Exception:
            pass


# ══════════════════════ حماية التفاعلات (قاعدة الثلاث ثواني) ══════════════════════
def _stale_click(interaction) -> bool:
    """True لو الضغطة وصلت للبوت بعد انتهاء صلاحيتها.
    ديسكورد بيسمح بالرد خلال 3 ثواني من الضغطة بس — لو الجهاز كان مشغول
    لحظة (فحص ويندوز/ضغط/برامج تانية) والضغطة اتأخرت، أي محاولة رد بتطلع
    خطأ 404 Unknown interaction. الحل: نتجاهل الضغطة المتأخرة بأمان —
    الزر لسه شغال فالضغطة الجاية بتشتغل عادي."""
    try:
        age = (discord.utils.utcnow() - interaction.created_at).total_seconds()
    except Exception:
        return False
    if age > 3.0:
        print(f"⚠️ ضغطة وصلت متأخرة ({age:.1f} ثانية) — تجاهلتها بأمان، اضغط تاني.")
        return True
    return False


class _SafeView(discord.ui.View):
    """أساس كل أزرار البوت — بيرفض الضغطات المتأخرة قبل ما توصل للكود نفسه."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _stale_click(interaction):
            return False
        return True


class _SafeModal(discord.ui.Modal):
    """نفس حماية الأزرار — لكن للنوافذ (الكابتشا، التقديمات، المتجر…)."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _stale_click(interaction):
            return False
        return True


# CAPTCHA state is process-local; restarting the bot invalidates active challenges.
_CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CAPTCHA_STATES = {}
_CAPTCHA_LIFETIME = 120.0
_CAPTCHA_COOLDOWN = 5.0
_CAPTCHA_LOCKOUT = 600.0


def _captcha_state(user_id, guild_id, now):
    key = (guild_id, user_id)
    state = _CAPTCHA_STATES.get(key)
    if state and now >= state["retain_until"] and now >= state["locked_until"]:
        _CAPTCHA_STATES.pop(key, None)
        state = None
    return state


def _captcha_issue(user_id, guild_id, now):
    # Expired, inactive entries are discarded on future challenge requests.
    for key in list(_CAPTCHA_STATES):
        _captcha_state(key[1], key[0], now)
    key = (guild_id, user_id)
    state = _captcha_state(user_id, guild_id, now)
    if state and now < state["locked_until"]:
        return "locked", None
    if state and now < state["issued_at"] + _CAPTCHA_COOLDOWN:
        return "cooldown", None
    if state is None:
        state = {"failures": 0, "locked_until": 0.0}
        _CAPTCHA_STATES[key] = state
    code = "".join(secrets.choice(_CAPTCHA_ALPHABET) for _ in range(5))
    state.update(code=code, guild_id=guild_id, challenge_id=secrets.token_hex(16),
                 issued_at=now, expires_at=now + _CAPTCHA_LIFETIME,
                 retain_until=now + _CAPTCHA_LOCKOUT)
    return "ok", state["challenge_id"]


def _captcha_expire(user_id, guild_id, challenge_id):
    state = _CAPTCHA_STATES.get((guild_id, user_id))
    if state and state["challenge_id"] == challenge_id:
        state.pop("code", None)


def _captcha_check(user_id, guild_id, challenge_id, entered, now):
    key = (guild_id, user_id)
    state = _captcha_state(user_id, guild_id, now)
    if state and now < state["locked_until"]:
        return "locked"
    if (not state or state["guild_id"] != guild_id
            or state["challenge_id"] != challenge_id or now >= state["expires_at"]
            or "code" not in state):
        return "expired"
    if entered.isascii() and secrets.compare_digest(entered.upper(), state["code"]):
        _CAPTCHA_STATES.pop(key, None)
        return "ok"
    state["failures"] += 1
    state["retain_until"] = now + _CAPTCHA_LOCKOUT
    if state["failures"] >= 3:
        state["locked_until"] = now + _CAPTCHA_LOCKOUT
        state["code"] = ""
        return "timeout"
    return "wrong"


def _render_captcha(code):
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (360, 110), (245, 247, 250))
    draw = ImageDraw.Draw(image)
    for _ in range(4):
        points = [(secrets.randbelow(360), secrets.randbelow(110)) for _ in range(2)]
        draw.line(points, fill=(170, 180, 190), width=1)
    for _ in range(90):
        draw.point((secrets.randbelow(360), secrets.randbelow(110)), fill=(145, 155, 165))
    font_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "assets", "fonts", "DejaVuSans-Bold.ttf")
    font = ImageFont.truetype(font_path, 58)
    for index, char in enumerate(code):
        tile = Image.new("RGBA", (66, 90), (0, 0, 0, 0))
        ImageDraw.Draw(tile).text((7, 4), char, font=font, fill=(20, 35, 55, 255))
        tile = tile.rotate(secrets.randbelow(17) - 8, resample=Image.Resampling.BICUBIC)
        image.paste(tile, (18 + index * 66, 10), tile)
    out = io.BytesIO()
    image.save(out, format="PNG")
    out.seek(0)
    return out


async def _captcha_send(interaction):
    now = time.monotonic()
    status, challenge_id = _captcha_issue(interaction.user.id, interaction.guild.id, now)
    if status != "ok":
        text = ("⏳ استنى 5 ثواني | Wait 5 seconds." if status == "cooldown"
                else "🔒 حاول بعد 10 دقايق | Try again after 10 minutes.")
        return await interaction.response.send_message(text, ephemeral=True)
    code = _CAPTCHA_STATES[(interaction.guild.id, interaction.user.id)]["code"]
    asyncio.get_running_loop().call_later(
        _CAPTCHA_LIFETIME, _captcha_expire, interaction.user.id,
        interaction.guild.id, challenge_id)
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        image = await asyncio.to_thread(_render_captcha, code)
    except (OSError, ValueError):
        log.exception("Unable to render CAPTCHA image")
        return await interaction.followup.send(
            "⚠️ الصورة مش جاهزة، حاول تاني | Image unavailable, try again.", ephemeral=True)
    e = discord.Embed(title="🔑 كود التحقق | Verification code",
                      description="اكتب اللي في الصورة | Enter the code in the image.",
                      color=0x3498DB)
    e.set_image(url="attachment://captcha.png")
    await interaction.followup.send(embed=e, file=discord.File(image, filename="captcha.png"),
                                    view=AskCodeView(interaction.user.id, challenge_id),
                                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def _captcha_timeout(interaction):
    member = interaction.user
    result = "تم تطبيق العقوبة | Timeout applied"
    timeout_failed = False
    try:
        until = discord.utils.utcnow() + timedelta(minutes=10)
        if member.timed_out_until is None or member.timed_out_until < until:
            await member.timeout(until, reason="Three incorrect verification attempts")
    except (discord.Forbidden, discord.HTTPException):
        log.warning("Could not apply CAPTCHA timeout for member %s", member.id)
        result = "تعذر تطبيق العقوبة | Timeout failed"
        timeout_failed = True
    try:
        channel = await log_channel(interaction.guild, C.CH_SERVER_LOG)
        if channel is None:
            log.warning("CAPTCHA server log channel unavailable")
        else:
            embed = discord.Embed(title="🔒 محاولات تحقق | Verification attempts",
                                  description=f"<@{member.id}>\n{result}", color=0xE74C3C)
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        log.warning("Could not send CAPTCHA server log")
    await interaction.followup.send(
        "🔒 محاولات كتير. كلم الإدارة | Too many attempts; contact staff."
        if timeout_failed else
        "🔒 حاول بعد 10 دقايق | Try again after 10 minutes.", ephemeral=True)


class CaptchaModal(_SafeModal):
    def __init__(self, user_id: int, challenge_id: str):
        super().__init__(title="🔒 التحقق ضد البوتات | Captcha")
        self.user_id = user_id
        self.challenge_id = challenge_id
        self.code_input = discord.ui.Label(text="اكتب الكود اللي في الصورة | Enter the code", component=discord.ui.TextInput(
            placeholder="ABCDE", min_length=5, max_length=5))
        self.add_item(self.code_input)

    async def on_submit(self, interaction: discord.Interaction):
        if (interaction.guild is None or not isinstance(interaction.user, discord.Member)
                or interaction.user.id != self.user_id):
            return await interaction.response.send_message(
                "⚠️ الكود مش ليك | This code isn't yours.", ephemeral=True)
        result = _captcha_check(self.user_id, interaction.guild.id, self.challenge_id,
                                str(self.code_input.component.value).strip(), time.monotonic())
        if result == "timeout":
            await interaction.response.defer(ephemeral=True, thinking=True)
            return await _captcha_timeout(interaction)
        if result != "ok":
            text = {"wrong": "❌ كود غلط | Wrong code.",
                    "expired": "⌛ الكود انتهى، اطلب واحد جديد | Code expired; get a new one.",
                    "locked": "🔒 حاول بعد 10 دقايق | Try again after 10 minutes."}[result]
            return await interaction.response.send_message(text, ephemeral=True)
        guild = interaction.guild
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if guild is None or member is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        role = get_role(guild, C.VERIFIED_ROLE)
        if role is None:
            return await interaction.response.send_message(
                "⚠️ السيرفر متجهزش — شغّل `/setup`", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        if role not in member.roles:
            try:
                await member.add_roles(role, reason="كابتشا ناجح")
            except Exception as ex:
                return await interaction.followup.send(
                    f"⚠️ تعذّر منح رتبة التفعيل — تأكد إن رتبة البوت أعلى من `{C.VERIFIED_ROLE}` ({ex})",
                    ephemeral=True)
        # منح رتبة البداية 🎮 Gamer تلقائيًا (أو أعلى رتبة مستحقة في السلّم لو كان عضوًا عائدًا!)
        try:
            xrow = _db.execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?",
                               (guild.id, member.id)).fetchone()
            cur_lvl = level_of(int(xrow[0])) if xrow else 0
            await grant_level_roles(member, cur_lvl)
        except Exception:
            pass
        # إخفاء روم التفعيل بيتم برتبة VERIFIED_ROLE على مستوى الروم نفسه
        # (بدون per-member overwrites عشان ما نوصلش لحد ديسكورد ولا نمنع إعادة التفعيل)
        verify_ch = find_text_channel(guild, C.CH_VERIFY)
        if verify_ch and member in verify_ch.overwrites:
            try:
                await verify_ch.set_permissions(member, overwrite=None,
                                                reason="تنظيف صلاحية فردية قديمة")
            except Exception:
                pass
        await reply_with_asset(interaction, C.verify_success_embed(), "verify")
        # رسالة تفاعلية بعد التفعيل: ترتيب العضو + خطوات البداية (عربي + إنجليزي كامل للأجانب)
        try:
            n = guild.member_count or len(guild.members)
            steps = discord.Embed(
                title=f"🎉 أهلاً بيك في البيت — العضو #{n} | Welcome Member #{n}!",
                description=(
                    "### 🇸🇦 خطواتك السريعة\n"
                    f"1️⃣ {C.CH_ROLES} — اختار دولتك وإشعاراتك (رتبة البداية **{C.GAMER_ROLE}** اتضافت لك تلقائيًا!).\n"
                    f"2️⃣ {C.CH_INTRO} — عرّف نفسك وخد **+{C.INTRO_XP_BONUS} XP** هدية.\n"
                    f"3️⃣ {C.CH_CHAT} — انزل سلام على الإخوة — وتفاعلك واستمراريتك هيرقّوك تلقائيًا حتى **{C.LEGEND_ROLE}**!\n"
                    f"4️⃣ {C.CH_GAME_PLAY} — اعمل روم لعبة صوتية بشاتها بضغطة!\n\n"
                    "### 🇬🇧 Quick Start (English)\n"
                    f"1️⃣ {C.CH_ROLES} — Pick your country from the **Non-Arab / International** menu (you already got **{C.GAMER_ROLE}**!).\n"
                    f"2️⃣ {C.CH_INTRO} — Introduce yourself for **+{C.INTRO_XP_BONUS} XP**.\n"
                    f"3️⃣ {C.CH_CHAT} — Say hi! Stay active to rank up automatically from **Gamer** up to **Legend**.\n"
                    f"4️⃣ {C.CH_GAME_PLAY} — Create your own smart voice & game room in one click!"),
                color=0x2ECC71)
            post_view = discord.ui.View(timeout=180)
            for lbl, ch_nm in (
                ("🎭 الرتب والدول | Roles", C.CH_ROLES),
                ("✨ عرّف بنفسك | Intro (+XP)", C.CH_INTRO),
                ("🎮 رومات اللعب | Gaming", C.CH_GAME_PLAY),
            ):
                tch = find_text_channel(guild, ch_nm)
                if tch is not None:
                    post_view.add_item(discord.ui.Button(label=lbl, url=tch.jump_url))
            await interaction.followup.send(
                embed=steps,
                view=post_view if post_view.children else None,
                ephemeral=True)
        except Exception:
            pass


_WELCOME_GREET_XP = 10
_WELCOME_GREET_DAILY_CAP = 5


class WelcomeGreetView(_SafeView):
    """أزرار ترحيب خفيفة بدون سبام: زر ترحيب (+10 XP مرة واحدة بحد يومي) + اختصارات البوابة فقط."""
    def __init__(self, guild: discord.Guild | None = None, greet_count: int = 0):
        super().__init__(timeout=None)
        if greet_count > 0:
            for item in self.children:
                if getattr(item, "custom_id", None) == "welcome_greet_btn":
                    item.label = f"👋 رحّب بالعضو ({greet_count})"
        if guild is not None:
            # قنوات البوابة الظاهرة لغير الموثّقين فقط (لا نعرض أي قناة مخفية هنا)
            for lbl, ch_nm in (("📖 القوانين", C.CH_RULES), ("✅ التوثيق", C.CH_VERIFY)):
                tch = find_text_channel(guild, ch_nm)
                if tch is not None:
                    self.add_item(discord.ui.Button(label=lbl, url=tch.jump_url))

    @discord.ui.button(label="👋 رحّب بالعضو (+10 XP)",
                       style=discord.ButtonStyle.success,
                       custom_id="welcome_greet_btn")
    async def greet_member(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        msg = interaction.message
        if guild is None or msg is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        # B3: في معاينة /testwelcome (رسالة ephemeral) نعرض رسالة توضيحية فقط بدون تسجيل أو XP
        if getattr(msg.flags, "ephemeral", False):
            return await interaction.response.send_message(
                "👀 **وضع المعاينة:** عند دخول عضو حقيقي في روم الترحيب، هذا الزر يحدّث العدّاد في نفس الرسالة ويمنح المرحّب **+10 XP** (مرة واحدة وبحد 5/يوم).",
                ephemeral=True)
        # منع العضو الجديد من الترحيب بنفسه
        if msg.mentions and msg.mentions[0].id == interaction.user.id:
            return await interaction.response.send_message(
                "😄 ما ينفعش ترحّب بنفسك — استنى الإخوة يرحّبوا بيك!", ephemeral=True)
        # مرة واحدة فقط لكل عضو على نفس رسالة الترحيب
        exists = _db.execute(
            "SELECT 1 FROM welcome_greets WHERE guild_id=? AND msg_id=? AND greeter_id=?",
            (guild.id, msg.id, interaction.user.id)).fetchone()
        if exists:
            return await interaction.response.send_message(
                "✅ إنت بالفعل رحّبت بالعضو ده قبل كده — شكراً على ذوقك!", ephemeral=True)
        day_key = C.now_cairo().strftime("%Y-%m-%d")
        daily_cnt = _db.execute(
            "SELECT COUNT(*) FROM welcome_greets WHERE guild_id=? AND greeter_id=? AND day_key=?",
            (guild.id, interaction.user.id, day_key)).fetchone()[0]
        _db.execute(
            "INSERT OR IGNORE INTO welcome_greets (guild_id, msg_id, greeter_id, day_key, created_at) "
            "VALUES (?,?,?,?,?)",
            (guild.id, msg.id, interaction.user.id, day_key, time.time()))
        _db.commit()
        total_greets = _db.execute(
            "SELECT COUNT(*) FROM welcome_greets WHERE guild_id=? AND msg_id=?",
            (guild.id, msg.id)).fetchone()[0]
        # تحديث العدّاد في نفس رسالة الترحيب بدون إرسال أي رسالة زيادة في الشات
        try:
            new_view = WelcomeGreetView(guild=guild, greet_count=total_greets)
            embeds = list(msg.embeds)
            if embeds:
                emb = embeds[0]
                ft = (emb.footer.text or "").split(" • 👋")[0]
                emb.set_footer(text=f"{ft} • 👋 رحّب به {total_greets} إخوة")
                await msg.edit(embed=emb, view=new_view)
            else:
                await msg.edit(view=new_view)
        except Exception:
            pass
        # I2: احتساب الترحيب بالعضو الجديد ضمن المهمة اليومية #1
        try:
            F.mark_quest_done(guild.id, interaction.user.id, 1)
        except Exception:
            pass
        if daily_cnt < _WELCOME_GREET_DAILY_CAP:
            await award_xp_async(guild, interaction.user, _WELCOME_GREET_XP)
            rem = _WELCOME_GREET_DAILY_CAP - daily_cnt - 1
            await interaction.response.send_message(
                f"👋 تسلم! رحّبت بالعضو الجديد واخدت **+{_WELCOME_GREET_XP} XP** "
                f"(متبقي لك **{rem}** مكافآت ترحيب اليوم).",
                ephemeral=True)
        else:
            await interaction.response.send_message(
                "👋 تسلم على الترحيب! (وصلت للحد اليومي لمكافأة XP الترحيب — 5/يوم لمنع التفريم).",
                ephemeral=True)


class AskCodeView(_SafeView):
    def __init__(self, user_id: int, challenge_id: str):
        super().__init__(timeout=120)
        self.user_id = user_id
        self.challenge_id = challenge_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        if interaction.user.id != self.user_id or interaction.guild is None:
            await interaction.response.send_message(
                "⚠️ الكود مش ليك | This code isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="🚀 أنا جاهز — افتح الكابتشا | Continue",
                       style=discord.ButtonStyle.success)
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = _captcha_state(self.user_id, interaction.guild.id, time.monotonic())
        if (not state or state["guild_id"] != interaction.guild.id
                or state["challenge_id"] != self.challenge_id
                or time.monotonic() >= state["expires_at"]):
            return await interaction.response.send_message(
                "⌛ الكود انتهى، اطلب واحد جديد | Code expired; get a new one.", ephemeral=True)
        await interaction.response.send_modal(CaptchaModal(self.user_id, self.challenge_id))

    @discord.ui.button(label="🔄 كود جديد | New code", style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _captcha_send(interaction)


class GateView(_SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="✅ تفعيل عضويتي | Verify",
                       style=discord.ButtonStyle.success, custom_id="gate_verify")
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط | Server only.", ephemeral=True)
        role = get_role(interaction.guild, C.VERIFIED_ROLE)
        if role is None:
            return await interaction.response.send_message(
                "⚠️ السيرفر متجهزش — شغّل `/setup` | Run `/setup` first.", ephemeral=True)
        if role in interaction.user.roles:
            return await interaction.response.send_message(
                "✅ عضويتك مفعّلة بالفعل | Already verified.", ephemeral=True)
        await _captcha_send(interaction)


# ── منطق اختيار الجنسيات والألعاب ──
async def _set_nation(interaction, chosen: str):
    member = interaction.user
    guild = interaction.guild
    if guild is None or not isinstance(member, discord.Member):
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    added, to_remove = None, []
    for rname in C.ALL_NATION_NAMES + [C.INTERNATIONAL_ROLE]:
        r = get_role(guild, rname)
        if r is None:
            continue
        if rname == chosen:
            added = r
        elif r in member.roles:
            to_remove.append(r)
    if added is None:
        return await interaction.response.send_message(
            "⚠️ رتبة الجنسية مش موجودة — شغّل `/setup`", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    removed = []
    if to_remove:
        try:
            await member.remove_roles(*to_remove, reason="تحديث الجنسية")
            removed = [r.name for r in to_remove]
        except Exception:
            for r in to_remove:
                try:
                    await member.remove_roles(r, reason="تحديث الجنسية")
                    removed.append(r.name)
                except Exception:
                    pass
    to_add = []
    if added not in member.roles:
        to_add.append(added)
    is_foreign = (chosen == C.INTERNATIONAL_ROLE) or any(
        chosen == C.nation_role_name(e, c) for e, c in C.FOREIGN_NATIONS)
    if to_add:
        try:
            await member.add_roles(*to_add, reason="تحديث الجنسية")
        except Exception as e:
            return await interaction.followup.send(f"❌ {e}", ephemeral=True)
    if is_foreign:
        msg = f"🌍 Your country role is now: **{added.name}**"
        if removed:
            msg += "\n🗑️ Removed previous: " + ", ".join(removed)
        msg += "\n" + C.NATION_TIP_EN
    else:
        msg = f"🌍 جنسيتك دلوقتي: **{added.name}**"
        if removed:
            msg += "\n🗑️ اتشالت: " + ", ".join(removed)
        msg += "\n" + C.NATION_TIP_AR
    await interaction.followup.send(msg, ephemeral=True)


async def _set_games(interaction, values):
    member = interaction.user
    guild = interaction.guild
    if guild is None or not isinstance(member, discord.Member):
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    chosen = [] if "__none__" in values else [v for v in values if v in C.GAME_ROLE_NAMES]
    to_add, to_remove = [], []
    for rname in C.GAME_ROLE_NAMES:
        r = get_role(guild, rname)
        if r is None:
            continue
        if rname in chosen and r not in member.roles:
            to_add.append(r)
        elif rname not in chosen and r in member.roles:
            to_remove.append(r)
    added, removed = [], []
    if to_add:
        try:
            await member.add_roles(*to_add, reason="تحديث الألعاب")
            added = [r.name for r in to_add]
        except Exception:
            for r in to_add:
                try:
                    await member.add_roles(r, reason="تحديث الألعاب")
                    added.append(r.name)
                except Exception:
                    pass
    if to_remove:
        try:
            await member.remove_roles(*to_remove, reason="تحديث الألعاب")
            removed = [r.name for r in to_remove]
        except Exception:
            for r in to_remove:
                try:
                    await member.remove_roles(r, reason="تحديث الألعاب")
                    removed.append(r.name)
                except Exception:
                    pass
    if chosen:
        msg = "🎮 ألعابك: " + "، ".join(chosen)
    else:
        msg = "🧹 اتشالت كل رتب الألعاب."
    if added:
        msg += "\n➕ جديد: " + ", ".join(added)
    if removed:
        msg += "\n➖ اتشالت: " + ", ".join(removed)
    if chosen:
        msg += "\n👀 افتح قايمة التشانلات — تشانلات الألعاب دي ظهرت ليك."
    await interaction.followup.send(msg, ephemeral=True)


# ── اختيار الجنسيات (ثنائي اللغة كامل AR + EN عشان الأجانب يفهموا فورًا) ──
class ArabNationSelect(discord.ui.Select):
    def __init__(self):
        opts = [discord.SelectOption(label=c, emoji=e,
                                     value=nation_role_name_safe(e, c))
                for e, c in C.ARAB_NATIONS]
        super().__init__(placeholder="🏴 Arab Countries — لو عربي اختر دولتك العربية",
                         options=opts, min_values=1, max_values=1,
                         custom_id="sel_nation_ar")

    async def callback(self, interaction: discord.Interaction):
        await _set_nation(interaction, self.values[0])


def nation_role_name_safe(e, c):
    return f"{e} {c}"


class ForeignNationSelect(discord.ui.Select):
    def __init__(self):
        opts = [discord.SelectOption(label=c, emoji=e,
                                     value=nation_role_name_safe(e, c))
                for e, c in C.FOREIGN_NATIONS]
        opts.append(discord.SelectOption(
            label="International / Other Country · دولتي غير موجودة", emoji="🌐",
            value=C.INTERNATIONAL_ROLE,
            description="Not listed above? Choose International | لو دولتك غير موجودة"))
        super().__init__(placeholder="🌍 Not Arab? Pick your country | لغير العرب: اختر دولتك",
                         options=opts, min_values=1, max_values=1,
                         custom_id="sel_nation_fr")

    async def callback(self, interaction: discord.Interaction):
        await _set_nation(interaction, self.values[0])


class GamesSelect(discord.ui.Select):
    def __init__(self):
        opts = [discord.SelectOption(label=n, emoji=e,
                                     value=nation_role_name_safe(e, n),
                                     description="يفتح تشانلات اللعبة")
                for e, n in C.GAMES]
        opts.append(discord.SelectOption(label="شيل كل ألعابي", emoji="🧹",
                                         value="__none__"))
        super().__init__(placeholder="🎮 اختار ألعابك (لحد 4)",
                         options=opts, min_values=1, max_values=4,
                         custom_id="sel_games")

    async def callback(self, interaction: discord.Interaction):
        await _set_games(interaction, list(self.values))


class StreamerFollowSelect(discord.ui.Select):
    """قائمة صنّاع المحتوى — تتحدث تلقائيًا مع /streamer-admin add|remove."""

    def __init__(self, guild: discord.Guild = None):
        opts = []
        if guild is not None:
            rows = _db.execute("SELECT user_id FROM streamers WHERE guild_id=?",
                               (guild.id,)).fetchall()
            for (uid,) in rows[:25]:
                member = guild.get_member(uid)
                label = (member.display_name if member else f"streamer-{uid}")[:100]
                opts.append(discord.SelectOption(label=label, value=str(uid),
                                                 emoji="📺",
                                                 description="اتبع وخد رتبة المتابعين"))
        if not opts:
            opts = [discord.SelectOption(label="مفيش ستريمرز لسه | No streamers yet",
                                         value="__none__", emoji="💤")]
        super().__init__(placeholder="📺 اتبع ستريمر | Follow a streamer",
                         options=opts, custom_id="sel_follow_streamer")

    async def callback(self, interaction: discord.Interaction):
        if self.values[0] == "__none__":
            return await interaction.response.send_message(
                "لسه مفيش ستريمرز — قدّم من 🎫 الدعم!", ephemeral=True)
        guild = interaction.guild
        if guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.",
                                                           ephemeral=True)
        uid = int(self.values[0])
        row = _db.execute("SELECT followers_role_id FROM streamers "
                          "WHERE guild_id=? AND user_id=?",
                          (guild.id, uid)).fetchone()
        if not row or not row[0]:
            return await interaction.response.send_message(
                "❌ قسم الستريمر ده مش موجود.", ephemeral=True)
        role = guild.get_role(row[0])
        if role is None:
            return await interaction.response.send_message(
                "❌ رتبة المتابعين اتشالت — بلّغ الإدارة.", ephemeral=True)
        member = interaction.user
        if role in member.roles:
            await member.remove_roles(role, reason="unfollow streamer")
            await interaction.response.send_message(
                f"➖ اتشيلت من متابعين **{role.name}**.", ephemeral=True)
        else:
            await member.add_roles(role, reason="follow streamer")
            await interaction.response.send_message(
                f"✅ اتبعت **{role.name}** — روح شوف قنواته!", ephemeral=True)


class NationPanelView(_SafeView):
    """لوحة الجنسيات — رسالة بتاعت قوائم الدول بس."""
    def __init__(self, guild: discord.Guild = None):
        super().__init__(timeout=None)
        self.add_item(ArabNationSelect())
        self.add_item(ForeignNationSelect())


class GamesPanelView(_SafeView):
    """لوحة سلّم رتب اللاعبين والتقديمات: مزامنة رتبة المستوى (بداية Gamer ← حتى Legend) + تقديم يدوي للستريمرز والبنات."""
    def __init__(self, guild: discord.Guild = None):
        super().__init__(timeout=None)

    @discord.ui.button(label="🎮 تحديث رتبة مستواي | Sync Gamer Rank", style=discord.ButtonStyle.primary,
                       custom_id="role_gamer_toggle", row=0)
    async def toggle_gamer(self, interaction: discord.Interaction,
                           button: discord.ui.Button):
        guild = interaction.guild
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if guild is None or member is None:
            return await interaction.response.send_message("للسيرفرات فقط | Servers only.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        xrow = _db.execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?",
                           (guild.id, member.id)).fetchone()
        cur_lvl = level_of(int(xrow[0])) if xrow else 0
        granted = await grant_level_roles(member, cur_lvl)
        tier_name, days_in, streak_n = _compute_progression_rank(member, cur_lvl)
        msg = (
            f"🎮 **رتبتك الحالية في السلّم:** {tier_name}\n"
            f"> ⭐ مستواك: **`Level {cur_lvl}`** • 📅 استمراريتك: **`{days_in}` يوم** • 🔥 ستريك `/daily`: **`{streak_n}` يوم**\n"
            f"> {'✅ تم تحديث رتبتك بنجاح!' if granted else '✅ رتبتك محدّثة بالفعل بأعلى درجة مستحقة!'}\n"
            f"-# Your progression rank: {tier_name} (Level {cur_lvl} • {days_in}d tenure • {streak_n}d streak)"
        )
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="📺 تقديم ستريمر | Apply Streamer",
                       style=discord.ButtonStyle.secondary,
                       custom_id="role_apply_streamer", row=0)
    async def apply_streamer(self, interaction: discord.Interaction,
                             button: discord.ui.Button):
        await interaction.response.send_modal(TicketStreamerModal())

    @discord.ui.button(label="🌸 تقديم رتبة بنات | Apply Girls",
                       style=discord.ButtonStyle.secondary,
                       custom_id="role_apply_girls", row=0)
    async def apply_girls(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        await interaction.response.send_modal(TicketPrincessModal())


async def _toggle_alert_role(interaction: discord.Interaction, role_name: str) -> None:
    guild = interaction.guild
    if guild is None or not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    role = get_role(guild, role_name)
    if role is None:
        return await interaction.response.send_message(
            "⚠️ الرتبة مش موجودة — شغّل `/setup`.", ephemeral=True)
    member = interaction.user
    if role in member.roles:
        await member.remove_roles(role, reason="إلغاء اشتراك التنبيهات")
        return await interaction.response.send_message(
            f"➖ اتشالت منك رتبة **{role.name}** — مش هتنبّهولك تاني.", ephemeral=True)
    await member.add_roles(role, reason="اشتراك التنبيهات")
    await interaction.response.send_message(
        f"✅ اتبعتلك رتبة **{role.name}** — هننبهك فورًا!", ephemeral=True)


class StreamerPanelView(_SafeView):
    """لوحة الستريمرز — قايمة المتابعة + أزرار رتب التنبيهات."""
    def __init__(self, guild: discord.Guild = None):
        super().__init__(timeout=None)
        self.add_item(StreamerFollowSelect(guild))

    @discord.ui.button(label="📢 الأخبار | News", style=discord.ButtonStyle.secondary,
                       custom_id="alert_news")
    async def alert_news(self, interaction: discord.Interaction,
                         button: discord.ui.Button):
        await _toggle_alert_role(interaction, C.NEWS_ROLE)

    @discord.ui.button(label="🔔 تنبيهات | Pings", style=discord.ButtonStyle.secondary,
                       custom_id="alert_pings")
    async def alert_pings(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        await _toggle_alert_role(interaction, C.PING_ROLE)


# ── التذاكر ──
class TicketPrincessModal(_SafeModal, title="🌸 تقديم رتبة بنات | Girls App"):
    about = discord.ui.Label(text="عرّفي بنفسك | About you", component=discord.ui.TextInput(
                                 style=discord.TextStyle.paragraph,
                                 max_length=500))

    async def on_submit(self, interaction: discord.Interaction):
        await _create_ticket(interaction, "princess", "🌸 تقديم رتبة بنات (Girls)",
                             intro=str(self.about.component.value))


def _save_streamer_application(
    guild_id: int,
    user_id: int,
    ticket_channel_id: int,
    application_data: dict,
) -> None:
    """يحفظ بيانات الطلب في جدول منفصل؛ لا يمنح التسجيل أو الصلاحيات قبل القبول."""
    platforms = application_data.get("platforms", {})
    if not isinstance(platforms, dict):
        platforms = {}
    platforms = {
        str(platform): str(handle).strip()
        for platform, handle in platforms.items()
        if platform in C.PLATFORM_META and isinstance(handle, str) and handle.strip()
    }
    _db.execute(
        "INSERT INTO streamer_applications "
        "(guild_id,user_id,ticket_channel_id,channel_url,followers,platforms_json,status,created_at) "
        "VALUES(?,?,?,?,?,?, 'pending', ?)",
        (
            guild_id,
            user_id,
            ticket_channel_id,
            str(application_data.get("channel_url", "")).strip(),
            str(application_data.get("followers", "")).strip(),
            json.dumps(platforms, ensure_ascii=False),
            time.time(),
        ),
    )
    _db.commit()


def _cancel_pending_streamer_application(
    guild_id: int,
    user_id: int,
    ticket_channel_id: int,
    *,
    reviewer_id: int,
) -> bool:
    """يلغي الطلب المعلّق عند إغلاق التذكرة، ويسمح بإعادة التقديم لاحقًا."""
    cursor = _db.execute(
        "UPDATE streamer_applications SET status='cancelled',reviewed_by=?,reviewed_at=? "
        "WHERE guild_id=? AND user_id=? AND ticket_channel_id=? AND status='pending'",
        (reviewer_id, time.time(), guild_id, user_id, ticket_channel_id),
    )
    _db.commit()
    return cursor.rowcount == 1


class TicketStreamerModal(_SafeModal, title="📺 تقديم ستريمر | Streamer App"):
    channel_url = discord.ui.Label(text="رابط قناتك | Channel URL", component=discord.ui.TextInput(
                                       placeholder="https://youtube.com/@..."))
    followers = discord.ui.Label(text="عدد المتابعين | Followers", component=discord.ui.TextInput(
                                     placeholder="1000"))
    platforms_url = discord.ui.Label(text="روابط منصاتك (سطر لكل منصة)", component=discord.ui.TextInput(
        placeholder="twitch.tv/اسمك  •  kick.com/اسمك  •  tiktok.com/@اسمك",
        required=False, style=discord.TextStyle.paragraph, max_length=500))

    async def on_submit(self, interaction: discord.Interaction):
        channel_url = str(self.channel_url.component.value or "").strip()
        followers = str(self.followers.component.value or "").strip()
        text = f"{channel_url}\n{self.platforms_url.component.value or ''}"
        found = parse_platforms(text)
        if not found:
            return await interaction.response.send_message(
                "❌ أضف رابطًا صحيحًا لقناة على منصة مدعومة قبل إرسال الطلب.",
                ephemeral=True,
            )
        if _is_registered_streamer(interaction.guild_id, interaction.user.id):
            return await interaction.response.send_message(
                "✅ حسابك مسجل بالفعل؛ استخدم لوحة `/creator` لتعديل منصاتك.",
                ephemeral=True,
            )
        intro = f"🔗 {channel_url}\n👥 Followers: {followers}"
        if self.platforms_url.component.value:
            intro += f"\n📡 منصات: {self.platforms_url.component.value}"
        await _create_ticket(
            interaction,
            "streamer",
            "📺 تقديم ستريمر",
            intro=intro,
            application_data={
                "channel_url": channel_url,
                "followers": followers,
                "platforms": found,
            },
        )


class TicketAppealModal(_SafeModal, title="⚖️ استئناف عقوبة | Appeal"):
    punishment = discord.ui.Label(text="عقوبتك الحالية (كتم/طرد/حظر؟)", component=discord.ui.TextInput(
         max_length=200))
    story = discord.ui.Label(text="ليه تستاهل تفك العقوبة؟ احكِ حالك بصدق", component=discord.ui.TextInput(
        style=discord.TextStyle.paragraph, max_length=800))

    async def on_submit(self, interaction: discord.Interaction):
        await _create_ticket(
            interaction, "appeal", "⚖️ استئناف عقوبة",
            intro=(f"**العقوبة الحالية:** {self.punishment.component.value}\n"
                   f"**كلمة صاحب الحالة:**\n{self.story.component.value}"))


class TicketDealModal(_SafeModal, title="🤝 تذكرة صفقة متجر | Deal Ticket"):
    seller_ref = discord.ui.Label(text="اسم أو ID البائع | Seller username / ID", component=discord.ui.TextInput(
        placeholder="مثال: username أو 123456789", max_length=80))
    details = discord.ui.Label(text="تفاصيل الخدمة والاتفاق | Deal details", component=discord.ui.TextInput(
        style=discord.TextStyle.paragraph, max_length=500))
    price_pay = discord.ui.Label(text="السعر وطريقة الدفع | Price & payment method", component=discord.ui.TextInput(
        placeholder="مثال: 200 جنيه — فودافون كاش / انستاباي", max_length=120))

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        # محاولة العثور على البائع بالـ ID أو الاسم
        ref = str(self.seller_ref.component.value).strip()
        seller = None
        m_id = re.search(r"(\d{15,22})", ref)
        if m_id:
            seller = guild.get_member(int(m_id.group(1)))
        if seller is None:
            low = ref.lower().lstrip("@")
            seller = next((m for m in guild.members
                           if not m.bot and (m.name.lower() == low
                                             or m.display_name.lower() == low)), None)
        if seller and seller.id == interaction.user.id:
            return await interaction.response.send_message(
                "😂 مينفعش تفتح تذكرة صفقة مع نفسك!", ephemeral=True)
        await _create_deal_ticket(
            interaction,
            seller=seller,
            seller_label=seller.mention if seller else f"`{ref}` (غير محدد بالـ ID)",
            service_id=0,
            service_title="صفقة مخصصة | Custom Deal",
            details=str(self.details.component.value),
            price=str(self.price_pay.component.value),
        )


class TicketPanelView(_SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🛠️ دعم فني | Support", style=discord.ButtonStyle.secondary,
                       custom_id="ticket_support")
    async def support(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _create_ticket(interaction, "support", "🛠️ دعم فني")

    @discord.ui.button(label="📺 تقديم ستريمر | Streamer", style=discord.ButtonStyle.primary,
                       custom_id="ticket_streamer")
    async def streamer(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketStreamerModal())

    @discord.ui.button(label="🌸 تقديم أميرات | Princess", style=discord.ButtonStyle.success,
                       custom_id="ticket_princess")
    async def princess(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketPrincessModal())

    @discord.ui.button(label="🤝 تذكرة صفقة | Deal Ticket", style=discord.ButtonStyle.primary,
                       custom_id="ticket_deal")
    async def deal(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketDealModal())

    @discord.ui.button(label="⚖️ استئناف عقوبة | Appeal", style=discord.ButtonStyle.danger,
                       custom_id="ticket_appeal")
    async def appeal(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketAppealModal())


async def _do_streamer_accept(interaction: discord.Interaction):
    """لا يعتمد صانعًا إلا من طلب معلّق مرتبط بنفس تذكرة الستريمر."""
    if not interaction.guild or staff_level(interaction.user) < 3:
        return await interaction.response.send_message(
            "❌ للمشرف فما فوق.", ephemeral=True)
    ch = interaction.channel
    topic = getattr(ch, "topic", None) if isinstance(ch, discord.TextChannel) else None
    parts = topic.split("|") if topic and topic.startswith("ticket|") else []
    if len(parts) != 3 or parts[2] != "streamer":
        return await interaction.response.send_message(
            "❌ زر المراجعة ده خاص بتذكرة تقديم ستريمر صحيحة.", ephemeral=True)
    try:
        opener_id = int(parts[1])
    except (TypeError, ValueError):
        return await interaction.response.send_message(
            "❌ معرفتش صاحب التذكرة.", ephemeral=True)
    application = _db.execute(
        "SELECT id,platforms_json,status FROM streamer_applications "
        "WHERE guild_id=? AND user_id=? AND ticket_channel_id=?",
        (interaction.guild.id, opener_id, ch.id),
    ).fetchone()
    if not application or application[2] in ("approved", "rejected", "cancelled"):
        return await interaction.response.send_message(
            "❌ مفيش طلب معلّق مرتبط بالتذكرة دي؛ مش هاعتمد الحساب تلقائيًا.",
            ephemeral=True,
        )
    review_key = (interaction.guild.id, ch.id)
    if review_key in _STREAMER_REVIEW_INFLIGHT:
        return await interaction.response.send_message(
            "⏳ الطلب ده بيتراجع بالفعل.", ephemeral=True)
    _STREAMER_REVIEW_INFLIGHT.add(review_key)
    try:
        if application[2] == "pending":
            _db.execute(
                "UPDATE streamer_applications SET status='approving',reviewed_by=? "
                "WHERE id=? AND status='pending'",
                (interaction.user.id, application[0]),
            )
            _db.commit()
        await interaction.response.defer(ephemeral=True)
        try:
            result = await create_streamer_hub(
                interaction.guild, opener_id, refresh_select=False,
            )
        except Exception as ex:
            log.exception("فشل اعتماد طلب الستريمر %s", application[0])
            _db.execute(
                "UPDATE streamer_applications SET status='pending' "
                "WHERE id=? AND status='approving'",
                (application[0],),
            )
            _db.commit()
            return await interaction.followup.send(
                f"❌ حصل خطأ أثناء الاعتماد؛ الطلب ما زال للمراجعة ويمكن إعادة المحاولة. ({ex})",
                ephemeral=True,
            )
        if result.startswith("❌"):
            _db.execute(
                "UPDATE streamer_applications SET status='pending' "
                "WHERE id=? AND status='approving'",
                (application[0],),
            )
            _db.commit()
            return await interaction.followup.send(result, ephemeral=True)

        try:
            platforms = json.loads(application[1] or "{}")
        except (TypeError, json.JSONDecodeError):
            platforms = {}
        if not isinstance(platforms, dict):
            platforms = {}
        platforms = {
            platform: str(handle).strip()
            for platform, handle in platforms.items()
            if platform in C.PLATFORM_META and isinstance(handle, str) and handle.strip()
        }
        sync_errors = []
        if platforms:
            row = _db.execute(
                "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
                (interaction.guild.id, opener_id),
            ).fetchone()
            try:
                merged = json.loads(row[0] or "{}") if row else {}
            except (TypeError, json.JSONDecodeError):
                merged = {}
            if not isinstance(merged, dict):
                merged = {}
            merged.update(platforms)
            _db.execute(
                "INSERT INTO streamers(guild_id,user_id,platforms) VALUES(?,?,?) "
                "ON CONFLICT(guild_id,user_id) DO UPDATE SET platforms=excluded.platforms",
                (interaction.guild.id, opener_id, json.dumps(merged, ensure_ascii=False)),
            )
            _db.commit()
            try:
                member = interaction.guild.get_member(opener_id)
                sync_errors = await _sync_streamer_platform_channels(
                    interaction.guild, opener_id, member,
                )
            except Exception as ex:
                log.exception("تعذّرت مزامنة منصات طلب الستريمر %s", application[0])
                sync_errors = [f"تعذّرت مزامنة قنوات المنصات: {ex}"]
        _db.execute(
            "UPDATE streamer_applications SET status='approved',reviewed_by=?,reviewed_at=? "
            "WHERE id=? AND status='approving'",
            (interaction.user.id, time.time(), application[0]),
        )
        _db.commit()
        try:
            await refresh_streamer_select(interaction.guild)
        except Exception:
            log.exception("تعذّر تحديث قائمة صناع المحتوى بعد قبول الطلب %s", application[0])
        if sync_errors:
            result += "\n⚠️ الاعتماد تم، لكن مزامنة بعض القنوات تحتاج مراجعة:\n" + "\n".join(
                f"• {error}" for error in sync_errors[:5]
            )
        await interaction.followup.send(result, ephemeral=False)
    finally:
        _STREAMER_REVIEW_INFLIGHT.discard(review_key)


async def _do_streamer_reject(interaction: discord.Interaction):
    """يرفض طلبًا معلّقًا مرتبطًا بالتذكرة دون إنشاء سجل صانع أو منحه رتبة."""
    if not interaction.guild or staff_level(interaction.user) < 3:
        return await interaction.response.send_message(
            "❌ للمشرف فما فوق.", ephemeral=True)
    ch = interaction.channel
    topic = getattr(ch, "topic", None) if isinstance(ch, discord.TextChannel) else None
    parts = topic.split("|") if topic and topic.startswith("ticket|") else []
    if len(parts) != 3 or parts[2] != "streamer":
        return await interaction.response.send_message(
            "❌ زر المراجعة ده خاص بتذكرة تقديم ستريمر صحيحة.", ephemeral=True)
    try:
        opener_id = int(parts[1])
    except (TypeError, ValueError):
        return await interaction.response.send_message(
            "❌ معرفتش صاحب التذكرة.", ephemeral=True)
    cursor = _db.execute(
        "UPDATE streamer_applications SET status='rejected',reviewed_by=?,reviewed_at=? "
        "WHERE guild_id=? AND user_id=? AND ticket_channel_id=? AND status='pending'",
        (interaction.user.id, time.time(), interaction.guild.id, opener_id, ch.id),
    )
    _db.commit()
    if cursor.rowcount != 1:
        return await interaction.response.send_message(
            "❌ مفيش طلب معلّق مرتبط بالتذكرة دي لرفضه.", ephemeral=True)
    await interaction.response.send_message(
        f"⛔ تم رفض طلب صانع المحتوى لصاحب التذكرة <@{opener_id}>. "
        "ممكن تقفل التذكرة بعد إرسال أي توضيح مناسب.",
        allowed_mentions=discord.AllowedMentions.none(),
    )


class StreamerTicketAcceptView(_SafeView):
    """زر قبول داخل تذكرة التقديم — بينشئ قسم الستريمر فورًا.
    ملاحظة: الـ custom_id "ticket_st_accept" مشترك مع _AcceptButton عمدًا
    (نمط توافق): رسايل التذاكر القديمة بعد restart بتلاقي الماندل هنا."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="✅ قبول وإنشاء قسم الستريمر | Approve",
                       style=discord.ButtonStyle.success, custom_id="ticket_st_accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _do_streamer_accept(interaction)


class _AcceptButton(discord.ui.Button):
    """زر القبول — Button subclass عشان يتسريالز صح في الرسائل.
    الـ custom_id المشترك مع StreamerTicketAcceptView مقصود (نمط توافق):
    بعد أي restart الضغط على الزر القديم بيوصل لنفس المنطق المشترك."""

    def __init__(self):
        super().__init__(label="✅ قبول وإنشاء قسم الستريمر | Approve",
                         style=discord.ButtonStyle.success,
                         custom_id="ticket_st_accept")

    async def callback(self, interaction: discord.Interaction):
        await _do_streamer_accept(interaction)


class _RejectButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="⛔ رفض الطلب | Reject",
                         style=discord.ButtonStyle.danger,
                         custom_id="ticket_st_reject")

    async def callback(self, interaction: discord.Interaction):
        await _do_streamer_reject(interaction)


class TicketCloseView(_SafeView):
    def __init__(self, with_accept: bool = False):
        super().__init__(timeout=None)
        if with_accept:
            self.add_item(_AcceptButton())

    @discord.ui.button(label="🔒 إغلاق + حفظ Transcript | Close",
                       style=discord.ButtonStyle.danger, custom_id="ticket_close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        ch = interaction.channel
        member = interaction.user
        opener_id = None
        if isinstance(ch, discord.abc.Messageable) and getattr(ch, "topic", None) \
                and ch.topic.startswith("ticket|"):
            try:
                opener_id = int(ch.topic.split("|")[1])
            except Exception:
                pass
        allowed = (isinstance(member, discord.Member) and staff_level(member) >= 2) \
            or member.id == opener_id
        if not allowed:
            return await interaction.response.send_message("❌ ده مش تذكرة ليك.",
                                                           ephemeral=True)
        if ch.id in _CLOSING_CHANNELS:
            return await interaction.response.send_message(
                "⏳ التذكرة بتتقفل دلوقتي بالفعل...", ephemeral=True)
        topic_parts = ch.topic.split("|") if getattr(ch, "topic", None) else []
        if len(topic_parts) == 3 and topic_parts[2] == "streamer" and opener_id is not None:
            application = _db.execute(
                "SELECT status FROM streamer_applications "
                "WHERE guild_id=? AND user_id=? AND ticket_channel_id=?",
                (interaction.guild.id, opener_id, ch.id),
            ).fetchone()
            if application and application[0] == "approving":
                return await interaction.response.send_message(
                    "⏳ طلب الستريمر بيتعتمد دلوقتي؛ استنى ما يخلص قبل إغلاق التذكرة.",
                    ephemeral=True,
                )
            try:
                _cancel_pending_streamer_application(
                    interaction.guild.id, opener_id, ch.id, reviewer_id=member.id,
                )
            except Exception:
                log.exception("تعذّر إلغاء طلب الستريمر قبل إغلاق التذكرة %s", ch.id)
                return await interaction.response.send_message(
                    "❌ ماقدرتش أغيّر حالة الطلب بأمان؛ التذكرة ما اتقفلتش.",
                    ephemeral=True,
                )
            latest = _db.execute(
                "SELECT status FROM streamer_applications "
                "WHERE guild_id=? AND user_id=? AND ticket_channel_id=?",
                (interaction.guild.id, opener_id, ch.id),
            ).fetchone()
            if latest and latest[0] == "approving":
                return await interaction.response.send_message(
                    "⏳ طلب الستريمر بدأ اعتماده للتو؛ استنى ما يخلص قبل إغلاق التذكرة.",
                    ephemeral=True,
                )
        _CLOSING_CHANNELS.add(ch.id)
        try:
            await interaction.response.send_message("🔒 بتسجل وقفل التذكرة...")
            # Transcript كامل في سجل الإدارة قبل الحذف (UTF-8 BytesIO + توقيت مصر)
            try:
                lines = []
                async for m in ch.history(limit=500, oldest_first=True):
                    ts = m.created_at.astimezone(C.BOT_TZ).strftime("%Y-%m-%d %H:%M")
                    lines.append(f"[{ts} {C.TIMEZONE}] {m.author}: {m.content or '<embed/attachment>'}")
                transcript = "\n".join(lines) or "(فارغة)"
                log_ch = await log_channel(interaction.guild, C.CH_PUNISH_LOG)
                if log_ch:
                    buf = io.BytesIO(transcript.encode("utf-8"))
                    f = discord.File(buf, filename=f"transcript-{ch.name}.txt")
                    e = discord.Embed(
                        title=f"📄 Transcript — {ch.name}",
                        description=(f"التذكرة اتقفلت من {member.mention}\n"
                                     f"🕒 {C.discord_ts_full(time.time())}"),
                        color=0x95A5A6, timestamp=discord.utils.utcnow())
                    await log_ch.send(embed=e, file=f)
            except Exception:
                pass
            await asyncio.sleep(3)
            try:
                await ch.delete(reason=f"تذكرة مقفولة من {member}")
            except Exception:
                pass
        finally:
            _CLOSING_CHANNELS.discard(ch.id)


_LIVE_URL_DOMAINS = {
    "youtube": ("youtube.com", "youtu.be"),
    "twitch": ("twitch.tv",),
    "kick": ("kick.com",),
    "tiktok": ("tiktok.com",),
    "facebook": ("facebook.com", "fb.com", "fb.watch"),
}


def _safe_live_url(platform: str, value: str) -> str | None:
    """يقبل HTTPS على نطاق منصة البث المحددة فقط، ويرفض بيانات الدخول والمنافذ غير القياسية."""
    if platform not in _LIVE_URL_DOMAINS or not value:
        return None
    candidate = value.strip()
    if not candidate or re.search(r"[\x00-\x20\x7f]", candidate):
        return None
    try:
        parsed = urllib.parse.urlsplit(candidate)
        host = (parsed.hostname or "").casefold().rstrip(".")
        port = parsed.port
    except (ValueError, UnicodeError):
        return None
    if (parsed.scheme.casefold() != "https" or not host
            or parsed.username is not None or parsed.password is not None
            or (port is not None and port != 443)):
        return None
    allowed = _LIVE_URL_DOMAINS[platform]
    if not any(host == domain or host.endswith("." + domain) for domain in allowed):
        return None
    if not parsed.path.startswith("/"):
        return None
    return candidate


def _streamer_channel_id(guild_id: int, user_id: int,
                         platform: str, kind: str = "live") -> int | None:
    row = _db.execute(
        "SELECT channel_id FROM streamer_channels "
        "WHERE guild_id=? AND user_id=? AND platform=? AND kind=? AND active=1",
        (guild_id, user_id, platform, kind),
    ).fetchone()
    return int(row[0]) if row else None


def _streamer_platform_state(guild_id: int, user_id: int, platform: str):
    row = _db.execute(
        "SELECT is_live, auto_live, live_until, last_video_id "
        "FROM streamer_platform_state WHERE guild_id=? AND user_id=? AND platform=?",
        (guild_id, user_id, platform),
    ).fetchone()
    return row or (0, 0, 0.0, None)


def _refresh_streamer_live_summary(guild_id: int, user_id: int) -> None:
    states = _db.execute(
        "SELECT platform,is_live,auto_live,live_until,last_video_id "
        "FROM streamer_platform_state WHERE guild_id=? AND user_id=?",
        (guild_id, user_id),
    ).fetchall()
    live = [row for row in states if row[1]]
    order = {platform: index for index, platform in enumerate(C.PLATFORM_META)}
    live.sort(key=lambda row: order.get(row[0], 999))
    youtube_state = next((row for row in states if row[0] == "youtube"), None)
    _db.execute(
        "UPDATE streamers SET is_live=?, auto_live=?, live_platform=?, live_until=?, last_video_id=? "
        "WHERE guild_id=? AND user_id=?",
        (int(bool(live)), int(any(row[2] for row in live)),
         live[0][0] if live else None,
         max((float(row[3] or 0) for row in live), default=0.0),
         youtube_state[4] if youtube_state else None, guild_id, user_id),
    )


async def _publish_live_alert(guild: discord.Guild, member: discord.Member | None,
                              ch: discord.TextChannel, fr: discord.Role | None,
                              plat: str, safe_url: str | None = None,
                              stream_title: str | None = None,
                              viewers: int | None = None,
                              auto_detected: bool = False,
                              video_id: str | None = None,
                              extra_thumb: str | None = None) -> tuple[bool, None]:
    """ينشر التنبيه في قناة هذا الصانع وهذه المنصة فقط، بقالب اللون الذي اختاره."""
    p_em, p_nm = C.PLATFORM_META.get(plat, ("🔴", "YouTube"))
    theme_key = "platform"
    if member is not None:
        theme_row = _db.execute(
            "SELECT theme_key FROM streamers WHERE guild_id=? AND user_id=?",
            (guild.id, member.id),
        ).fetchone()
        if theme_row and theme_row[0] in C.STREAMER_THEMES:
            theme_key = theme_row[0]
    theme = C.STREAMER_THEMES.get(theme_key, C.STREAMER_THEMES["platform"])
    p_col = theme["color"] or C.PLATFORM_COLORS.get(plat, 0xFF0000)
    sname = member.display_name if member is not None else f"{p_nm} Streamer"
    headline = (stream_title or "").strip()[:200] or f"{sname} دخل لايف على {p_nm}!"
    desc_lines = [f"### 🎬 **{headline}**"]
    if fr is not None and not auto_detected:
        desc_lines.append(f"> {fr.mention}")
    if isinstance(viewers, int) and viewers > 0:
        desc_lines.append(f"> 👥 المشاهدون الآن: **`{viewers:,}`**")
    if safe_url:
        desc_lines.append(f"> ▶️ [**اضغط هنا لمشاهدة البث على {p_nm}**]({safe_url})")
    desc_lines.append(f"-# ✦ {p_nm} Live • {'Auto-Detected Free Alert' if auto_detected else 'Come Hang Out!'}")

    e = discord.Embed(
        title=f"{p_em} مباشر الآن — {C.beautify_en(p_nm)} ｜ 𝗟𝗶𝘃𝗲 𝗡𝗼𝘄",
        description="\n".join(desc_lines),
        color=p_col, timestamp=discord.utils.utcnow())
    if member is not None:
        e.set_author(name=member.display_name, icon_url=member.display_avatar.url)
    if extra_thumb:
        e.set_thumbnail(url=extra_thumb)
    elif plat == "youtube" and video_id:
        e.set_thumbnail(url=f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg")
    elif member is not None:
        e.set_thumbnail(url=member.display_avatar.url)
    e.set_footer(text=f"✦ بث {p_nm} • القالب: {theme['label']} ｜ {C.SERVER_NAME}")

    btns = discord.ui.View(timeout=None)
    if safe_url:
        btns.add_item(discord.ui.Button(label=f"▶️ شاهد على {p_nm} ｜ Watch Now", url=safe_url))

    live_png = None
    try:
        lbuf = await make_live_card(
            member, plat,
            stream_title=stream_title or f"{sname} Live on {p_nm}",
            fallback_name=sname,
            theme_color=p_col,
        )
        live_png = lbuf.getvalue()
        e.set_image(url="attachment://live_now.png")
    except Exception:
        live_png = None

    # وجهة النشر الوحيدة لهذه المنصة هي قناة هذا الصانع المخصصة لها.
    try:
        await ch.send(
            content=fr.mention if fr else None,
            embed=e,
            file=discord.File(io.BytesIO(live_png), "live_now.png") if live_png else None,
            view=btns if safe_url else None,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[fr] if fr else False))
    except Exception:
        return False, None

    # لا توجد قنوات عامة منفصلة للمنصات؛ غرفة الصانع هي وجهة البث الوحيدة.
    # إشعار ذكي فوري في حالة البوت على اليمين بأن هناك بثًا مباشرًا الآن
    push_presence_alert(
        "live",
        f"🔴 {sname[:24]} مباشر الآن على {p_nm}!",
        ttl_seconds=3 * 3600,
        status=discord.Status.dnd,
    )
    return True, None


class _StreamerGoLiveSelect(discord.ui.Select):
    def __init__(self, owner_id: int, platforms: dict[str, str]):
        options = [
            discord.SelectOption(
                label=name, value=key, description=str(platforms[key])[:100], emoji=emoji,
            )
            for key, (emoji, name) in C.PLATFORM_META.items()
            if platforms.get(key)
        ]
        super().__init__(
            placeholder="اختر المنصة التي ستبث عليها",
            min_values=1, max_values=1, options=options,
            custom_id="streamer_go_live_platform_select",
        )
        self.owner_id = owner_id

    async def callback(self, interaction: discord.Interaction):
        if (interaction.guild is None or interaction.user.id != self.owner_id
                or not _is_registered_streamer(interaction.guild_id, self.owner_id)):
            return await interaction.response.send_message(
                "🔒 اختيار منصة الإعلان متاح لصانع المحتوى صاحب الحساب فقط.", ephemeral=True
            )
        row = _db.execute(
            "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, self.owner_id),
        ).fetchone()
        current = json.loads(row[0] or "{}") if row and row[0] else {}
        platform = self.values[0]
        if platform not in C.PLATFORM_META or not current.get(platform):
            return await interaction.response.send_message(
                "⚠️ الحساب لم يعد مربوطًا. حدّث بيانات منصاتك أولًا.", ephemeral=True,
            )
        if _streamer_channel_id(interaction.guild_id, self.owner_id, platform, "live") is None:
            return await interaction.response.send_message(
                "⚠️ قناة هذه المنصة غير جاهزة بعد؛ شغّل `/update` أو أبلغ الإدارة.",
                ephemeral=True,
            )
        await interaction.response.send_modal(StreamerLiveModal(self.owner_id, platform))


class StreamerGoLiveView(_SafeView):
    def __init__(self, owner_id: int, platforms: dict[str, str]):
        super().__init__(timeout=120)
        self.add_item(_StreamerGoLiveSelect(owner_id, platforms))


class StreamerLiveModal(_SafeModal):
    def __init__(self, target_uid: int, platform_key: str):
        super().__init__(title="🔴 إعلان بث مباشر")
        self.target_uid = target_uid
        self.platform_key = platform_key
        self.stream_url = discord.ui.Label(text="رابط البث المباشر (اختياري)", component=discord.ui.TextInput(
            placeholder="https://…",
            required=False,
            max_length=300,
        ))
        self.add_item(self.stream_url)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        if member.id != self.target_uid or not _is_registered_streamer(guild.id, member.id):
            return await interaction.response.send_message(
                "🔒 إعلان البث متاح لصاحب حساب صانع المحتوى فقط.", ephemeral=True,
            )
        row = _db.execute(
            "SELECT followers_role_id, platforms FROM streamers WHERE guild_id=? AND user_id=?",
            (guild.id, member.id),
        ).fetchone()
        if not row:
            return await interaction.response.send_message(
                "❌ لا توجد بيانات صانع محتوى لهذا العضو.", ephemeral=True)
        followers_role_id, plats_json = row
        platforms = json.loads(plats_json or "{}")
        if self.platform_key not in platforms:
            return await interaction.response.send_message(
                "⚠️ المنصة لم تعد مرتبطة. حدّث بيانات منصاتك ثم أعد المحاولة.", ephemeral=True)
        now = time.time()
        _is_live, _auto, live_until, _last_video = _streamer_platform_state(
            guild.id, member.id, self.platform_key)
        if now < live_until:
            return await interaction.response.send_message(
                f"⏳ متاح الإعلان التالي {C.discord_ts_full(live_until)} (مهلة 4 ساعات لكل منصة).",
                ephemeral=True,
            )
        ch_id = _streamer_channel_id(guild.id, member.id, self.platform_key, "live")
        ch = guild.get_channel(ch_id) if ch_id else None
        if not isinstance(ch, discord.TextChannel):
            return await interaction.response.send_message(
                "❌ قناة المنصة غير موجودة؛ أعد مزامنتها باستخدام `/update` أو أبلغ الإدارة.",
                ephemeral=True,
            )
        raw_url = (self.stream_url.component.value or "").strip()
        safe_url = _safe_live_url(self.platform_key, raw_url) if raw_url else None
        if raw_url and safe_url is None:
            return await interaction.response.send_message(
                "❌ الرابط غير صالح لهذه المنصة. استخدم رابط HTTPS رسميًا أو اتركه فارغًا.",
                ephemeral=True,
            )
        flight_key = (guild.id, member.id, self.platform_key)
        if flight_key in _STREAM_PLATFORM_IN_FLIGHT:
            return await interaction.response.send_message(
                "⏳ يجري تجهيز إعلان لهذه المنصة بالفعل؛ انتظر لحظة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        _STREAM_PLATFORM_IN_FLIGHT.add(flight_key)
        try:
            platform_name = C.PLATFORM_META.get(self.platform_key, ("🔴", "YouTube"))[1]
            followers_role = guild.get_role(followers_role_id) if followers_role_id else None
            ok, _ = await _publish_live_alert(
                guild, member, ch, followers_role, self.platform_key,
                safe_url=safe_url, auto_detected=False,
            )
            if not ok:
                return await interaction.followup.send(
                    "⚠️ تعذّر النشر في قناة هذه المنصة؛ تحقّق من صلاحيات البوت.", ephemeral=True)
            _db.execute(
                "INSERT INTO streamer_platform_state "
                "(guild_id,user_id,platform,is_live,auto_live,live_until) VALUES(?,?,?,1,0,?) "
                "ON CONFLICT(guild_id,user_id,platform) DO UPDATE SET "
                "is_live=1,auto_live=0,live_until=excluded.live_until",
                (guild.id, member.id, self.platform_key, now + C.LIVE_COOLDOWN_SECONDS),
            )
            _refresh_streamer_live_summary(guild.id, member.id)
            _db.commit()
            await interaction.followup.send(
                f"🚀 نُشر إعلان **{platform_name}** في قناته المخصصة لك: {ch.mention}.",
                ephemeral=True,
            )
        finally:
            _STREAM_PLATFORM_IN_FLIGHT.discard(flight_key)


def _is_registered_streamer(guild_id: int, user_id: int) -> bool:
    return _db.execute(
        "SELECT 1 FROM streamers WHERE guild_id=? AND user_id=?",
        (guild_id, user_id),
    ).fetchone() is not None


def _resolve_channel_streamer_owner(guild_id: int, channel_id: int) -> int | None:
    """يرجع صاحب قناة المنصة النشطة، مع دعم مراجع القنوات القديمة أثناء الترحيل."""
    row = _db.execute(
        "SELECT user_id FROM streamer_channels "
        "WHERE guild_id=? AND channel_id=? AND active=1 LIMIT 1",
        (guild_id, channel_id),
    ).fetchone()
    if row:
        return int(row[0])
    row = _db.execute(
        "SELECT user_id FROM streamers WHERE guild_id=? AND (ch_live=? OR ch_yt=? OR ch_fans=?)",
        (guild_id, channel_id, channel_id, channel_id),
    ).fetchone()
    return int(row[0]) if row else None


def _build_streamer_status_embed(guild: discord.Guild, target_uid: int,
                                 fallback_user: discord.abc.User | None = None) -> discord.Embed | None:
    """يبني لوحة خاصة تعرض حسابات الصانع وقنوات كل منصة وحالة البث المستقلة."""
    row = _db.execute(
        "SELECT platforms, category_id, followers_role_id, theme_key "
        "FROM streamers WHERE guild_id=? AND user_id=?",
        (guild.id, target_uid),
    ).fetchone()
    if not row:
        return None
    plats_s, category_id, followers_role_id, theme_key = row
    plats = json.loads(plats_s or "{}")
    target_m = guild.get_member(target_uid) or fallback_user
    theme = C.STREAMER_THEMES.get(theme_key, C.STREAMER_THEMES["platform"])
    e = discord.Embed(
        title="📺 لوحة قنواتك وحالة البث ｜ Creator Dashboard",
        color=theme["color"] or 0x9B59B6,
        timestamp=discord.utils.utcnow(),
    )
    if target_m:
        e.set_author(name=target_m.display_name, icon_url=target_m.display_avatar.url)
    lines = []
    for platform, (emoji, name) in C.PLATFORM_META.items():
        handle = plats.get(platform)
        if not handle:
            continue
        live_id = _streamer_channel_id(guild.id, target_uid, platform, "live")
        video_id = _streamer_channel_id(guild.id, target_uid, platform, "videos")
        state_live, state_auto, state_until, last_video = _streamer_platform_state(
            guild.id, target_uid, platform)
        line = f"{emoji} **{name}** — `{handle}`"
        if live_id:
            line += f"\n> 🔴 بث: <#{live_id}>" if state_live else f"\n> 📡 بث: <#{live_id}>"
        if video_id:
            line += f" • 🎞️ فيديوهات: <#{video_id}>"
        if state_live:
            source = "كشف تلقائي" if state_auto else "إعلان يدوي"
            line += f"\n> مباشر الآن ({source}) — ينتهي الكولداون {C.discord_ts_full(state_until)}"
        if last_video:
            line += f"\n> آخر فيديو مسجّل: `{last_video}`"
        lines.append(line)
    e.description = "\n\n".join(lines) if lines else (
        "لا توجد منصات مربوطة بعد؛ استخدم زر **🔗 ربط الحسابات** لتجهيز قنواتك تلقائيًا."
    )
    e.add_field(name="🎨 قالب التنبيهات", value=theme["label"], inline=True)
    category = guild.get_channel(category_id) if category_id else None
    if category is not None:
        e.add_field(name="📂 التصنيف", value=category.mention, inline=True)
    if followers_role_id:
        e.add_field(name="👥 رتبة المتابعين", value=f"<@&{followers_role_id}>", inline=True)
    e.set_footer(text="🔒 هذه اللوحة خاصة بك؛ التنبيهات تُنشر في قناة الصانع والمنصة المناسبة فقط.")
    return e


async def _save_streamer_platforms(interaction: discord.Interaction, target_uid: int,
                                   raw: dict[str, str | None]):
    """يحفظ منصات صاحب القناة بعد تحقّق فوري، ويرسل النتيجة له وحده."""
    if interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    if interaction.user.id != target_uid:
        return await interaction.response.send_message(
            "🔒 ربط الحسابات متاح لصانع المحتوى صاحب الحساب فقط.", ephemeral=True
        )
    await interaction.response.defer(ephemeral=True, thinking=True)
    gid = interaction.guild_id
    found: dict[str, str] = {}
    for plat, val in raw.items():
        if val and val.strip():
            k = _bare_platform(plat, val.strip())
            if k:
                found[plat] = k
    if not found:
        return await interaction.followup.send(
            "❌ اديني رابط أو اسم قناة صحيح على الأقل — مثال: `youtube.com/@اسمك` أو `twitch.tv/اسمك`.",
            ephemeral=True)

    # التحقق الفوري من قناة يوتيوب قبل الحفظ (يجيب channel_id الحقيقي UC...)
    yt_verified_cid = None
    if "youtube" in found:
        yt_key = found["youtube"]
        try:
            yt_verified_cid = await _yt_channel_id(yt_key)
        except Exception:
            yt_verified_cid = None
        if not yt_verified_cid:
            return await interaction.followup.send(
                f"❌ **تعذّر التحقق من قناة يوتيوب (`{yt_key}`)**!\n"
                "> تأكد إن الرابط أو الـ `@handle` صحيح وقناة عامة (مثال: `https://youtube.com/@YourHandle` أو `UC...`).\n"
                "-# لم يتم حفظ يوتيوب حتى تصحّح الرابط — باقي المنصات يمكنك حفظها بأي وقت.",
                ephemeral=True)

    row = _db.execute("SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
                      (gid, target_uid)).fetchone()
    merged = json.loads(row[0] or "{}") if row else {}
    yt_changed = ("youtube" in found and merged.get("youtube") != found["youtube"])
    merged.update(found)
    _db.execute(
        "INSERT INTO streamers (guild_id, user_id, platforms) VALUES (?,?,?) "
        "ON CONFLICT(guild_id, user_id) DO UPDATE SET platforms=excluded.platforms",
        (gid, target_uid, json.dumps(merged, ensure_ascii=False)))
    if yt_changed:
        _db.execute("UPDATE streamers SET last_video_id=NULL WHERE guild_id=? AND user_id=?",
                    (gid, target_uid))
        _db.execute(
            "UPDATE streamer_platform_state SET last_video_id=NULL "
            "WHERE guild_id=? AND user_id=? AND platform='youtube'",
            (gid, target_uid),
        )
    _db.commit()
    # تصفير عدّادات التأخير/الفشل للمنصات المحدّثة ليبدأ الكشف فورًا في الدورة القادمة
    for plat in found:
        dkey = (gid, target_uid, plat)
        STREAM_FAILS.pop(dkey, None)
        STREAM_DUE.pop(dkey, None)

    creator = interaction.guild.get_member(target_uid)
    if creator is None:
        try:
            creator = await interaction.guild.fetch_member(target_uid)
        except Exception:
            creator = None
    sync_errors = await _sync_streamer_platform_channels(
        interaction.guild, target_uid, creator,
    )
    channel_rows = _db.execute(
        "SELECT platform,kind,channel_id FROM streamer_channels "
        "WHERE guild_id=? AND user_id=? AND active=1 ORDER BY platform,kind",
        (gid, target_uid),
    ).fetchall()
    channel_lines = [
        f"{C.PLATFORM_META.get(platform, ('•', platform))[0]} "
        f"**{C.PLATFORM_META.get(platform, ('•', platform))[1]} / {kind}:** <#{channel_id}>"
        for platform, kind, channel_id in channel_rows
    ]

    lines = []
    for p, k in merged.items():
        em, nm = C.PLATFORM_META.get(p, ("•", p))
        extra_ok = f" ✅ (`{yt_verified_cid}`)" if (p == "youtube" and yt_verified_cid) else ""
        lines.append(f"{em} **{nm}** — `{k}`{extra_ok}")
    e = discord.Embed(
        title="📡 منصاتك اتربطت وتحدثت بنجاح ｜ Platforms Connected",
        description=(
            "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
            + "\n".join(lines)
            + "\n\n📂 **قنوات المنصات التي جُهّزت:**\n"
            + ("\n".join(channel_lines) if channel_lines else "لا توجد قنوات نشطة حاليًا.")
            + "\n\n✅ **الكشف تلقائي:** كل بث يُنشر في قناة صاحبه ومنصته، وفيديوهات YouTube في قناة منفصلة.\n"
            "-# ✦ افصل منصة من لوحة `/creator`؛ قناتها تُؤرشف مع الحفاظ على سجلها. قالب التنبيه من «🎨 قالب التنبيهات»."
        ),
        color=0x2ECC71, timestamp=discord.utils.utcnow())
    if sync_errors:
        e.add_field(
            name="⚠️ مزامنة القنوات غير مكتملة",
            value="\n".join(f"• {error}" for error in sync_errors[:5]),
            inline=False,
        )
    e.set_footer(text="مجّاني بالكامل — بدون أي مفاتيح API | Auto-Verified")
    await interaction.followup.send(
        embed=e, ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


class StreamerConnectModal(_SafeModal, title="🔗 ربط وتعديل منصات الستريمر"):
    """فورم ربط وتعديل الـ 5 منصات — كل label أقل من 45 حرفًا لمطابقة Discord API."""
    def __init__(self, target_uid: int, existing: dict[str, str] | None = None):
        super().__init__()
        self.target_uid = target_uid
        ex = existing or {}
        self.yt_in = discord.ui.Label(text="🔴 يوتيوب (رابط أو @handle)", component=discord.ui.TextInput(
            placeholder="https://youtube.com/@handle",
            default=ex.get("youtube", ""), required=False, max_length=120))
        self.tw_in = discord.ui.Label(text="🟣 تويتش (رابط أو اسم القناة)", component=discord.ui.TextInput(
            placeholder="twitch.tv/username",
            default=ex.get("twitch", ""), required=False, max_length=120))
        self.kk_in = discord.ui.Label(text="🟢 كيك Kick (رابط أو اسم القناة)", component=discord.ui.TextInput(
            placeholder="kick.com/username",
            default=ex.get("kick", ""), required=False, max_length=120))
        self.tt_in = discord.ui.Label(text="⚫ تيك توك (رابط أو @handle)", component=discord.ui.TextInput(
            placeholder="tiktok.com/@username",
            default=ex.get("tiktok", ""), required=False, max_length=120))
        self.fb_in = discord.ui.Label(text="🔵 فيسبوك (رابط أو اسم الصفحة)", component=discord.ui.TextInput(
            placeholder="facebook.com/pagename",
            default=ex.get("facebook", ""), required=False, max_length=120))
        for item in (self.yt_in, self.tw_in, self.kk_in, self.tt_in, self.fb_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.target_uid:
            return await interaction.response.send_message(
                "🔒 هذا النموذج خاص بصاحب حساب صانع المحتوى.", ephemeral=True
            )
        raw = {
            "youtube": self.yt_in.component.value,
            "twitch": self.tw_in.component.value,
            "kick": self.kk_in.component.value,
            "tiktok": self.tt_in.component.value,
            "facebook": self.fb_in.component.value,
        }
        await _save_streamer_platforms(interaction, self.target_uid, raw)


def _disconnect_streamer_platform(guild_id: int, user_id: int, platform: str) -> str:
    """يفصل حسابًا ويوقف كشفه، مع إبقاء مؤشرات الفيديو لمنع إعادة نشر القديم عند الربط مجددًا."""
    row = _db.execute(
        "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
        (guild_id, user_id),
    ).fetchone()
    if not row:
        return "❌ لا يوجد حساب بث مرتبط بهذا العضو."
    platforms = json.loads(row[0] or "{}")
    if not platforms:
        return "ℹ️ لا توجد منصات مرتبطة حاليًا."
    old_handle = platforms.get(platform)
    selected = list(platforms) if platform == "all" else [platform]
    if platform != "all" and platform not in platforms:
        return "ℹ️ هذه المنصة غير مرتبطة بحسابك."
    for key in selected:
        STREAM_DUE.pop((guild_id, user_id, key), None)
        STREAM_FAILS.pop((guild_id, user_id, key), None)
        if key != "all":
            _db.execute(
                "UPDATE streamer_platform_state SET is_live=0,auto_live=0,live_until=0 "
                "WHERE guild_id=? AND user_id=? AND platform=?",
                (guild_id, user_id, key),
            )
        platforms.pop(key, None)
    _db.execute(
        "UPDATE streamers SET platforms=? WHERE guild_id=? AND user_id=?",
        (json.dumps(platforms, ensure_ascii=False), guild_id, user_id),
    )
    if platform == "all":
        _db.execute(
            "UPDATE streamer_platform_state SET is_live=0,auto_live=0,live_until=0 "
            "WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        )
    _refresh_streamer_live_summary(guild_id, user_id)
    _db.commit()
    if platform == "all":
        return "🗑️ تم فصل جميع المنصات؛ ستُؤرشف قنواتها مع الاحتفاظ بسجل الرسائل."
    platform_name = C.PLATFORM_META.get(platform, ("•", platform))[1]
    return f"✅ تم فصل **{platform_name}** (`{old_handle}`)؛ ستُؤرشف قناته مع الاحتفاظ بسجلها."


class _StreamerDisconnectSelect(discord.ui.Select):
    def __init__(self, owner_id: int, platforms: dict[str, str]):
        options = []
        for key, handle in platforms.items():
            emoji, name = C.PLATFORM_META.get(key, ("•", key))
            options.append(discord.SelectOption(
                label=name[:100], value=key, description=str(handle)[:100], emoji=emoji,
            ))
        options.append(discord.SelectOption(
            label="فصل جميع المنصات", value="all", description="إيقاف كل عمليات الكشف التلقائي",
            emoji="🗑️",
        ))
        super().__init__(
            placeholder="اختر المنصة التي تريد فصلها",
            min_values=1, max_values=1, options=options[:25],
            custom_id="streamer_disconnect_select",
        )
        self.owner_id = owner_id

    async def callback(self, interaction: discord.Interaction):
        if interaction.guild is None or interaction.user.id != self.owner_id:
            return await interaction.response.send_message(
                "🔒 هذا الاختيار خاص بصاحب حساب صانع المحتوى.", ephemeral=True
            )
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = _disconnect_streamer_platform(
            interaction.guild_id, self.owner_id, self.values[0],
        )
        sync_errors = await _sync_streamer_platform_channels(
            interaction.guild, self.owner_id,
        )
        if sync_errors:
            result += "\n⚠️ تعذّر إكمال مزامنة القنوات: " + "؛ ".join(sync_errors[:3])
        await interaction.edit_original_response(content=result, embed=None, view=None)


class StreamerDisconnectView(_SafeView):
    def __init__(self, owner_id: int, platforms: dict[str, str]):
        super().__init__(timeout=120)
        self.add_item(_StreamerDisconnectSelect(owner_id, platforms))


class _StreamerPreviewSelect(discord.ui.Select):
    def __init__(self, owner_id: int, platforms: dict[str, str]):
        options = [
            discord.SelectOption(label=name, value=key, emoji=emoji)
            for key, (emoji, name) in C.PLATFORM_META.items()
            if platforms.get(key)
        ]
        super().__init__(
            placeholder="اختر منصة لمعاينة البطاقة",
            min_values=1, max_values=1, options=options[:25],
            custom_id="streamer_preview_select",
        )
        self.owner_id = owner_id

    async def callback(self, interaction: discord.Interaction):
        if (interaction.guild is None or interaction.user.id != self.owner_id
                or not _is_registered_streamer(interaction.guild_id, self.owner_id)):
            return await interaction.response.send_message(
                "🔒 هذه المعاينة خاصة بصاحب حساب صانع المحتوى.", ephemeral=True
            )
        platform = self.values[0]
        row = _db.execute(
            "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, self.owner_id),
        ).fetchone()
        connected = json.loads(row[0] or "{}") if row and row[0] else {}
        if not connected.get(platform):
            return await interaction.response.send_message(
                "⚠️ هذه المنصة لم تعد مرتبطة بحسابك.", ephemeral=True
            )
        emoji, name = C.PLATFORM_META.get(platform, ("🔴", "YouTube"))
        theme_row = _db.execute(
            "SELECT theme_key FROM streamers WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, self.owner_id),
        ).fetchone()
        theme_key = theme_row[0] if theme_row and theme_row[0] in C.STREAMER_THEMES else "platform"
        theme = C.STREAMER_THEMES[theme_key]
        theme_color = theme["color"] or C.PLATFORM_COLORS.get(platform, 0xFF0000)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            card = await make_live_card(
                interaction.user, platform,
                stream_title=f"{interaction.user.display_name} Live on {name}",
                theme_color=theme_color,
            )
            embed = discord.Embed(
                title=f"{emoji} معاينة بطاقة البث — {C.beautify_en(name)}",
                description=(
                    f"هذه معاينة خاصة لك بقالب **{theme['label']}**؛ "
                    "لن يُنشر أي تنبيه ولن يبدأ كولداون."
                ),
                color=theme_color,
            )
            embed.set_image(url="attachment://live_preview.png")
            await interaction.followup.send(
                embed=embed, file=discord.File(card, filename="live_preview.png"),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as ex:
            log.warning("تعذّرت معاينة بطاقة البث للعضو %s: %s", self.owner_id, ex)
            await interaction.followup.send(
                "⚠️ تعذّر تجهيز المعاينة الآن.", ephemeral=True
            )


class StreamerPreviewView(_SafeView):
    def __init__(self, owner_id: int, platforms: dict[str, str]):
        super().__init__(timeout=120)
        self.add_item(_StreamerPreviewSelect(owner_id, platforms))


class _StreamerThemeSelect(discord.ui.Select):
    def __init__(self, owner_id: int, current: str = "platform"):
        options = [
            discord.SelectOption(
                label=theme["label"], value=key,
                description=("لون المنصة التي تبث عليها" if key == "platform" else "قالب جاهز لإعلانات البث"),
                default=(key == current),
            )
            for key, theme in C.STREAMER_THEMES.items()
        ]
        super().__init__(
            placeholder="اختر قالب بطاقة البث",
            min_values=1, max_values=1, options=options,
            custom_id="streamer_theme_select",
        )
        self.owner_id = owner_id

    async def callback(self, interaction: discord.Interaction):
        if (interaction.guild is None or interaction.user.id != self.owner_id
                or not _is_registered_streamer(interaction.guild_id, self.owner_id)):
            return await interaction.response.send_message(
                "🔒 تغيير القالب خاص بصاحب حساب صانع المحتوى.", ephemeral=True
            )
        theme_key = self.values[0]
        if theme_key not in C.STREAMER_THEMES:
            return await interaction.response.send_message("❌ القالب غير صالح.", ephemeral=True)
        _db.execute(
            "UPDATE streamers SET theme_key=? WHERE guild_id=? AND user_id=?",
            (theme_key, interaction.guild_id, self.owner_id),
        )
        _db.commit()
        theme = C.STREAMER_THEMES[theme_key]
        embed = discord.Embed(
            title="🎨 تم حفظ قالب قناتك",
            description=(
                f"**القالب الحالي:** {theme['label']}\n"
                "سيُستخدم في بطاقات البث والتنبيهات القادمة. يمكنك تغييره من اللوحة في أي وقت."
            ),
            color=theme["color"] or 0x5865F2,
        )
        await interaction.response.edit_message(
            content=None, embed=embed, view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class StreamerThemeView(_SafeView):
    def __init__(self, owner_id: int, current: str = "platform"):
        super().__init__(timeout=120)
        self.add_item(_StreamerThemeSelect(owner_id, current))


class StreamerLiveButtonView(_SafeView):
    """لوحة إعداد خاصة تُعرض ephemeral؛ لا تحتاج قناة تحكم عامة لكل صانع."""
    def __init__(self):
        super().__init__(timeout=900)

    def _owner(self, interaction: discord.Interaction) -> int | None:
        if (interaction.guild is None or not isinstance(interaction.user, discord.Member)
                or not _is_registered_streamer(interaction.guild_id, interaction.user.id)):
            return None
        return interaction.user.id

    @discord.ui.button(label="🔴 أعلن بثًا مباشرًا",
                       style=discord.ButtonStyle.danger,
                       custom_id="streamer_go_live_btn", row=0)
    async def go_live(self, interaction: discord.Interaction, button: discord.ui.Button):
        owner_uid = self._owner(interaction)
        if owner_uid is None:
            return await interaction.response.send_message(
                "🔒 هذه الأدوات لصانع المحتوى المعتمد فقط.", ephemeral=True)
        row = _db.execute(
            "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, owner_uid),
        ).fetchone()
        platforms = json.loads(row[0] or "{}") if row and row[0] else {}
        platforms = {key: value for key, value in platforms.items()
                     if key in C.PLATFORM_META and value}
        if not platforms:
            return await interaction.response.send_message(
                "🔗 اربط حساب منصة واحدة على الأقل من زر «🔗 ربط الحسابات» أولًا.",
                ephemeral=True,
            )
        await interaction.response.send_message(
            "اختر المنصة التي ستبث عليها، ثم أضف رابط البث إن كان متاحًا.",
            view=StreamerGoLiveView(owner_uid, platforms),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="🔗 ربط الحسابات",
                       style=discord.ButtonStyle.success,
                       custom_id="streamer_connect_btn", row=0)
    async def connect_platforms(self, interaction: discord.Interaction, button: discord.ui.Button):
        owner_uid = self._owner(interaction)
        if owner_uid is None:
            return await interaction.response.send_message(
                "🔒 ربط الحسابات متاح لصانع المحتوى المعتمد فقط.", ephemeral=True)
        row = _db.execute(
            "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, owner_uid),
        ).fetchone()
        existing = json.loads(row[0] or "{}") if row and row[0] else {}
        await interaction.response.send_modal(StreamerConnectModal(owner_uid, existing))

    @discord.ui.button(label="📊 حالة قنواتي",
                       style=discord.ButtonStyle.secondary,
                       custom_id="streamer_status_btn", row=0)
    async def my_dashboard(self, interaction: discord.Interaction, button: discord.ui.Button):
        owner_uid = self._owner(interaction)
        if owner_uid is None:
            return await interaction.response.send_message(
                "🔒 لوحة القنوات لصانع المحتوى المعتمد فقط.", ephemeral=True)
        embed = _build_streamer_status_embed(interaction.guild, owner_uid, interaction.user)
        if embed is None:
            return await interaction.response.send_message("❌ لا توجد بيانات حساب لهذا العضو.", ephemeral=True)
        await interaction.response.send_message(
            embed=embed, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="🗑️ فصل منصة",
                       style=discord.ButtonStyle.danger,
                       custom_id="streamer_disconnect_btn", row=1)
    async def disconnect_platform(self, interaction: discord.Interaction, button: discord.ui.Button):
        owner_uid = self._owner(interaction)
        if owner_uid is None:
            return await interaction.response.send_message(
                "🔒 فصل الحسابات متاح لصانع المحتوى المعتمد فقط.", ephemeral=True)
        row = _db.execute(
            "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, owner_uid),
        ).fetchone()
        platforms = json.loads(row[0] or "{}") if row and row[0] else {}
        if not platforms:
            return await interaction.response.send_message(
                "ℹ️ لا توجد منصات مرتبطة حاليًا.", ephemeral=True)
        await interaction.response.send_message(
            "اختر منصة للفصل؛ قناتها ستُؤرشف مع الاحتفاظ بتاريخها.",
            view=StreamerDisconnectView(owner_uid, platforms),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="👁️ معاينة البطاقة",
                       style=discord.ButtonStyle.secondary,
                       custom_id="streamer_preview_btn", row=1)
    async def preview_live(self, interaction: discord.Interaction, button: discord.ui.Button):
        owner_uid = self._owner(interaction)
        if owner_uid is None:
            return await interaction.response.send_message(
                "🔒 المعاينة لصانع المحتوى المعتمد فقط.", ephemeral=True)
        row = _db.execute(
            "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, owner_uid),
        ).fetchone()
        platforms = json.loads(row[0] or "{}") if row and row[0] else {}
        platforms = {key: value for key, value in platforms.items()
                     if key in C.PLATFORM_META and value}
        if not platforms:
            return await interaction.response.send_message(
                "اربط منصة أولًا كي تتمكن من معاينة البطاقة.", ephemeral=True)
        await interaction.response.send_message(
            "اختر منصة لمعاينة البطاقة؛ لا يُنشر شيء ولا يبدأ الكولداون.",
            view=StreamerPreviewView(owner_uid, platforms),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="🎨 قالب التنبيهات",
                       style=discord.ButtonStyle.secondary,
                       custom_id="streamer_theme_btn", row=2)
    async def choose_theme(self, interaction: discord.Interaction, button: discord.ui.Button):
        owner_uid = self._owner(interaction)
        if owner_uid is None:
            return await interaction.response.send_message(
                "🔒 اختيار القالب لصانع المحتوى المعتمد فقط.", ephemeral=True)
        row = _db.execute(
            "SELECT theme_key FROM streamers WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, owner_uid),
        ).fetchone()
        current = row[0] if row and row[0] in C.STREAMER_THEMES else "platform"
        await interaction.response.send_message(
            "اختر قالب ألوان التنبيهات والبطاقات.",
            view=StreamerThemeView(owner_uid, current),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class StreamerTicketCloseView(TicketCloseView):
    """تذكرة ستريمر: إغلاق، وقبول، ورفض صريح لطلب التقديم."""
    def __init__(self):
        super().__init__(with_accept=True)
        self.add_item(_RejectButton())


# ── المتجر (حماية مزدوجة: لفل 5+ + تذكرة صفقة) ──
def _shop_level_ok(guild_id: int, member: discord.Member) -> tuple[bool, int, int]:
    """فحص الطبقة الأولى من حماية المتجر: مستوى 5 فأعلى (أو مشرف فما فوق)."""
    lvl, xp = member_level(guild_id, member.id)
    if lvl >= C.SHOP_MIN_LEVEL or staff_level(member) >= 3:
        return True, lvl, xp
    return False, lvl, xp


def _shop_level_denied_embed(lvl: int, xp: int) -> discord.Embed:
    need_xp = 50 * C.SHOP_MIN_LEVEL * C.SHOP_MIN_LEVEL
    remain = max(need_xp - xp, 0)
    return discord.Embed(
        title=f"🔒 حماية المتجر — مطلوب المستوى {C.SHOP_MIN_LEVEL}+ | Level {C.SHOP_MIN_LEVEL}+ Required",
        description=(
            f"🛡️ **حماية المتجر المزدوجة:** عرض الخدمات متاح لأعضاء **لفل {C.SHOP_MIN_LEVEL}** فأعلى فقط "
            "عشان نحمي الأعضاء من الحسابات الوهمية والنصب.\n\n"
            f"📊 **مستواك الحالي:** `{lvl}` (`{xp:,}` XP)\n"
            f"🎯 **المطلوب للفل {C.SHOP_MIN_LEVEL}:** `{need_xp:,}` XP (فاضل `{remain:,}` XP)\n\n"
            "💡 ازاي ترفع لفلك بسرعة؟\n"
            "• استخدم `/daily` يوميًا • عرّف نفسك في روم التعارف • شارك في الشات والفويس.\n"
            "───────────────\n"
            f"Dual Shop Protection: you need **Level {C.SHOP_MIN_LEVEL}** (`{need_xp:,}` XP) "
            f"to list services. You are Level **{lvl}** (`{remain:,}` XP left)."),
        color=0xE67E22)


async def _create_deal_ticket(interaction: discord.Interaction, *,
                              seller: discord.Member | None,
                              seller_label: str,
                              service_id: int,
                              service_title: str,
                              details: str,
                              price: str):
    """الطبقة الثانية من حماية المتجر: إنشاء تذكرة صفقة خاصة بين المشتري والبائع بإشراف الإدارة."""
    guild = interaction.guild
    buyer = interaction.user
    if guild is None or not isinstance(buyer, discord.Member):
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    cat = discord.utils.get(guild.categories, name=C.CAT_SHOP)
    if cat is None:
        return await interaction.response.send_message(
            "⚠️ السيرفر متجهزش — شغّل `/setup` الأول.", ephemeral=True)
    inflight_key = ("deal", guild.id, buyer.id)
    if inflight_key in _USER_CREATE_INFLIGHT:
        return await interaction.response.send_message(
            "⏳ جاري فتح تذكرة الصفقة بالفعل — انتظر ثانية.", ephemeral=True)
    _USER_CREATE_INFLIGHT.add(inflight_key)
    try:
        await interaction.response.defer(ephemeral=True)
        # منع تكرار تذكرة لنفس الخدمة أو فتح تذاكر صفقات أكتر من الحد
        if service_id:
            dup = _db.execute(
                "SELECT channel_id FROM shop_deals WHERE guild_id=? AND buyer_id=? "
                "AND service_id=? AND status IN ('open', 'disputed')",
                (guild.id, buyer.id, service_id)).fetchone()
            if dup and guild.get_channel(dup[0]):
                return await interaction.followup.send(
                    f"📍 عندك تذكرة صفقة مفتوحة بالفعل للخدمة دي: <#{dup[0]}>",
                    ephemeral=True)
        open_rows = _db.execute(
            "SELECT id, channel_id FROM shop_deals WHERE guild_id=? AND buyer_id=? "
            "AND status IN ('open', 'disputed')",
            (guild.id, buyer.id)).fetchall()
        alive_open = []
        for did, cid in open_rows:
            if guild.get_channel(cid):
                alive_open.append(cid)
            else:
                _db.execute("UPDATE shop_deals SET status='closed' WHERE id=?", (did,))
        _db.commit()
        if len(alive_open) >= C.SHOP_MAX_OPEN_DEALS:
            return await interaction.followup.send(
                f"⚠️ عندك {len(alive_open)} تذاكر صفقات مفتوحة بالفعل — اقفل واحدة الأول.",
                ephemeral=True)

        seller_id = seller.id if seller else 0
        overwrites = {
            guild.default_role: ov(view_channel=False, **_ZERO_NOISE_MEMBER_LOCK),
            guild.me: ov(view_channel=True, send_messages=True, manage_channels=True),
            buyer: ov(view_channel=True, send_messages=True,
                      read_message_history=True, attach_files=True,
                      embed_links=True, **_ZERO_NOISE_MEMBER_LOCK),
            **staff_ows(guild, manage=True, support_manage=True),
        }
        if seller is not None:
            overwrites[seller] = ov(view_channel=True, send_messages=True,
                                    read_message_history=True, attach_files=True,
                                    embed_links=True, **_ZERO_NOISE_MEMBER_LOCK)
        ch_name = f"صفقة-{buyer.display_name}"[:100]
        try:
            ch = await cat.create_text_channel(
                ch_name, overwrites=overwrites,
                topic=f"deal|{buyer.id}|{seller_id}|{service_id}",
                reason=f"تذكرة صفقة — {buyer}")
        except Exception as err:
            return await interaction.followup.send(
                f"❌ مقدرتش أفتح تذكرة الصفقة: {err}", ephemeral=True)

        now = time.time()
        cur = _db.execute(
            "INSERT INTO shop_deals (guild_id, channel_id, service_id, buyer_id, "
            "seller_id, details, price, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (guild.id, ch.id, service_id, buyer.id, seller_id, details, price, "open", now))
        deal_id = cur.lastrowid
        _db.commit()

        # بيانات أمان البائع (مستواه + متوسط تقييماته)
        seller_trust = ""
        if seller_id:
            s_lvl, _ = member_level(guild.id, seller_id)
            v_row = _db.execute("SELECT AVG(stars), COUNT(*) FROM vouches "
                                "WHERE guild_id=? AND seller_id=?",
                                (guild.id, seller_id)).fetchone()
            avg = v_row[0] if v_row and v_row[0] else 0.0
            cnt = v_row[1] if v_row else 0
            rating_txt = f"⭐ {avg:.1f}/5 ({cnt} تقييم)" if cnt else "لسه بدون تقييمات"
            seller_trust = f" (لفل **{s_lvl}** • {rating_txt})"

        e = discord.Embed(
            title=f"🤝 تذكرة صفقة #{deal_id} — {service_title}",
            description=(
                "🛡️ **صفقة محمية بإشراف الإدارة | Staff-Monitored Deal Ticket**\n"
                "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
                f"👤 **المشتري | Buyer:** {buyer.mention}\n"
                f"🏪 **البائع | Seller:** {seller_label}{seller_trust}\n"
                f"💰 **السعر / الدفع:** {price}\n"
                f"📋 **التفاصيل:**\n{details}\n"
                f"🕒 **وقت فتح الصفقة:** {C.discord_ts_full(now)}\n\n"
                "📌 **قواعد أمان الصفقة:**\n"
                "• اكتبوا كل شروط الاتفاق وارفعوا إثباتات الدفع والتسليم هنا داخل التذكرة.\n"
                "• بعد التسليم الناجح يضغط الطرفان **✅ تأكيد الإتمام**.\n"
                "• في حالة أي خلاف أو شك في نصب اضغط **🚨 نزاع** لاستدعاء الإدارة فورًا."),
            color=0x2ECC71, timestamp=discord.utils.utcnow())
        e.set_footer(text=f"deal:{deal_id} • يتم حفظ السجل كاملًا عند الإغلاق")
        mentions = buyer.mention + (f" {seller.mention}" if seller else "")
        await ch.send(content=mentions, embed=e, view=DealTicketView())
        await log_action(
            guild, f"🤝 فتح تذكرة صفقة #{deal_id}",
            f"الروم: {ch.mention}\nالمشتري: {buyer.mention} • البائع: {seller_label}\n"
            f"الخدمة: **{service_title}** • السعر: `{price}`\n🕒 {C.discord_ts_full(now)}",
            0x2ECC71, C.CH_SERVER_LOG)
        await interaction.followup.send(
            f"✅ اتفتحت تذكرة الصفقة المحمية: {ch.mention}", ephemeral=True)
    finally:
        _USER_CREATE_INFLIGHT.discard(inflight_key)


class ServiceDealModal(_SafeModal, title="🤝 فتح تذكرة صفقة | Open Deal Ticket"):
    details_f = discord.ui.Label(text="تفاصيل طلبك للخدمة | Order details", component=discord.ui.TextInput(
        style=discord.TextStyle.paragraph, max_length=400))
    pay_f = discord.ui.Label(text="طريقة الدفع المفضلة | Payment method", component=discord.ui.TextInput(
        placeholder="مثال: فودافون كاش / انستاباي / PayPal", max_length=100))

    def __init__(self, service_id: int, seller_id: int, title: str, price: str):
        super().__init__()
        self.service_id = service_id
        self.seller_id = seller_id
        self.service_title = title
        self.service_price = price

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        seller = guild.get_member(self.seller_id) if guild else None
        await _create_deal_ticket(
            interaction,
            seller=seller,
            seller_label=seller.mention if seller else f"<@{self.seller_id}>",
            service_id=self.service_id,
            service_title=self.service_title,
            details=str(self.details_f.component.value),
            price=f"{self.service_price} — {self.pay_f.component.value}",
        )


class DealTicketView(_SafeView):
    """أزرار تذكرة الصفقة — stateless من جدول shop_deals وتشتغل بعد أي restart."""
    def __init__(self):
        super().__init__(timeout=None)

    def _deal(self, channel_id: int):
        return _db.execute(
            "SELECT id, service_id, buyer_id, seller_id, status, buyer_ok, seller_ok "
            "FROM shop_deals WHERE channel_id=? ORDER BY id DESC LIMIT 1",
            (channel_id,)).fetchone()

    @discord.ui.button(label="✅ تأكيد الإتمام | Confirm Deal",
                       style=discord.ButtonStyle.success, custom_id="deal_confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = self._deal(interaction.channel_id)
        if not row:
            return await interaction.response.send_message(
                "❌ الصفقة غير مسجلة.", ephemeral=True)
        did, svc_id, buyer_id, seller_id, status, b_ok, s_ok = row
        if status == "completed":
            return await interaction.response.send_message(
                "✅ الصفقة مؤكدة ومكتملة بالفعل.", ephemeral=True)
        uid = interaction.user.id
        is_staff = isinstance(interaction.user, discord.Member) and staff_level(interaction.user) >= 2
        if uid not in (buyer_id, seller_id) and not is_staff:
            return await interaction.response.send_message(
                "❌ التأكيد للمشتري أو البائع أو الإدارة فقط.", ephemeral=True)
        if uid == buyer_id:
            b_ok = 1
        elif uid == seller_id:
            s_ok = 1
        elif is_staff:
            b_ok, s_ok = 1, 1
        done = bool(b_ok and (s_ok or not seller_id))
        new_status = "completed" if done else status
        _db.execute(
            "UPDATE shop_deals SET buyer_ok=?, seller_ok=?, status=? WHERE id=?",
            (b_ok, s_ok, new_status, did))
        _db.commit()
        if done:
            await interaction.response.send_message(
                f"🎉 **تم تأكيد إتمام الصفقة #{did} بنجاح!**\n"
                f"🕒 {C.discord_ts_full(time.time())}\n"
                "⭐ المشتري يقدر يقيّم البائع من كارت الخدمة في المتجر، وتقدروا تقفلوا التذكرة دلوقتي.")
            await log_action(
                interaction.guild, f"✅ اكتمال صفقة #{did}",
                f"المشتري: <@{buyer_id}> • البائع: <@{seller_id}>\n"
                f"بواسطة: {interaction.user.mention} • {C.discord_ts_full(time.time())}",
                0x2ECC71, C.CH_SERVER_LOG)
        else:
            who = "المشتري" if uid == buyer_id else "البائع"
            waiting = f"<@{seller_id}>" if uid == buyer_id else f"<@{buyer_id}>"
            await interaction.response.send_message(
                f"✅ أكد **{who}** الإتمام — في انتظار تأكيد {waiting}.")

    @discord.ui.button(label="🚨 نزاع / استدعاء الإدارة | Dispute",
                       style=discord.ButtonStyle.danger, custom_id="deal_dispute")
    async def dispute(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = self._deal(interaction.channel_id)
        if not row:
            return await interaction.response.send_message(
                "❌ الصفقة غير مسجلة.", ephemeral=True)
        did, _svc_id, buyer_id, seller_id, status, _b, _s = row
        uid = interaction.user.id
        is_staff = isinstance(interaction.user, discord.Member) and staff_level(interaction.user) >= 2
        if uid not in (buyer_id, seller_id) and not is_staff:
            return await interaction.response.send_message(
                "❌ لأطراف الصفقة فقط.", ephemeral=True)
        _db.execute("UPDATE shop_deals SET status='disputed' WHERE id=?", (did,))
        _db.commit()
        ch = interaction.channel
        await interaction.response.send_message(
            f"🚨 **تم رفع حالة نزاع للصفقة #{did}** بواسطة {interaction.user.mention}!\n"
            "🔒 تم قفل الإغلاق على الإدارة فقط — يرجى ترك جميع الأدلة والصور هنا دون حذف.")
        await log_action(
            interaction.guild, f"🚨 نزاع صفقة متجر #{did}",
            f"التذكرة: {ch.mention}\nالمشتري: <@{buyer_id}> • البائع: <@{seller_id}>\n"
            f"رفع النزاع: {interaction.user.mention}\n🕒 {C.discord_ts_full(time.time())}",
            0xE74C3C, C.CH_PUNISH_LOG)

    @discord.ui.button(label="🔒 إغلاق + حفظ السجل | Close",
                       style=discord.ButtonStyle.secondary, custom_id="deal_close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        ch = interaction.channel
        member = interaction.user
        row = self._deal(interaction.channel_id)
        did = row[0] if row else 0
        buyer_id = row[2] if row else 0
        seller_id = row[3] if row else 0
        status = row[4] if row else "open"
        is_staff = isinstance(member, discord.Member) and staff_level(member) >= 2
        if status == "disputed" and not is_staff:
            return await interaction.response.send_message(
                "🚨 الصفقة في حالة نزاع — الإدارة فقط تقدر تقفلها بعد المراجعة.",
                ephemeral=True)
        if not is_staff and member.id not in (buyer_id, seller_id):
            return await interaction.response.send_message(
                "❌ دي مش صفقة ليك.", ephemeral=True)
        if ch.id in _CLOSING_CHANNELS:
            return await interaction.response.send_message(
                "⏳ الصفقة بتتقفل دلوقتي بالفعل...", ephemeral=True)
        _CLOSING_CHANNELS.add(ch.id)
        try:
            if did:
                _db.execute("UPDATE shop_deals SET status='closed' WHERE id=?", (did,))
                _db.commit()
            await interaction.response.send_message("🔒 جاري حفظ سجل الصفقة وإغلاق التذكرة...")
            try:
                lines = []
                async for m in ch.history(limit=500, oldest_first=True):
                    ts = m.created_at.astimezone(C.BOT_TZ).strftime("%Y-%m-%d %H:%M")
                    att = " " + " ".join(a.url for a in m.attachments) if m.attachments else ""
                    lines.append(f"[{ts} {C.TIMEZONE}] {m.author}: {m.content or '<embed>'}{att}")
                transcript = "\n".join(lines) or "(فارغة)"
                log_ch = await log_channel(interaction.guild, C.CH_PUNISH_LOG)
                if log_ch:
                    buf = io.BytesIO(transcript.encode("utf-8"))
                    f = discord.File(buf, filename=f"deal-{did or ch.name}.txt")
                    e = discord.Embed(
                        title=f"📄 سجل صفقة #{did} — {ch.name}",
                        description=(f"المشتري: <@{buyer_id}> • البائع: <@{seller_id}>\n"
                                     f"اتقفلت بواسطة {member.mention}\n"
                                     f"🕒 {C.discord_ts_full(time.time())}"),
                        color=0x95A5A6, timestamp=discord.utils.utcnow())
                    await log_ch.send(embed=e, file=f)
            except Exception:
                pass
            await asyncio.sleep(3)
            try:
                await ch.delete(reason=f"إغلاق تذكرة صفقة #{did} بواسطة {member}")
            except Exception:
                pass
        finally:
            _CLOSING_CHANNELS.discard(ch.id)


class ShopCreateModal(_SafeModal, title="➕ اعرض خدمتك | Add Service"):
    title_f = discord.ui.Label(text="اسم الخدمة | Title", component=discord.ui.TextInput(max_length=80))
    desc_f = discord.ui.Label(text="الوصف | Description", component=discord.ui.TextInput(
                                  style=discord.TextStyle.paragraph, max_length=500))
    price_f = discord.ui.Label(text="السعر | Price", component=discord.ui.TextInput(max_length=40))
    contact_f = discord.ui.Label(text="طريقة التواصل | Contact", component=discord.ui.TextInput(max_length=80))

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        ok, lvl, xp = _shop_level_ok(guild.id, member)
        if not ok:
            return await interaction.response.send_message(
                embed=_shop_level_denied_embed(lvl, xp), ephemeral=True)
        combined = f"{self.title_f.component.value} {self.desc_f.component.value} {self.price_f.component.value} {self.contact_f.component.value}"
        if staff_level(member) < 3:
            if profanity_hit(combined) is not None:
                return await interaction.response.send_message(
                    "❌ ممنوع استخدام ألفاظ بذيئة داخل إعلان الخدمة.", ephemeral=True)
            if _has_blocked_link(combined):
                return await interaction.response.send_message(
                    "❌ ممنوع وضع روابط دعوات أو روابط احتيالية في المتجر.", ephemeral=True)
        count = _db.execute("SELECT COUNT(*) FROM services WHERE guild_id=? AND seller_id=?",
                            (guild.id, member.id)).fetchone()[0]
        if count >= C.MAX_SERVICES_PER_SELLER:
            return await interaction.response.send_message(
                f"⚠️ عندك {C.MAX_SERVICES_PER_SELLER} خدمات بالفعل — احذف واحدة الأول.",
                ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ch = discord.utils.get(guild.text_channels, name=C.CH_SHOP) or interaction.channel
        now = time.time()
        e = discord.Embed(title=f"🛒 {self.title_f.component.value}",
                          description=str(self.desc_f.component.value), color=0x2ECC71,
                          timestamp=discord.utils.utcnow())
        e.add_field(name="💰 السعر", value=str(self.price_f.component.value), inline=True)
        e.add_field(name="📞 التواصل", value=str(self.contact_f.component.value), inline=True)
        e.add_field(name="👤 البائع", value=f"{member.mention} (⭐ لفل {lvl})", inline=True)
        e.add_field(name="🛡️ أمان الصفقة",
                    value="اضغط **🤝 تذكرة صفقة** لفتح روم محمية بإشراف الإدارة", inline=False)
        e.set_footer(text=f"حماية مزدوجة: بائع لفل {C.SHOP_MIN_LEVEL}+ • افتح تذكرة صفقة قبل الدفع")
        try:
            m = await ch.send(embed=e, view=ServiceActionsView())
        except Exception as err:
            return await interaction.followup.send(
                f"❌ مقدرتش أنشر: {err}", ephemeral=True)
        _db.execute("INSERT INTO services (guild_id, seller_id, title, description, price, "
                    "contact, message_id, channel_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (guild.id, member.id, str(self.title_f.component.value),
                     str(self.desc_f.component.value), str(self.price_f.component.value),
                     str(self.contact_f.component.value), m.id, ch.id, now))
        _db.commit()
        push_presence_alert(
            "shop",
            f"🛒 عرض جديد في المتجر: {str(self.title_f.component.value)[:40]}",
            ttl_seconds=2 * 3600,
        )
        await interaction.followup.send(
            f"✅ خدمتك اتنشرت في {ch.mention}", ephemeral=True)


class ServiceActionsView(_SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🤝 تذكرة صفقة | Deal Ticket",
                       style=discord.ButtonStyle.success, custom_id="svc_deal")
    async def deal_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = _db.execute("SELECT id, seller_id, title, price FROM services WHERE message_id=?",
                          (interaction.message.id,)).fetchone()
        if not row:
            return await interaction.response.send_message("❌ الخدمة مش موجودة.",
                                                           ephemeral=True)
        service_id, seller_id, title, price = row
        if interaction.user.id == seller_id:
            return await interaction.response.send_message(
                "😂 مينفعش تفتح تذكرة صفقة مع نفسك!", ephemeral=True)
        await interaction.response.send_modal(
            ServiceDealModal(service_id, seller_id, title, price))

    @discord.ui.button(label="📩 تواصل مع البائع | Contact",
                       style=discord.ButtonStyle.primary, custom_id="svc_contact")
    async def contact(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = _db.execute("SELECT seller_id, title FROM services WHERE message_id=?",
                          (interaction.message.id,)).fetchone()
        if not row:
            return await interaction.response.send_message("❌ الخدمة مش موجودة.",
                                                           ephemeral=True)
        seller_id, title = row
        try:
            await interaction.user.send(
                f"🤝 **{title}** — البائع: <@{seller_id}>\n"
                "🛡️ لحمايتك: افتح **🤝 تذكرة صفقة** من كارت الخدمة قبل أي تحويل فلوس!\n"
                "For your safety, open a **Deal Ticket** from the listing before paying.")
            await interaction.response.send_message("📩 بعتتلك بيانات البائع في الخاص!",
                                                    ephemeral=True)
        except Exception:
            await interaction.response.send_message(
                f"❌ خاصك مقفول — كلّم <@{seller_id}> أو افتح **🤝 تذكرة صفقة** مباشرة.",
                ephemeral=True)

    @discord.ui.button(label="⭐ قيّم البائع | Vouch", style=discord.ButtonStyle.secondary,
                       custom_id="svc_vouch")
    async def vouch(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = _db.execute("SELECT id, seller_id FROM services WHERE message_id=?",
                          (interaction.message.id,)).fetchone()
        if not row:
            return await interaction.response.send_message("❌ الخدمة مش موجودة.",
                                                           ephemeral=True)
        service_id, seller_id = row
        if interaction.user.id == seller_id:
            return await interaction.response.send_message(
                "😂 مينفعش تقييم خدمتك بنفسك!", ephemeral=True)
        await interaction.response.send_message(
            "⭐ تقييمك بيتحفظ باسم تقييم بس — اختار عدد النجوم:",
            ephemeral=True, view=VouchStarsView(service_id, seller_id))

    @discord.ui.button(label="🗑️ حذف | Delete", style=discord.ButtonStyle.danger,
                       custom_id="svc_delete")
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = _db.execute("SELECT seller_id FROM services WHERE message_id=?",
                          (interaction.message.id,)).fetchone()
        if not row:
            return await interaction.response.send_message("❌ غير موجودة.", ephemeral=True)
        is_seller = row[0] == interaction.user.id
        if not is_seller and staff_level(interaction.user) < 2:
            return await interaction.response.send_message("❌ دي مش خدمتك.",
                                                           ephemeral=True)
        _db.execute("DELETE FROM services WHERE message_id=?", (interaction.message.id,))
        _db.commit()
        await interaction.response.send_message("🗑️ اتحذفت.", ephemeral=True)
        try:
            await interaction.message.delete()
        except Exception:
            pass


class ShopPanelView(_SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="➕ اعرض خدمتك (لفل 5+) | Add service",
                       style=discord.ButtonStyle.success, custom_id="shop_create")
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        ok, lvl, xp = _shop_level_ok(interaction.guild.id, interaction.user)
        if not ok:
            return await interaction.response.send_message(
                embed=_shop_level_denied_embed(lvl, xp), ephemeral=True)
        await interaction.response.send_modal(ShopCreateModal())

    @discord.ui.button(label="🤝 فتح تذكرة صفقة | Deal Ticket",
                       style=discord.ButtonStyle.primary, custom_id="shop_deal")
    async def open_deal(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketDealModal())


# ── الاقتراحات: كارت تصويت + أزرار الإدارة ──
class SuggestionView(_SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    def _row(self, message_id, guild_id):
        return _db.execute("SELECT up_votes, down_votes FROM suggestions "
                           "WHERE guild_id=? AND message_id=?",
                           (guild_id, message_id)).fetchone()

    async def _toggle(self, interaction, key, other_key):
        row = self._row(interaction.message.id, interaction.guild_id)
        if row is None:
            return await interaction.response.send_message("❌ غير موجود.", ephemeral=True)
        ups, downs = json.loads(row[0]), json.loads(row[1])
        uid = interaction.user.id
        bucket = ups if key == "up" else downs
        other = downs if key == "up" else ups
        if uid in bucket:
            bucket.remove(uid)
        else:
            bucket.append(uid)
            if uid in other:
                other.remove(uid)
        _db.execute("UPDATE suggestions SET up_votes=?, down_votes=? "
                    "WHERE guild_id=? AND message_id=?",
                    (json.dumps(ups), json.dumps(downs),
                     interaction.guild_id, interaction.message.id))
        _db.commit()
        e = interaction.message.embeds[0] if interaction.message.embeds else None
        if e:
            for f in e.fields:
                if f.name.startswith("🗳️"):
                    f.value = f"👍 {len(ups)}  •  👎 {len(downs)}"
            try:
                await interaction.message.edit(embed=e)
            except Exception:
                pass
        await interaction.response.send_message("✅ اتسجل صوتك!", ephemeral=True)

    @discord.ui.button(label="👍 موافق", style=discord.ButtonStyle.success,
                       custom_id="sug_up")
    async def up(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle(interaction, "up", "down")

    @discord.ui.button(label="👎 معارض", style=discord.ButtonStyle.secondary,
                       custom_id="sug_down")
    async def down(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle(interaction, "down", "up")

    @discord.ui.button(label="✅ موافقة", style=discord.ButtonStyle.primary,
                       custom_id="sug_accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ للمشرف فما فوق.",
                                                           ephemeral=True)
        await self._decide(interaction, "✅ اتوافق عليه | Accepted", 0x2ECC71)

    @discord.ui.button(label="❌ رفض", style=discord.ButtonStyle.danger,
                       custom_id="sug_reject")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        if staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ للمشرف فما فوق.",
                                                           ephemeral=True)
        await self._decide(interaction, "❌ اترفض | Rejected", 0xE74C3C)

    async def _decide(self, interaction, label, color):
        row = _db.execute("SELECT status FROM suggestions WHERE guild_id=? AND message_id=?",
                          (interaction.guild_id, interaction.message.id)).fetchone()
        if row is None:
            return await interaction.response.send_message("❌ غير موجود.", ephemeral=True)
        if row[0] == "done":
            return await interaction.response.send_message(
                "✅ الاقتراح ده اتحسم بالفعل — مفيش قرار تاني.", ephemeral=True)
        _db.execute("UPDATE suggestions SET status=? WHERE guild_id=? AND message_id=?",
                    ("done", interaction.guild_id, interaction.message.id))
        _db.commit()
        e = interaction.message.embeds[0] if interaction.message.embeds else None
        if e:
            e.color = discord.Colour(color)
            e.title = f"{label} — {e.title}"[:256]
            try:
                await interaction.message.edit(embed=e, view=None)
            except Exception:
                pass
        await interaction.response.send_message(f"{label} بواسطة {interaction.user.mention}")
        # إغلاق ثريد النقاش — الثريد بيتبني من رسالة الكارت نفسها
        try:
            th = getattr(interaction.message, "thread", None)
            if isinstance(th, discord.Thread):
                await th.edit(archived=True, locked=True)
        except Exception:
            pass
# ══════════════════════ تشغيل البوت ══════════════════════
intents = discord.Intents.default()
intents.presences = True           # كشف بث الستريمرز لحظيًا (شغّله في Developer Portal)
intents.members = True            # مراقبة دخول الأعضاء والعمر
intents.message_content = True    # قراءة الرسايل (فلاتر السبام والروابط)
intents.voice_states = True       # الفويس المؤقت + خبرة الفويس
intents.guilds = True
intents.reactions = True
intents.moderation = True         # ⚠️ مطلوب لـ on_audit_log_entry_create (Anti-Nuke)


class SamBot(commands.Bot):
    def __init__(self):
        # حماية افتراضية شاملة على مستوى البوت كله:
        # منع @everyone / @here ومنشن الرتب وإزعاج الردود إلا بتصريح صريح ومقيّد بالرتبة المقصودة فقط
        super().__init__(
            command_prefix="!",
            intents=intents,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, replied_user=False
            ),
        )

    async def setup_hook(self):
        # 🔒 حارس التحقق العام على جميع أوامر السلاش:
        # يمنع أي غريب (غير موثّق) من استخدام أوامر السيرفر (/gameroom /daily /invites /gift...) قبل التفعيل!
        async def _verified_slash_guard(interaction: discord.Interaction) -> bool:
            if interaction.guild is None or not isinstance(interaction.user, discord.Member):
                return True
            member = interaction.user
            if member.bot or _is_exempt(interaction.guild, member) or staff_level(member) >= 2:
                return True
            cmd_name = getattr(getattr(interaction, "command", None), "name", "") or ""
            if cmd_name in ("help",):
                return True
            vr = get_role(interaction.guild, C.VERIFIED_ROLE)
            if vr is None or vr in member.roles:
                return True
            vch = find_text_channel(interaction.guild, C.CH_VERIFY)
            vref = vch.mention if vch else f"`{C.CH_VERIFY}`"
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        f"🔒 **لازم تفعّل حسابك الأول عشان تستخدم أوامر السيرفر!**\n"
                        f"> توجّه إلى {vref} واضغط زر التفعيل في 5 ثوانٍ.\n"
                        f"───────────────\n"
                        f"🔒 **Please verify your account first to use server commands!**\n"
                        f"> Head to {vref} and click **Verify**.",
                        ephemeral=True)
            except Exception:
                pass
            return False

        self.tree.interaction_check = _verified_slash_guard

        # تسجيل جميع الألواح الثابتة (Persistent Views)
        self.add_view(GateView())
        self.add_view(WelcomeGreetView())
        self.add_view(NationPanelView())
        self.add_view(GamesPanelView())
        self.add_view(StreamerPanelView())
        self.add_view(TicketPanelView())
        self.add_view(TicketCloseView())
        self.add_view(StreamerTicketAcceptView())
        self.add_view(ShopPanelView())
        self.add_view(ServiceActionsView())
        self.add_view(DealTicketView())
        self.add_view(SuggestionView())
        self.add_view(LockdownEndView())
        self.add_view(TrapAlertView())
        self.add_view(TempVoiceControlView())
        self.add_view(StreamerTicketCloseView())
        self.add_view(SmartRoomCreateView())
        self.add_view(SmartCardView())
        self.add_view(GameHubPanelView())
        self.add_view(GameRoomPanelView())
        self.add_view(GameKnockApproveView())
        self.add_view(AdminRoomManagerView())
        self.add_view(MemberQuickGuideView())
        self.add_view(LevelUpQuickView())
        self.add_view(StaffOpsGuideView())
        self.add_view(InviteHubView())
        F.register_persistent_views(self)
        # أوامر سلاش (منع التكرار نهائيًا بين النسخة العالمية ونسخة السيرفر)
        if C.GUILD_ID:
            gobj = discord.Object(id=C.GUILD_ID)
            self.tree.copy_global_to(guild=gobj)
            await self.tree.sync(guild=gobj)
            # حذف أي أوامر عالمية قديمة من ديسكورد دون لمس self.tree في الذاكرة
            if self.application_id:
                try:
                    await self.http.bulk_upsert_global_commands(self.application_id, [])
                except Exception as ex:
                    print(f"⚠️ تعذّر تنظيف الأوامر العالمية المكررة: {ex}")
            print(f"✅ الأوامر اتسّنت للسيرفر {C.GUILD_ID} فورًا (بدون تكرار)")
        else:
            await self.tree.sync()
            print("✅ الأوامر اتسّنت عالميًا (من دقيقة لساعة)")
        # مهام الخلفية
        lockdown_watchdog.start()
        if _AUTO_ROOM_CLEANUP_ENABLED:
            temp_voice_cleanup.start()
            smart_room_cleanup.start()
            game_room_cleanup.start()
        voice_xp_task.start()
        if _LEGACY_PLAINTEXT_BACKUP_ENABLED:
            daily_backup.start()
        stats_task.start()
        auto_slow_task.start()
        stream_watch_task.start()
        mvp_spotlight_task.start()
        memory_janitor_task.start()
        presence_rotator_task.start()
        if _LEGACY_FREE_GAME_PUBLISH_ENABLED:
            free_games_task.start()
        if _AUTO_UPDATER_ENABLED and C.AUTO_UPDATE_TOKEN and C.AUTO_UPDATE_REPO:
            auto_update_task.start()

    async def close(self):
        try:
            _db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            _db.commit()
            _db.close()
        except Exception:
            pass
        await super().close()


bot = SamBot()


# ══════════════════════ منظومة الحماية الذاتية (Auto-Shield) ══════════════════════
# 5 طبقات بتشتغل 24/7 من غير أي أمر منك:
# 1) المصيدة الأمنية  2) صائد السبام + الطوارئ التلقائي  3) صد موجات الدخول
# 4) صائد الروابط والاحتيال  5) الحماية ضد التخريب الداخلي (Anti-Nuke)

SPAM_BUF = {}       # guild -> user -> [(ts, content), ...]
_CROSS_CH_SPAM = {} # guild -> user -> [(ts, ch_id, msg_id, norm_txt), ...]
SPAM_MARKS = {}     # guild -> user -> last_offense_ts (لлогика 24 ساعة)
RAID_BUF = {}       # guild -> [(join_ts, member_id), ...]
LOCKDOWN_ATTACKERS = {}  # guild -> [(ts, user_id), ...] لمهاجمي السبام
NUKE_AUDIT = {}     # guild -> user -> [ts, ...] عمليات الحذف/الطرد


def _touch_lockdown(guild_id: int):
    """كل مخالفة جديدة أثناء الطوارئ بتجدّد عدّاد الهدوء —
    عشان الطوارئ ما تتفكش إمبرافطة والهجوم لسه شغّال."""
    cfg = get_cfg(guild_id)
    ld = cfg.get("lockdown", {})
    if ld.get("active"):
        ld["last_activity"] = time.time()
        cfg["lockdown"] = ld
        save_cfg(guild_id, cfg)


def _is_exempt(guild, member) -> bool:
    """المالك والرتب الإدارية الموثوقة فقط مستثنون من مراقبة المصيدة والعقوبات."""
    if member is None or getattr(member, "bot", False):
        return True
    if member.id in C.OWNER_IDS or (guild and member.id == guild.owner_id):
        return True
    return staff_level(member) >= C.STAFF_LEVELS[C.CO_FOUNDER_ROLE]


# ══════════════════════ فلتر الشتائم — أي إساءة = كتم متدرج ══════════════════════
_ZW_RX = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]")


def _strip_zw(s: str) -> str:
    """إزالة الحروف غير المرئية (Zero-Width) لمنع التحايل على الفلاتر."""
    return _ZW_RX.sub("", s or "")


def _ar_norm(s: str) -> str:
    """توحيد الحروف العربية + إزالة التشكيل والحروف غير المرئية والتطويل."""
    s = _strip_zw(s)
    s = re.sub(r"[\u064B-\u0652\u0670\u0640]", "", s)   # تشكيل + تطويل
    s = re.sub(r"[\u0623\u0625\u0622\u0671]", "\u0627", s)  # أ إ آ ٱ ← ا
    s = s.replace("\u0629", "\u0647").replace("\u0649", "\u064a")  # ة ← ه ، ى ← ي
    s = s.replace("\u0624", "\u0648").replace("\u0626", "\u064a")  # ؤ ← و ، ئ ← ي
    return s.lower()


_AR_SUB = [re.sub(r"[\s._*\-]+", "", w) for w in
           (_ar_norm(w) for w in C.PROFANITY_AR_SUB) if w]
_AR_WORD = {_ar_norm(w) for w in C.PROFANITY_AR_WORD}
def _en_pattern(word: str) -> re.Pattern:
    """كل حرف لازم يظهر فعليًا وبترتيبه — الرموز/المسافات مسموحين كفواصل
    بين الحروف بس (f*ck / f.u.c.k / f u c k)، وحروف العلة بعد الأول ممكن
    تتشال خالص (sht) أو تتكتب leet (f0ck / sh1t). حدود الكلمة (?<![a-z0-9]) و (?![a-z0-9])
    بتمنع False Positives مع الأرقام والكلمات العادية زي class/pass/7/10/500."""
    leet = {"o": "0", "u": "0", "i": "1!|", "e": "3"}
    sep = r"[^a-z0-9]*"          # فاصل بين الحروف: رموز ومسافات — مش أرقام
    body = ""
    for idx, ch in enumerate(word):
        chset = "[" + re.escape(ch) + leet.get(ch, "") + "]"
        if idx > 0 and ch in "aeiou":
            body += f"(?:{sep}{chset})?"   # حرف علة بعد الأول: اختياري (sht من shit)
        else:
            body += f"{sep}{chset}"        # أول حرف + السواكن: لازم يظهر
    return re.compile(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])")


_EN_RX = [_en_pattern(w) for w in C.PROFANITY_EN]
_CYR_SUB = [w.lower() for w in getattr(C, "PROFANITY_CYRILLIC", []) if w]


def profanity_hit(content: str):
    """يرجع السبب لو الرسالة فيها شتيمة (عربي بكل اللهجات / فرانكو / لغات عالمية)، و None لو نضيف."""
    if not content:
        return None
    norm = _ar_norm(content)
    flat = re.sub(r"[\s._*\-]+", "", norm)
    for w in _AR_SUB:
        if w and w in flat:
            return w
    tokens = {t for t in re.split(r"[^\u0600-\u06FF]+", norm) if t}
    for w in _AR_WORD:
        if w in tokens:
            return w
    low = _strip_zw(content).lower()
    for rx in _EN_RX:
        if rx.search(low):
            return "intl"
    if _CYR_SUB:
        cyr_flat = re.sub(r"[\s._*\-]+", "", low)
        for cw in _CYR_SUB:
            if cw in cyr_flat:
                return "cyr"
    return None


def profanity_penalty(strikes: int) -> tuple[int, bool, str, str]:
    """يرجع (دقائق الكتم، سحب Verified؟، وصف عربي، وصف إنجليزي) حسب رقم المخالفة."""
    idx = max(0, min(int(strikes) - 1, len(C.PROFANITY_LADDER) - 1))
    mins, strip_v, ar_lbl, en_lbl = C.PROFANITY_LADDER[idx]
    strip_v = strip_v or (int(strikes) >= C.PROFANITY_STRIP_VERIFIED_STRIKE)
    return mins, strip_v, ar_lbl, en_lbl


def _record_profanity_strike(guild_id: int, user_id: int, now: float = None) -> int:
    """يسجّل مخالفة شتيمة في SQLite مع تصفير تلقائي بعد PROFANITY_DECAY_DAYS يوم التزام."""
    now = time.time() if now is None else now
    row = _db.execute(
        "SELECT strikes, last_offense FROM profanity_strikes "
        "WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)).fetchone()
    if row and (now - row[1]) < C.PROFANITY_DECAY_DAYS * 86400:
        strikes = row[0] + 1
    else:
        strikes = 1
    _db.execute(
        "INSERT INTO profanity_strikes (guild_id, user_id, strikes, last_offense) "
        "VALUES (?,?,?,?) ON CONFLICT(guild_id, user_id) DO UPDATE SET "
        "strikes=excluded.strikes, last_offense=excluded.last_offense",
        (guild_id, user_id, strikes, now))
    _db.commit()
    return strikes


async def handle_profanity(message: discord.Message, member: discord.Member) -> bool:
    """فلتر الشتائم المتدرج:
    مسح فوري + تحذير مسجّل + طرد من الفويس + كتم متصاعد (دقايق → ساعة → أيام)
    + سحب رتبة Verified مع التكرار. شات الإدارة والرتب العليا مستثنون."""
    if C.normalize_discord_name(message.channel.name) == C.normalize_discord_name(C.CH_ADMIN):
        return False
    if _is_exempt(message.guild, member) or staff_level(member) >= 2:
        return False
    hit = profanity_hit(message.content or "")
    if hit is None:
        return False
    now = time.time()
    strikes = _record_profanity_strike(message.guild.id, member.id, now)
    mins, strip_verified, ar_lbl, en_lbl = profanity_penalty(strikes)

    # 1) مسح الرسالة فورًا
    try:
        await message.delete()
    except Exception:
        pass

    # 2) طرد من الفويس لو العضو داخل روم صوتي
    kicked_voice = False
    if member.voice and member.voice.channel is not None:
        try:
            await member.move_to(None, reason=f"طرد من الفويس — شتيمة #{strikes}")
            kicked_voice = True
        except Exception:
            pass

    # 3) كتم متصاعد (دقايق → ساعة → أيام)
    until = discord.utils.utcnow() + timedelta(minutes=mins)
    try:
        await member.timeout(until, reason=f"شتيمة متدرجة #{strikes} ({ar_lbl}): {hit}")
    except Exception:
        pass

    # 4) سحب رتبة Verified مع التكرار (عشان يعيد التحقق بعد انتهاء العقوبة)
    verified_stripped = False
    if strip_verified:
        v_role = get_role(message.guild, C.VERIFIED_ROLE)
        if v_role and v_role in member.roles:
            try:
                await member.remove_roles(
                    v_role, reason=f"سحب Verified — تكرار الشتائم (مخالفة #{strikes})")
                verified_stripped = True
            except Exception:
                pass
        # إزالة أي overwrite فردي قديم على روم التفعيل عشان يقدر يعيد التفعيل لاحقًا
        v_ch = discord.utils.get(message.guild.text_channels, name=C.CH_VERIFY)
        if v_ch and member in v_ch.overwrites:
            try:
                await v_ch.set_permissions(member, overwrite=None,
                                           reason="إتاحة إعادة التفعيل بعد سحب Verified")
            except Exception:
                pass

    # 5) تحذير مسجّل في قاعدة البيانات
    actions_ar = ["مسح الرسالة", f"كتم {ar_lbl}"]
    if kicked_voice:
        actions_ar.append("طرد من الفويس")
    if verified_stripped:
        actions_ar.append("سحب رتبة Verified")
    _db.execute("INSERT INTO warnings (guild_id, user_id, reason, by_id, created_at) "
                "VALUES (?,?,?,?,?)",
                (message.guild.id, member.id,
                 f"شتيمة/إساءة — مخالفة #{strikes} ({' + '.join(actions_ar)})",
                 bot.user.id if bot.user else 0, now))
    _db.commit()

    # 6) تنبيه خفيف في الشات + رسالة خاصة مفصلة بتوقيت بلد العضو
    until_ts = C.discord_ts_full(until)
    try:
        extra_ch = " + سحب رتبة التوثيق" if verified_stripped else ""
        voice_ch = " + طرد من الفويس" if kicked_voice else ""
        await message.channel.send(
            f"⚠️ {member.mention} **تحذير #{strikes}** — ممنوع الألفاظ البذيئة! "
            f"(كتم **{ar_lbl}**{voice_ch}{extra_ch} — ينتهي {C.discord_ts(until, 'R')})",
            delete_after=8)
    except Exception:
        pass
    try:
        next_mins, next_strip, next_ar, _ = profanity_penalty(strikes + 1)
        next_note = (f"المخالفة الجاية: كتم **{next_ar}**"
                     + (" + سحب رتبة Verified" if next_strip else ""))
        dm_lines = [
            f"⚠️ **تحذير #{strikes}** — ألفاظ بذيئة في `{message.channel.name}`",
            f"🔇 اتكتمت **{ar_lbl}** — ينتهي: {until_ts}",
        ]
        if kicked_voice:
            dm_lines.append("🔊 تم طردك من الروم الصوتي تلقائيًا.")
        if verified_stripped:
            dm_lines.append(
                f"🚫 بسبب التكرار تم **سحب رتبة {C.VERIFIED_ROLE}** — هتحتاج تعيد التفعيل بعد انتهاء الكتم.")
        dm_lines.append(f"📈 {next_note}")
        dm_lines.append("───────────────")
        dm_lines.append(
            f"Strike **#{strikes}**: muted **{en_lbl}** (ends {until_ts})."
            + (" Disconnected from voice." if kicked_voice else "")
            + (" Verified role removed due to repeat offenses." if verified_stripped else ""))
        await member.send("\n".join(dm_lines))
    except Exception:
        pass

    await log_action(
        message.guild, f"🤬 فلتر الشتائم المتدرج — مخالفة #{strikes}",
        f"{member.mention} في {message.channel.mention}\n"
        f"الرسالة: `{(message.content or '')[:120]}`\n"
        f"⚡ الإجراء: **{' + '.join(actions_ar)}**\n"
        f"⏳ ينتهي الكتم: {until_ts}",
        0xE74C3C)
    return True


# ── الطبقة 1: المصيدة الأمنية 🚨・dont-type ──
async def handle_trap(message: discord.Message, member: discord.Member) -> bool:
    """يرجع True لو الرسالة اتعالجت كمصيدة (وعشان كده ما تتعالجش تاني)."""
    guild = message.guild
    if C.normalize_discord_name(message.channel.name) != C.normalize_discord_name(C.CH_TRAP):
        return False
    if _is_exempt(guild, member) or staff_level(member) >= 2:
        return False
    # مسح فوري + Timeout 7 أيام
    try:
        await message.delete()
    except Exception:
        pass
    until = discord.utils.utcnow() + timedelta(days=C.TRAP_TIMEOUT_DAYS)
    try:
        await member.edit(timed_out_until=until, reason="كتابة في مصيدة dont-type")
    except Exception:
        pass
    # رسالة خاصة بالعربي والإنجليزي
    try:
        await member.send(C.DM_TRAP_TEXT)
    except Exception:
        pass
    # تنبيه سجل الإدارة بأزرار فك التايم آوت / الحظر
    log_ch = await log_channel(guild, C.CH_PUNISH_LOG)
    if log_ch:
        e = discord.Embed(
            title="🚨 مصيدة dont-type — مخالفة",
            description=(f"{member.mention} كتب في `{C.CH_TRAP}`\n"
                         f"⏱️ تايم آوت {C.TRAP_TIMEOUT_DAYS} أيام تلقائيًا "
                         f"— ينتهي {C.discord_ts_full(until)}\n"
                         f"**{member.name}** | id:{member.id}"),
            color=0xE74C3C, timestamp=discord.utils.utcnow())
        await log_ch.send(embed=e, view=TrapAlertView(member.id))
    await log_action(guild, "🚨 مصيدة أمنية",
                     f"{member.mention} اتايم-آوت {C.TRAP_TIMEOUT_DAYS} أيام — التقط المصيدة\n"
                     f"⏳ ينتهي: {C.discord_ts_full(until)}",
                     0xE74C3C)
    return True


class TrapAlertView(_SafeView):
    """أزرار المصيدة — stateless عشان تفضل شغالة بعد أي restart."""
    def __init__(self, target_id: int = 0):
        super().__init__(timeout=None)
        self.target_id = target_id

    def _resolve(self, interaction) -> int:
        if self.target_id:
            return self.target_id
        # بعد restart: نقرأ الـ id من نص الإيمبد المحفوظ في الرسالة
        try:
            for e in interaction.message.embeds:
                m = re.search(r"id:(\d+)", e.description or "")
                if m:
                    return int(m.group(1))
        except Exception:
            pass
        return 0

    @discord.ui.button(label="🔓 فك التايم آوت | Unmute",
                       style=discord.ButtonStyle.success, custom_id="trap_unmute")
    async def unmute(self, interaction: discord.Interaction, button: discord.ui.Button):
        if staff_level(interaction.user) < 2:
            return await interaction.response.send_message("❌ للإدارة فقط.",
                                                           ephemeral=True)
        guild = interaction.guild
        target_id = self._resolve(interaction)
        member = guild.get_member(target_id) if guild else None
        if member is None:
            return await interaction.response.send_message("❌ العضو مش موجود.",
                                                           ephemeral=True)
        try:
            await member.edit(timed_out_until=None, reason="فك تايم آوت من المصيدة")
        except discord.Forbidden:
            return await interaction.response.send_message(
                "❌ البوت مش قادر يفك التايم آوت عن العضو ده.", ephemeral=True)
        await interaction.response.send_message(
            f"🔓 اتفك التايم آوت عن {member.mention}.", ephemeral=True)

    @discord.ui.button(label="🔨 حظر نهائي | Ban",
                       style=discord.ButtonStyle.danger, custom_id="trap_ban")
    async def ban(self, interaction: discord.Interaction, button: discord.ui.Button):
        if staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ للمشرف فما فوق.",
                                                           ephemeral=True)
        guild = interaction.guild
        target_id = self._resolve(interaction)
        if not target_id or guild is None:
            return await interaction.response.send_message(
                "❌ مقدرتش أحدّد رقم العضو.", ephemeral=True)
        member = guild.get_member(target_id)
        if member is not None:
            if _is_exempt(guild, member) or staff_level(member) >= staff_level(interaction.user):
                return await interaction.response.send_message(
                    "❌ ممنوع حظر عضو برتبتك أو أعلى.", ephemeral=True)
        target = member or discord.Object(id=target_id)
        try:
            await guild.ban(target, reason=f"حظر من مصيدة dont-type بواسطة {interaction.user}")
        except Exception as err:
            return await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        await interaction.response.send_message("🔨 اتحظر نهائيًا.", ephemeral=True)
        await log_action(guild, "🔨 حظر (مصيدة)",
                         f"<@{target_id}> بواسطة {interaction.user.mention}",
                         0xE74C3C)


# ── الطبقة 2: صائد السبام + وضع الطوارئ التلقائي ──
_EVERYONE_HERE_RX = re.compile(r"(?:^|\s|[^\w])@(everyone|here)(?:\b|$)", re.I)


async def handle_everyone_here_guard(message: discord.Message, member: discord.Member) -> bool:
    """سياسة «صفر إزعاج»: حذف فوري لأي رسالة فيها @everyone أو @here من غير الإدارة العليا (level < 4)
    حتى لو الرسالة لم ترسل إشعارًا فعليًا."""
    if message.guild is None or member is None or member.bot:
        return False
    if _is_exempt(message.guild, member) or staff_level(member) >= 4:
        return False
    content = message.content or ""
    if not (message.mention_everyone or _EVERYONE_HERE_RX.search(content)):
        return False
    try:
        await message.delete()
    except Exception:
        pass
    try:
        await message.channel.send(
            f"🔕 {member.mention} منشن `@everyone` و `@here` ممنوع تمامًا — للإدارة العليا فقط.",
            delete_after=5,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[member]))
    except Exception:
        pass
    return True


async def handle_spam(message: discord.Message, member: discord.Member) -> bool:
    """يرجع True لو الرسالة ماسحة/اتعاقب عليها."""
    guild = message.guild
    gid, uid = guild.id, member.id
    if _is_exempt(guild, member) or staff_level(member) >= 3:
        return False
    now = time.time()

    # ── فلاتر السبام الخمسة: معدل الإرسال + التكرار + سبام القنوات المتعددة + المنشن + إغراق السطور ──
    raw_content = message.content or ""
    norm_txt = re.sub(r"\s+", " ", raw_content.strip().lower())

    # 1) منع جدران النص وإغراق السطور الفارغة (Wall-of-Text / Newline Flood)
    if (raw_content.count("\n") >= C.SPAM_MAX_LINES or len(raw_content) > C.SPAM_MAX_CHARS) and staff_level(member) < 2:
        try:
            await message.delete()
        except Exception:
            pass
        try:
            await message.channel.send(
                f"⚠️ {member.mention} ممنوع إغراق الشات برسائل طويلة جدًا أو سطور فارغة كثيرة.\n"
                "-# Please avoid walls of text or excessive empty lines.",
                delete_after=6,
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[member]))
        except Exception:
            pass
        return True

    buf = SPAM_BUF.setdefault(gid, {}).setdefault(uid, [])
    buf[:] = [x for x in buf if now - x[0] < C.SPAM_RATE_WINDOW]
    buf.append((now, raw_content))

    # 2) صائد السبام العابر للقنوات (حساب مخترق يبعت نفس الإعلان/الرسالة في 3 رومات مختلفة خلال 20 ثانية!)
    is_cross_ch = False
    if len(norm_txt) >= 12:
        cbuf = _CROSS_CH_SPAM.setdefault(gid, {}).setdefault(uid, [])
        cbuf[:] = [x for x in cbuf if now - x[0] < C.CROSS_CH_SPAM_WINDOW]
        cbuf.append((now, message.channel.id, message.id, norm_txt))
        same_chs = {cid for _, cid, _, txt in cbuf if txt == norm_txt}
        if len(same_chs) >= C.CROSS_CH_SPAM_COUNT:
            is_cross_ch = True
            # مسح الرسائل المكررة من القنوات الأخرى فورًا
            for _, cid, mid, txt in list(cbuf):
                if txt == norm_txt and cid != message.channel.id:
                    other_ch = guild.get_channel(cid)
                    if other_ch is not None:
                        try:
                            om = await other_ch.fetch_message(mid)
                            await om.delete()
                        except Exception:
                            pass
            _CROSS_CH_SPAM.get(gid, {}).pop(uid, None)

    is_rate = len(buf) >= C.SPAM_RATE_COUNT                       # 5 في 4 ثوانٍ
    same = [c for _, c in buf if c and c == raw_content]
    is_dup = len(same) >= C.SPAM_DUP_COUNT                        # نفس الرسالة ×3
    raw_mentions = len(re.findall(r"<@[!&]?\d+>", raw_content))
    mentions = max(
        len(message.mentions) + len(message.role_mentions),
        raw_mentions,
    ) + (2 if message.mention_everyone else 0)
    is_mention = mentions >= C.SPAM_MENTION_COUNT                 # أكثر من 3 منشن (4+) = سبام

    if not (is_rate or is_dup or is_mention or is_cross_ch):
        return False

    # ── مسح رسايل السبامر في الروم ده ──
    try:
        def _mine(m):
            return m.author.id == uid
        await message.channel.purge(limit=15, check=_mine, reason="صيد السبام")
    except Exception:
        try:
            await message.delete()
        except Exception:
            pass
    SPAM_BUF.get(gid, {}).pop(uid, None)

    # تسجيل المخالفة وسجل الهجوم الجماعي (تحويل الساعات لثواني!)
    marks = SPAM_MARKS.setdefault(gid, {})
    last = marks.get(uid, 0)
    repeat = (now - last) < (C.SPAM_REPEAT_HOURS * 3600)
    marks[uid] = now
    LOCKDOWN_ATTACKERS.setdefault(gid, []).append((now, uid))
    # هجوم مستمر؟ نجدد عدّاد الهدوء عشان الطوارئ ما تتفكش امبرافطة
    _touch_lockdown(gid)

    # ── أول مخالفة: Timeout ساعة — تكرار خلال 24 ساعة: DM قبل الحظر ثم Ban ──
    if repeat:
        try:
            await member.send(
                "🔨 اتحظرت نهائيًا لتكرار السبام خلال 24 ساعة.\n"
                "You were banned for repeating spam within 24 hours.")
        except Exception:
            pass
        try:
            await guild.ban(discord.Object(id=uid),
                            reason="تكرار السبام خلال 24 ساعة")
        except Exception:
            try:
                until = discord.utils.utcnow() + timedelta(days=C.NUKE_TIMEOUT_DAYS)
                await member.edit(timed_out_until=until,
                                  reason="تكرار السبام (فشل الحظر؛ طُبّق كتم 7 أيام)")
            except Exception:
                pass
        await log_action(guild, "🔨 سبام متكرر",
                         f"{member.mention} اتحظر — تكرار خلال 24 ساعة", 0xE74C3C)
    else:
        until = discord.utils.utcnow() + timedelta(minutes=C.SPAM_FIRST_TIMEOUT_MIN)
        try:
            await member.edit(timed_out_until=until,
                              reason=f"سبام ({C.SPAM_FIRST_TIMEOUT_MIN} دقيقة)")
        except Exception:
            pass
        try:
            await message.channel.send(
                f"🔇 {member.mention} اتكتم ساعة بسبب السبام (ينتهي {C.discord_ts(until, 'R')}) "
                "| muted for spamming.", delete_after=15)
        except Exception:
            pass
        await log_action(guild, "🔇 صائد السبام",
                         f"{member.mention} تايم آوت ساعة (أول مخالفة)\n"
                         f"⏳ ينتهي: {C.discord_ts_full(until)}", 0xE67E22)

    # ── الهجوم الجماعي: 3 مهاجمين مختلفين في 15 ثانية → وضع طوارئ ──
    win = [(t, u) for t, u in LOCKDOWN_ATTACKERS.get(gid, [])
           if now - t <= C.MASS_SPAM_WINDOW]
    LOCKDOWN_ATTACKERS[gid] = win
    distinct = {u for _, u in win}
    if len(distinct) >= C.MASS_SPAM_ATTACKERS:
        # حظر المهاجمين
        for _, u in win:
            try:
                await guild.ban(discord.Object(id=u), reason="هجوم سبام جماعي")
            except Exception:
                pass
        win.clear()
        await start_lockdown(guild, "attack",
                             f"🚨 **هجوم سبام جماعي** | Coordinated spam raid\n"
                             f"{C.MASS_SPAM_ATTACKERS} مهاجمين في {int(C.MASS_SPAM_WINDOW)} ثانية — "
                             "اتحظروا والرومات اتقفلت.")
    return True


# ── الطبقة 3: صد موجات الدخول الوهمية (متوازن: مفيش بريء يتحظر) ──
async def handle_join_raid(member: discord.Member) -> bool:
    """يرجع True لو العضو ده اتحظر — عشان نتخطى الترحيب عليه."""
    guild = member.guild
    gid = guild.id
    now = time.time()
    buf = RAID_BUF.setdefault(gid, [])
    buf.append((now, member.id))
    buf[:] = [(t, m) for (t, m) in buf if now - t <= C.JOIN_RAID_WINDOW]

    lockdown = get_cfg(gid).get("lockdown", {})
    during = lockdown.get("active")

    # أثناء الطوارئ: أي حساب أقل من 7 أيام يتحظر أول ما يدخل
    age = (now - member.created_at.replace(tzinfo=timezone.utc).timestamp())
    fresh = age < C.MIN_ACCOUNT_AGE_DAYS * 86400
    if during and fresh:
        try:
            await guild.ban(member, reason="حساب جديد دخل أثناء وضع الطوارئ")
        except Exception:
            pass
        return True

    if len(buf) >= C.JOIN_RAID_COUNT:
        # ✅ الحظر محصور في اللي دخلوا داخل نافذة الموجة فقط
        # (النسخة القديمة كانت بتمسح آخر 50 عضو في السيرفر — ممكن تمس بريئين)
        wave_ids = {m for (_, m) in buf}
        buf.clear()
        banned, timed = 0, 0
        for m in list(guild.members):
            if m.id not in wave_ids or m.bot or _is_exempt(guild, m):
                continue
            if C.VERIFIED_ROLE in [r.name for r in m.roles]:
                continue                      # عدّى الكابتشا = إنسان مؤكد
            acc_age = (now - m.created_at.replace(tzinfo=timezone.utc).timestamp())
            if acc_age < C.MIN_ACCOUNT_AGE_DAYS * 86400:
                try:
                    await guild.ban(m, reason="موجة دخول وهمية — حساب جديد جدًا")
                    banned += 1
                    continue
                except Exception:
                    pass
            if m.display_avatar.is_default():
                # حساب قديم بدون صورة → تايم آوت مؤقت بدل الحظر
                try:
                    until = discord.utils.utcnow() + timedelta(minutes=30)
                    await m.edit(timed_out_until=until,
                                 reason="دخل أثناء موجة دخول مشبوهة — مراجعة")
                    timed += 1
                except Exception:
                    pass
        await start_lockdown(guild, "joinraid",
                             f"🚪 **موجة دخول وهمية** | Join raid\n"
                             f"{C.JOIN_RAID_COUNT} حسابات في {int(C.JOIN_RAID_WINDOW)} ثانية — "
                             f"اتحظر {banned} حساب جديد واتكتم {timed} والبوابة اتقفلت.")
        return member.id in wave_ids and age < C.MIN_ACCOUNT_AGE_DAYS * 86400
    return False


# ── الطبقة 4: صائد الروابط والاحتيال ──
SCAM_RX = [re.compile(p, re.I) for p in C.SCAM_PATTERNS]
INVITE_RX = [re.compile(p, re.I) for p in C.INVITE_PATTERNS]
URL_RX = re.compile(r"https?://|www\.|\.gg/|\.com/|\.net/|\.ru/|\.xyz/", re.I)
# دومينات مزيّفة معروفة تكفي وحدها من غير ما نشوف رابط كامل
# (بدون steamcommunity.com الحقيقي عشان ما يحظرش روابط ستيم السليمة!)
STRONG_SCAM_RX = [re.compile(p, re.I) for p in
                  (r"dlscord", r"discorcl", r"dicsord", r"disc0rd", r"discrod", r"discorb",
                   r"discordgift\.", r"discord-gift\.", r"nitro-drop\.",
                   r"grabify\.link", r"iplogger\.(?:org|com|co|ru)", r"2no\.co/", r"yip\.su/",
                   r"steamcommun(?!ity\.com\b)[a-z0-9\-]*\.(?:com|net|ru|xyz|org)",
                   r"steamcomnunity", r"stearncommun")]


def _has_blocked_link(text: str) -> bool:
    """فحص وجود رابط احتيالي أو رابط دعوة سيرفر داخل أي نص (نماذج المتجر/الرومات)."""
    cleaned = _strip_zw(text)
    if not cleaned:
        return False
    if (URL_RX.search(cleaned) is not None and
            any(rx.search(cleaned) for rx in SCAM_RX)):
        return True
    if any(rx.search(cleaned) for rx in STRONG_SCAM_RX):
        return True
    if any(rx.search(cleaned) for rx in INVITE_RX):
        return True
    return False


async def handle_links(message: discord.Message, member: discord.Member) -> bool:
    guild = message.guild
    content = _strip_zw(message.content or "")
    if not content:
        return False
    # الاستثناء الأول: الإدارة العليا محدش يمس رسايلها ولا يتلمس أبدًا
    if _is_exempt(guild, member) or staff_level(member) >= 3:
        return False
    # الاحتيال: رابط + كلمة احتيالية، أو دومين مزيّف معروف لوحده
    is_scam = (URL_RX.search(content) is not None and
               any(rx.search(content) for rx in SCAM_RX)) or \
        any(rx.search(content) for rx in STRONG_SCAM_RX)
    if is_scam:
        try:
            await message.delete()
        except Exception:
            pass
        # الخاص الأول — لأن بعد الحظر مش بيوصل أبدًا
        try:
            await member.send(
                "🚨 اتحظرت لإرسال رابط احتيالي (نيترو وهمي/نصب).\n"
                "Banned for posting a scam/fake-nitro link.")
        except Exception:
            pass
        try:
            await guild.ban(member, reason="رابط احتيال/نيترو وهمي")
        except Exception:
            pass
        await log_action(guild, "🚨 صائد الاحتيال",
                         f"{member.mention} حظر — رابط احتيالي: `{content[:80]}`",
                         0xE74C3C)
        return True

    is_invite = any(rx.search(content) for rx in INVITE_RX)
    if is_invite:
        try:
            await message.delete()
        except Exception:
            pass
        now = time.time()
        last = get_cfg(guild.id).get("invite_marks", {}).get(str(member.id), 0)
        repeat = (now - last) < C.INVITE_REPEAT_WINDOW

        def _upd_inv_marks(d):
            marks = d.setdefault("invite_marks", {})
            # تنظيف العلامات المنتهية حتى لا يتضخم guild_cfg
            for k in [k for k, ts in list(marks.items())
                      if now - ts >= C.INVITE_REPEAT_WINDOW * 2]:
                marks.pop(k, None)
            marks[str(member.id)] = now

        cfg_update(guild.id, _upd_inv_marks)
        # لو اتكررت خلال ساعة → Timeout 24 ساعة
        if repeat:
            until = discord.utils.utcnow() + timedelta(hours=C.INVITE_TIMEOUT_HOURS)
            try:
                await member.edit(timed_out_until=until,
                                  reason="تكرار روابط دعوات خلال ساعة")
            except Exception:
                pass
            await log_action(guild, "🔗 دعوات متكررة",
                             f"{member.mention} تايم آوت {C.INVITE_TIMEOUT_HOURS} ساعة\n"
                             f"⏳ ينتهي: {C.discord_ts_full(until)}",
                             0xE67E22)
        else:
            try:
                await message.channel.send(
                    f"⚠️ {member.mention} ممنوع نشر روابط الدعوات — أول تحذير.\n"
                    "No invite links — first warning.", delete_after=8)
            except Exception:
                pass
            await log_action(guild, "🔗 تحذير دعوة",
                             f"{member.mention} أول تحذير — رابط دعوة", 0xE67E22)
        return True
    return False


# ── الطبقة 5: الحماية ضد التخريب الداخلي والخيانة (Anti-Nuke Zero-Betrayal) ──
# فصل عتبات الحماية:
# 1) تدمير البنية (حذف قناة/رتبة، ويب هوك، إضافة بوت غريب) ← عمليتان في 30 ثانية
# 2) طرد/حظر يدوي جماعي (kick/ban) ← 5 عمليات في 60 ثانية (حتى لا تتعاقب الإدارة أثناء طرد سبامرز!)
DESTRUCTIVE_INFRA = {
    discord.AuditLogAction.channel_delete,
    discord.AuditLogAction.role_delete,
    discord.AuditLogAction.webhook_create,
    discord.AuditLogAction.bot_add,
}
DESTRUCTIVE_MOD = {
    discord.AuditLogAction.kick,
    discord.AuditLogAction.ban,
}
DESTRUCTIVE = DESTRUCTIVE_INFRA | DESTRUCTIVE_MOD


async def handle_audit_entry(entry: discord.AuditLogEntry):
    guild = entry.guild
    if guild is None or entry.action not in DESTRUCTIVE:
        return
    actor = entry.user
    if actor is None or actor.bot:
        return
    # 🔒 Zero-Betrayal: Anti-Nuke يستثني المالك الحقيقي فقط (guild.owner_id / OWNER_IDS) — لا يستثني النائب ولا أي رتبة!
    if actor.id in C.OWNER_IDS or actor.id == guild.owner_id:
        return
    if entry.action in DESTRUCTIVE_INFRA:
        bucket = "infra"
        max_ops = C.ANTINUKE_OPS
        window_sec = C.ANTINUKE_WINDOW
        kind_label = "تدمير بنية (قناة/رتبة/ويب هوك/بوت)"
    else:
        bucket = "mod"
        max_ops = C.ANTINUKE_MOD_OPS
        window_sec = C.ANTINUKE_MOD_WINDOW
        kind_label = "طرد/حظر جماعي (Mass Kick/Ban)"
    now = time.time()
    gid = guild.id
    lst = NUKE_AUDIT.setdefault(gid, {}).setdefault((actor.id, bucket), [])
    lst.append(now)
    lst[:] = [t for t in lst if now - t <= window_sec]
    if len(lst) < max_ops:
        return
    lst.clear()
    member = guild.get_member(actor.id)
    if member is None:
        return
    # سحب كل الرتب فورًا + Timeout 7 أيام
    try:
        await member.edit(roles=[], reason=f"Anti-Nuke: {kind_label}")
    except Exception:
        for r in member.roles:
            if not r.is_default() and not r.managed and r < guild.me.top_role:
                try:
                    await member.remove_roles(r, reason="Anti-Nuke")
                except Exception:
                    pass
    until = discord.utils.utcnow() + timedelta(days=C.NUKE_TIMEOUT_DAYS)
    try:
        await member.edit(timed_out_until=until, reason="Anti-Nuke")
    except Exception:
        pass
    # تنبيه أحمر في السجل + خاص صاحب السيرفر
    await log_action(guild, "🔴 ANTI-NUKE",
                     f"{member.mention} نفذ **{max_ops}** عمليات ({kind_label}) خلال **{window_sec}** ثانية — "
                     f"اتسحبت كل رتبه واتتايم-آوت {C.NUKE_TIMEOUT_DAYS} أيام!\n"
                     f"⏳ ينتهي: {C.discord_ts_full(until)}",
                     0xFF0000)
    log_ch = await log_channel(guild, C.CH_PUNISH_LOG)
    if log_ch:
        e = discord.Embed(
            title="🔴 تنبيه أحمر — ANTI-NUKE",
            description=(f"**{member}** ({member.id})\n"
                         f"الرتب المتبقية: @{member.top_role.name if member.top_role else '-'}\n"
                         f"اتسحبت كل رتبه + تايم آوت {C.NUKE_TIMEOUT_DAYS} أيام "
                         f"(ينتهي {C.discord_ts_full(until)})."),
            color=0xFF0000, timestamp=discord.utils.utcnow())
        try:
            await log_ch.send(
                content="@everyone", embed=e,
                allowed_mentions=discord.AllowedMentions(everyone=True))
        except Exception:
            pass
    notify_ids = set(C.OWNER_IDS)
    if guild.owner_id:
        notify_ids.add(guild.owner_id)
    for oid in notify_ids:
        owner = guild.get_member(oid) or (guild.owner if oid == guild.owner_id else None)
        if owner:
            try:
                await owner.send(
                    f"🔴 **تنبيه ANTI-NUKE في {guild.name}**\n"
                    f"{member.mention} نفذ **{max_ops}** عمليات ({kind_label}) خلال **{window_sec}** ثانية.\n"
                    f"اتسحبت رتبه بالكامل واتتايم-آوت {C.NUKE_TIMEOUT_DAYS} أيام.")
            except Exception:
                pass


# ── وضع الطوارئ (Auto-Lockdown) + المراقب الزمني ──


async def start_lockdown(guild: discord.Guild, kind: str, desc: str):
    lock = _LOCKDOWN_LOCKS.setdefault(guild.id, asyncio.Lock())
    async with lock:
        await _start_lockdown_inner(guild, kind, desc)


async def _start_lockdown_inner(guild: discord.Guild, kind: str, desc: str):
    cfg = get_cfg(guild.id)
    if cfg.get("lockdown", {}).get("active"):
        cfg["lockdown"]["last_activity"] = time.time()
        save_cfg(guild.id, cfg)
        return
    # حفظ صلاحيات الرومات الحالية قبل القفل — لـ @everyone ورتبة الموثّق
    # (لأن صلاحيات الرتبة بتغلب @everyone فالقفل على everyone لوحده ما بيرفعش
    #  الكتابة عن الموثّقين — والحفظ pair كامل عشان الاسترجاع مضمون)
    vr = get_role(guild, C.VERIFIED_ROLE)
    cr = get_role(guild, C.CLAN_ROLE)
    saved = {}
    locked = []
    # الأقسام العامة اللي بتتقفل — غرفة العمليات ما بتتقفلش في الطوارئ
    public_norms = {C.normalize_discord_name(n) for n in C.MAIN_CATEGORIES if n != C.CAT_OPS}
    if C.GAME_SECTIONS_SEPARATE:
        public_norms |= {C.normalize_discord_name(f"{e} {n}") for e, n in C.GAMES}
    skip_norms = {
        C.normalize_discord_name(C.CH_VERIFY),
        C.normalize_discord_name(C.CH_TRAP),
        C.normalize_discord_name(C.CH_AFK),
        C.normalize_discord_name(C.CH_STATS),
    }
    clan_norm = C.normalize_discord_name(C.CH_CLAN_CHAT)
    stats_cid = cfg.get("stats_channel_id")
    for cat in guild.categories:
        if (C.normalize_discord_name(cat.name) in public_norms
                or _is_streamer_category_name(cat.name)):
            for ch in cat.channels:
                try:
                    if not isinstance(ch, (discord.TextChannel, discord.VoiceChannel)):
                        continue
                    ch_norm = C.normalize_discord_name(ch.name)
                    if (ch.id == stats_cid or ch.name.startswith("👥・الأعضاء")
                            or ch_norm in skip_norms):
                        continue  # البوابة لها قفل مخصص، والمصيدة/AFK/الإحصائيات لا تُقفل
                    entry = {}
                    new_ows = dict(ch.overwrites)
                    is_text = isinstance(ch, discord.TextChannel)
                    targets = [guild.default_role] + ([vr] if vr else [])
                    if cr and ch_norm == clan_norm:
                        targets.append(cr)
                    for role in targets:
                        key = ("everyone" if role is guild.default_role
                               else ("clan" if role is cr else "verified"))
                        ow = ch.overwrites_for(role)
                        allow, deny = ow.pair()
                        entry[key] = {"allow": allow.value, "deny": deny.value}
                        kw = ({"send_messages": False} if is_text
                              else {"connect": False})
                        new_ows[role] = ov(view_channel=ow.view_channel, **kw)
                    saved[str(ch.id)] = entry
                    await ch.edit(overwrites=new_ows, reason="وضع الطوارئ")
                    locked.append(ch.id)
                except Exception:
                    pass
    # إغلاق بوابة التفعيل مؤقتًا (الزائر + الموثّق)
    verify_ch = find_text_channel(guild, C.CH_VERIFY)
    if verify_ch:
        try:
            entry = {"gate": True}
            new_ows = dict(verify_ch.overwrites)
            for role in [guild.default_role] + ([vr] if vr else []):
                key = "everyone" if role is guild.default_role else "verified"
                ow = verify_ch.overwrites_for(role)
                allow, deny = ow.pair()
                entry[key] = {"allow": allow.value, "deny": deny.value}
                new_ows[role] = ov(view_channel=False)
            saved[str(verify_ch.id)] = entry
            await verify_ch.edit(overwrites=new_ows,
                                 reason="وضع الطوارئ — إغلاق البوابة")
            locked.append(verify_ch.id)
        except Exception:
            pass

    now = time.time()
    cfg = get_cfg(guild.id)
    cfg["lockdown"] = {
        "active": True, "kind": kind,
        "started": now, "last_activity": now,
        "saved": saved, "locked": locked,
    }
    save_cfg(guild.id, cfg)

    # إنذار عاجل للإدارة (منشن لرتبة رئيس الإدارة فقط — بدون @everyone) مع زر إنهاء الطوارئ
    alert_ch = None
    for nm in (C.CH_ADMIN, C.CH_PUNISH_LOG, C.CH_ANNOUNCE):
        alert_ch = find_text_channel(guild, nm)
        if alert_ch:
            break
    if alert_ch:
        full_desc = (f"{desc}\n\n🕒 بدأ: {C.discord_ts_full(now)}\n"
                     f"🔓 فك تلقائي عند الهدوء: {C.discord_ts(now + C.LOCKDOWN_RELEASE_SECONDS, 'R')}")
        e = C.lockdown_alert("🚨 وضع الطوارئ مفعّل | EMERGENCY LOCKDOWN", full_desc, 0xFF0000)
        ha = _trusted_staff_role(guild, C.HEAD_ADMIN_ROLE)
        try:
            await alert_ch.send(
                content=ha.mention if ha else None,
                embed=e, view=LockdownEndView(),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, users=False, roles=[ha] if ha else False))
        except Exception:
            try:
                await alert_ch.send(embed=e, view=LockdownEndView())
            except Exception:
                pass


async def end_lockdown(guild: discord.Guild, by: str, manual: bool = True):
    lock = _LOCKDOWN_LOCKS.setdefault(guild.id, asyncio.Lock())
    async with lock:
        return await _end_lockdown_inner(guild, by, manual)


async def _end_lockdown_inner(guild: discord.Guild, by: str, manual: bool = True):
    cfg = get_cfg(guild.id)
    ld = cfg.get("lockdown", {})
    if not ld.get("active"):
        return False
    # استرجاع الصلاحيات المحفوظة بدقة + حراسة القنوات الحساسة (الميديا/الكلان/القراءة فقط)
    vr = get_role(guild, C.VERIFIED_ROLE)
    cr = get_role(guild, C.CLAN_ROLE)
    media_norms = {C.normalize_discord_name(n) for n in C.MEDIA_ONLY_CHANNELS}
    custom_media = set(cfg.get("media_channels", []))
    readonly_norms = {C.normalize_discord_name(n) for n in C.READONLY_CHANNELS} | {
        C.normalize_discord_name(C.CH_ROLES),
        C.normalize_discord_name(C.CH_GAME_PLAY),
        C.normalize_discord_name(C.CH_RULES),
        C.normalize_discord_name(C.CH_WELCOME),
    }
    clan_norm = C.normalize_discord_name(C.CH_CLAN_CHAT)

    def _restore(new_ows: dict, target, st: dict):
        """رجّع الحالة الأصلية بالظبط:
        كانت فيها صلاحيات → نستبدلها كما كانت.
        كانت فاضية (الروم كانت بتورث من القسم) → نشيل الـ overwrite
        اللي ضفناه في القفل — عشان القفل ما يفضلش ساري للأبد."""
        if st.get("allow") or st.get("deny"):
            new_ows[target] = discord.PermissionOverwrite.from_pair(
                discord.Permissions(st["allow"]),
                discord.Permissions(st["deny"]))
        else:
            new_ows.pop(target, None)

    for ch_id in ld.get("locked", []):
        ch = guild.get_channel(ch_id)
        state = ld.get("saved", {}).get(str(ch_id), {})
        if ch is None:
            continue
        try:
            ch_norm = C.normalize_discord_name(ch.name)
            if ch_norm == clan_norm:
                new_ows = clan_chat_ows(guild)
            elif (ch_norm in media_norms or ch.id in custom_media) and isinstance(ch, discord.TextChannel):
                new_ows = media_ows(guild)
            else:
                new_ows = dict(ch.overwrites)
                if "allow" in state:      # الشكل القديم — everyone بس
                    _restore(new_ows, guild.default_role, state)
                else:
                    if "everyone" in state:
                        _restore(new_ows, guild.default_role, state["everyone"])
                    if "verified" in state and vr is not None:
                        _restore(new_ows, vr, state["verified"])
                    if "clan" in state and cr is not None:
                        _restore(new_ows, cr, state["clan"])
                # حراسة إضافية: قنوات القراءة فقط تبقى send_messages=False للأعضاء أبدًا
                if ch_norm in readonly_norms and isinstance(ch, discord.TextChannel) and vr is not None:
                    cur = new_ows.get(vr) or ov(view_channel=True, read_message_history=True)
                    cur.send_messages = False
                    cur.mention_everyone = False
                    new_ows[vr] = cur
            await ch.edit(overwrites=new_ows,
                          reason=f"فك الطوارئ بواسطة {by}")
        except Exception:
            pass
    cfg["lockdown"] = {"active": False, "kind": "", "saved": {}, "locked": [],
                       "released": time.time()}
    save_cfg(guild.id, cfg)
    await log_action(guild, "🔓 فك الطوارئ",
                     f"اتفك وضع الطوارئ {'يدويًا' if manual else 'تلقائيًا (هدوء 15 دقيقة)'} "
                     f"— بواسطة {by}", 0x2ECC71, C.CH_SERVER_LOG)
    return True


class LockdownEndView(_SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🔓 إنهاء وضع الطوارئ | End lockdown",
                       style=discord.ButtonStyle.success, custom_id="lockdown_end")
    async def end(self, interaction: discord.Interaction, button: discord.ui.Button):
        if staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ للمشرف فما فوق.",
                                                           ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ok = await end_lockdown(interaction.guild, str(interaction.user.mention))
        await interaction.followup.send(
            "🔓 انتهى وضع الطوارئ." if ok else "مفيش طوارئ شغّال دلوقتي.",
            ephemeral=True)


@tasks.loop(seconds=60)
async def lockdown_watchdog():
    """يفك الطوارئ أوتوماتيك بعد 15 دقيقة هدوء تام."""
    try:
        now = time.time()
        for guild in list(bot.guilds):
            try:
                cfg = get_cfg(guild.id)
                ld = cfg.get("lockdown", {})
                if ld.get("active") and now - ld.get("last_activity", now) >= C.LOCKDOWN_RELEASE_SECONDS:
                    await end_lockdown(guild, "المراقب الزمني", manual=False)
            except Exception as ex:
                print(f"[lockdown-watchdog] {guild.id}: {ex}")
    except Exception as ex:
        print(f"[lockdown-watchdog] {ex}")


@lockdown_watchdog.before_loop
async def _before_watchdog():
    await bot.wait_until_ready()
# ══════════════════════ محرك /setup — البناء الاحترافي ══════════════════════
# ترتيب هرم الرتب + 8 أقسام رئيسية + 10 أقسام ألعاب + upsert_panel
# + Topic/Slowmode لكل روم + /fixperms

async def edit_role_positions(guild: discord.Guild, errors: list) -> int:
    """يرتّب كل الرتب صح تحت رتبة البوت من فوق لتحت حسب ROLE_HIERARCHY."""
    me_top = guild.me.top_role
    wanted = []
    for name in C.ROLE_HIERARCHY:
        r = get_role(guild, name)
        if r and r < me_top:
            wanted.append(r)
    # رتب الألعاب ثم الجنسيات
    for name in C.GAME_ROLE_NAMES:
        r = get_role(guild, name)
        if r and r < me_top:
            wanted.append(r)
    for name in C.ALL_NATION_NAMES + [C.INTERNATIONAL_ROLE]:
        r = get_role(guild, name)
        if r and r < me_top:
            wanted.append(r)
    positions = {}
    pos = max(1, me_top.position - 1)
    for r in wanted:
        positions[r] = pos
        pos -= 1
        if pos < 1:
            break
    moved = 0
    try:
        # نقسمها دفعات صغيرة عشان ما نعملش overwrite لرتب فوق البوت
        result = await guild.edit_role_positions(positions=positions,
                                                 reason="/auto hierarchy setup")
        moved = len(result)
    except Exception as e:
        errors.append(f"ترتيب الرتب: {e}")
    return moved


async def _ensure_role(guild, name, color, hoist, perms=None, errors=None,
                       mentionable=None, *, role=None):
    r = role if role is not None else get_role(guild, name)
    if r is None:
        try:
            kw = {"name": name, "hoist": hoist}
            if color is not None:
                kw["colour"] = discord.Colour(color)
            if perms is not None:
                kw["permissions"] = perms
            if mentionable is not None:
                kw["mentionable"] = mentionable
            r = await guild.create_role(**kw, reason="/setup")
        except Exception as e:
            if errors is not None:
                errors.append(f"رتبة {name}: {e}")
            return None
    else:
        # تحديث الاسم/اللون/الخاصيات في طلب API واحد (ترقية ذكية بدون تكرار)
        try:
            edits = {}
            if r.name != name:
                edits["name"] = name
            if color is not None and r.colour.value != color:
                edits["colour"] = discord.Colour(color)
            if perms is not None and r.permissions != perms:
                edits["permissions"] = perms
            if r.hoist != hoist:
                edits["hoist"] = hoist
            if mentionable is not None and r.mentionable != mentionable:
                edits["mentionable"] = mentionable
            if edits:
                r = await r.edit(**edits, reason="/setup reconcile") or r
        except Exception as ex:
            if errors is not None:
                errors.append(f"رتبة {name}: تعذّر تطبيق المواصفات: {ex}")
    if r.name != name:
        if errors is not None:
            errors.append(f"رتبة {name}: الاسم الفعلي ما زال {r.name}")
    if color is not None and r.colour.value != color:
        if errors is not None:
            errors.append(f"رتبة {name}: اللون لا يطابق الإعداد المطلوب")
    if r.hoist != hoist:
        if errors is not None:
            errors.append(f"رتبة {name}: إعداد الظهور لا يطابق المطلوب")
    if perms is not None and r.permissions != perms:
        if errors is not None:
            errors.append(f"رتبة {name}: الصلاحيات لا تطابق الإعداد المطلوب")
    if mentionable is not None and r.mentionable != mentionable:
        if errors is not None:
            errors.append(f"رتبة {name}: إعداد المنشن لا يطابق المطلوب")
    return r


async def _ensure_staff_role(guild, name, color, hoist, perms, errors):
    """ينشئ/يصلح رتبة الإدارة دون تبنّي دور مزيف لمجرد تطابق اسمه."""
    records = _staff_role_records(guild.id)
    role_id = records.get(name)
    role = guild.get_role(role_id) if role_id else None
    if role is None:
        normalized_name = C.normalize_discord_name(name)
        named_roles = [
            candidate for candidate in guild.roles
            if C.normalize_discord_name(candidate.name) == normalized_name
        ]
        matches = [candidate for candidate in named_roles
                   if candidate.permissions.value == perms.value]
        if len(matches) == 1:
            role = matches[0]
        elif len(matches) > 1:
            errors.append(
                f"رتبة {name}: توجد أدوار متطابقة بالاسم والصلاحيات؛ أزل التكرار ثم أعد /setup"
            )
            return None
        else:
            try:
                role = await guild.create_role(
                    name=name,
                    colour=discord.Colour(color) if color is not None else discord.Colour.default(),
                    hoist=hoist,
                    permissions=perms,
                    mentionable=False,
                    reason="/setup — إنشاء رتبة إدارة موثوقة",
                )
            except Exception as ex:
                errors.append(f"رتبة إدارة موثوقة {name}: تعذّر الإنشاء: {ex}")
                return None
            if named_roles:
                log.warning(
                    "أُنشئت رتبة إدارية موثوقة منفصلة في السيرفر %s بسبب دور بالاسم نفسه لا يطابق صلاحياتها: %s",
                    guild.id, name,
                )
                errors.append(
                    f"رتبة {name}: أُنشئت نسخة موثوقة منفصلة؛ راجع العضويات في الرتب القديمة المتطابقة بالاسم"
                )

    role = await _ensure_role(
        guild, name, color, hoist, perms, errors,
        mentionable=False, role=role,
    )
    if role is None:
        return None
    try:
        _register_trusted_staff_role(guild.id, name, role.id)
    except (sqlite3.Error, ValueError) as ex:
        errors.append(f"رتبة {name}: تعذّر تسجيل المعرّف الموثوق: {ex}")
        return None
    return role


def staff_ows(guild, *, min_level: int = 2, send: bool = True,
              manage: bool = True, support_manage: bool = False):
    """صلاحيات فريق الإدارة على القنوات (Zero-Betrayal):
    - mention_everyone مقفول عن كل الرتب تحت المؤسس (lvl < 5) — الإعلانات تتم عبر /announce المسجّل!
    - support_manage=True يمنح الدعم manage_messages و manage_threads حصريًا داخل التذاكر."""
    ows = {}
    for name, lvl, r in _trusted_staff_roles(guild, min_level):
        if r:
            can_manage = manage and (lvl >= 3 or (support_manage and lvl == 2))
            kw = dict(
                view_channel=True, send_messages=send,
                read_message_history=True, connect=True, speak=True,
                attach_files=send, embed_links=send,
                manage_messages=can_manage,
                mention_everyone=(True if lvl >= 5 else False),
            )
            if can_manage:
                kw["manage_threads"] = True
            ows[r] = ov(**kw)
    return ows


def panel_staff_ows(guild):
    """لقنوات اللوحات الثابتة والقراءة فقط (القوانين/التفعيل/الرتب/الأخبار/الترقيات/السوق/التذاكر...):
    البوت يكتب دائمًا، وكل الإدارة تراها، لكن الإرسال وتعديل الرسائل للإدارة العليا (level >= 4) فقط بدون mention_everyone."""
    ows = {
        guild.me: ov(view_channel=True, send_messages=True,
                     read_message_history=True, attach_files=True,
                     embed_links=True, manage_messages=True),
    }
    for name, lvl, r in _trusted_staff_roles(guild):
        if r:
            high = lvl >= 4
            ows[r] = ov(view_channel=True, send_messages=high,
                        send_messages_in_threads=high,
                        create_public_threads=high,
                        create_private_threads=high,
                        read_message_history=True, manage_messages=high,
                        mention_everyone=(True if lvl >= 5 else False))
    return ows


def audit_log_ows(guild):
    """سجلات العقوبات والمراقبة: القراءة للمشرفين فما فوق، والكتابة للبوت فقط."""
    ows = {
        guild.default_role: ov(view_channel=False, send_messages=False),
        guild.me: ov(view_channel=True, send_messages=True,
                     read_message_history=True, attach_files=True,
                     embed_links=True),
    }
    for _name, _level, role in _trusted_staff_roles(guild, min_level=3):
        if role:
            ows[role] = ov(view_channel=True, send_messages=False,
                           send_messages_in_threads=False,
                           read_message_history=True, manage_messages=False)
    return ows


# قيود «صفر إزعاج» القياسية على كل الأعضاء العاديين والرتب الضعيفة في جميع القنوات النصية والصوتية
_ZERO_NOISE_MEMBER_LOCK = dict(
    mention_everyone=False,
    send_tts_messages=False,
    use_soundboard=False,
    use_external_sounds=False,
    send_voice_messages=False,
    create_private_threads=False,
    use_external_apps=False,
    send_polls=False,
)


def gateway_unverified_ows(guild, *, hide_for_verified: bool = False):
    """🔒 صلاحيات القناتين الوحيدتين الظاهرتين للغريب قبل التفعيل (القوانين + التفعيل فقط):
    قراءة فقط بدون كتابة ولا تفاعلات ولا ثريدات ولا أي إزعاج.
    عند hide_for_verified=True (قناة التفعيل) تختفي تلقائيًا بعد حصول العضو على Verified."""
    ows = {
        guild.default_role: ov(
            view_channel=True,
            read_message_history=True,
            send_messages=False,
            send_messages_in_threads=False,
            create_public_threads=False,
            add_reactions=False,
            attach_files=False,
            embed_links=False,
            use_external_emojis=False,
            **_ZERO_NOISE_MEMBER_LOCK,
        ),
        **panel_staff_ows(guild),
    }
    if hide_for_verified:
        vr = get_role(guild, C.VERIFIED_ROLE)
        if vr:
            ows[vr] = ov(view_channel=False)
    return ows


def trap_ows(guild):
    """🚨 صلاحيات المصيدة الأمنية: مخفية 100% عن الغرباء قبل التفعيل، وتظهر للموثّقين فقط
    مفتوحة الإرسال لاصطياد الحسابات المخترقة وبوتات السبام."""
    ows = {
        guild.default_role: ov(
            view_channel=False,
            send_messages=False,
            read_message_history=False,
            **_ZERO_NOISE_MEMBER_LOCK,
        ),
        **panel_staff_ows(guild),
    }
    vr = get_role(guild, C.VERIFIED_ROLE)
    if vr:
        ows[vr] = ov(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            send_messages_in_threads=False,
            create_public_threads=False,
            **_ZERO_NOISE_MEMBER_LOCK,
        )
    return ows


def verified_ows(guild, send=True, connect=True, attach_files=None):
    """صلاحيات الموثّقين الآمنة — قفل محكم في رومات القراءة فقط (يمنع الكتابة والثريدات عن @everyone والموثقين)."""
    base_lock = dict(_ZERO_NOISE_MEMBER_LOCK)
    if not send:
        base_lock.update(
            send_messages_in_threads=False,
            create_public_threads=False,
            create_private_threads=False,
        )
    ows = {
        guild.default_role: ov(view_channel=False, send_messages=False,
                               send_messages_in_threads=False,
                               create_public_threads=False,
                               **_ZERO_NOISE_MEMBER_LOCK),
        guild.me: ov(view_channel=True, send_messages=True,
                     read_message_history=True, attach_files=True,
                     embed_links=True, manage_messages=True),
    }
    v = get_role(guild, C.VERIFIED_ROLE)
    if v:
        kw = dict(view_channel=True, send_messages=send,
                  read_message_history=True, connect=connect, speak=True,
                  **base_lock)
        if attach_files is not None:
            kw["attach_files"] = attach_files
            kw["embed_links"] = attach_files
        ows[v] = ov(**kw)
    return ows


def stream_channel_ows(guild):
    """توافق قديم لقسم البث؛ تُعرض قنوات صنّاع المحتوى الفعلية وفق صلاحيات كل قناة."""
    ows = {
        **verified_ows(guild, send=False),
        **panel_staff_ows(guild),
        **staff_ows(guild, min_level=3, send=True, manage=True),
    }
    sr = get_role(guild, C.STREAMER_ROLE)
    if sr:
        ows[sr] = ov(
            view_channel=True, send_messages=False,
            send_messages_in_threads=False,
            create_public_threads=False,
            read_message_history=True,
            **_ZERO_NOISE_MEMBER_LOCK,
        )
    return ows


def _setup_category_overwrites(guild):
    """مصدر موحّد لصلاحيات الأقسام الثابتة التي ينشئها /setup ويعيدها /update."""
    sows = staff_ows(guild)
    psows = panel_staff_ows(guild)
    return {
        C.CAT_GATEWAY: {**verified_ows(guild, send=False), **psows},
        C.CAT_NEWS: {**verified_ows(guild, send=False), **psows},
        C.CAT_GENERAL: {**verified_ows(guild), **sows},
        C.CAT_GAMING: {**verified_ows(guild), **sows},
        C.CAT_SHOP: {**verified_ows(guild, send=False), **psows},
        C.CAT_OPS: {guild.default_role: ov(view_channel=False), **sows},
    }


def _archived_stream_channel_ows(guild):
    """صلاحيات قنوات الصنّاع المفصولة: تظهر لفريق الإشراف فقط مع الاحتفاظ بالسجل."""
    ows = {guild.default_role: ov(view_channel=False, **_ZERO_NOISE_MEMBER_LOCK)}
    vr = get_role(guild, C.VERIFIED_ROLE)
    sr = get_role(guild, C.STREAMER_ROLE)
    if vr:
        ows[vr] = ov(view_channel=False)
    if sr:
        ows[sr] = ov(view_channel=False)
    ows.update(staff_ows(guild, min_level=3, send=False, manage=False))
    return ows


def media_ows(guild):
    """قنوات الصور والفيديوهات واللقطات: تسمح برفع المرفقات لكل عضو موثّق (حتى لفل 0) بدون إزعاج."""
    return {**verified_ows(guild, send=True, attach_files=True), **staff_ows(guild)}


def clan_chat_ows(guild):
    """شات الكلان السرّي: مخفي عن غير الكلان — يراه محاربو الكلان والإدارة فقط بدون إزعاج."""
    ows = {guild.default_role: ov(view_channel=False, **_ZERO_NOISE_MEMBER_LOCK)}
    vr = get_role(guild, C.VERIFIED_ROLE)
    if vr:
        ows[vr] = ov(view_channel=False)
    cr = get_role(guild, C.CLAN_ROLE)
    if cr:
        ows[cr] = ov(view_channel=True, send_messages=True,
                     read_message_history=True, attach_files=True,
                     embed_links=True, **_ZERO_NOISE_MEMBER_LOCK)
    ows.update(staff_ows(guild))
    return ows


def afk_voice_ows(guild):
    """غرفة AFK: للموثّقين فقط (مخفية عن الزوار) وصامتة تمامًا بدون مايك أو بث."""
    ows = {guild.default_role: ov(view_channel=False)}
    vr = get_role(guild, C.VERIFIED_ROLE)
    if vr:
        ows[vr] = ov(view_channel=True, connect=True, speak=False, stream=False)
    ows.update(staff_ows(guild, send=False, manage=False))
    return ows


async def ensure_category(guild, name, overwrites, errors):
    expected = dict(overwrites or {})
    cat = find_category(guild, name)
    if cat is None:
        try:
            cat = await guild.create_category(name, overwrites=expected, reason="/setup")
        except Exception as ex:
            errors.append(f"تصنيف {name}: {ex}")
            return None
    else:
        edits = {}
        if cat.name != name:
            edits["name"] = name
        if dict(getattr(cat, "overwrites", {}) or {}) != expected:
            edits["overwrites"] = expected
        if edits:
            try:
                cat = await cat.edit(**edits, reason="/setup reconcile") or cat
            except Exception as ex:
                errors.append(f"تصنيف {name}: تعذّر تطبيق المواصفات: {ex}")
    if cat.name != name:
        errors.append(f"تصنيف {name}: الاسم الفعلي ما زال {cat.name}")
    if dict(getattr(cat, "overwrites", {}) or {}) != expected:
        errors.append(f"تصنيف {name}: الصلاحيات الفعلية لا تطابق إعداد /setup")
    return cat


async def ensure_text(guild, cat, name, errors, topic=None, slowmode=None,
                      overwrites=None):
    if cat is None:
        errors.append(f"روم {name}: القسم المطلوب غير موجود")
        return None
    spec_topic, spec_slow = C.CHANNEL_SPECS.get(name, (topic, slowmode))
    final_topic = topic if topic is not None else spec_topic
    desired_slow = slowmode if slowmode is not None else (spec_slow if spec_slow is not None else 0)
    expected_overwrites = dict(overwrites or {})
    ch = find_text_channel(guild, name, cat=cat)
    # لو القناة موجودة في تصنيف قديم، ننقلها بدل إنشاء نسخة ثانية.
    if ch is None and name not in (C.GCH_CHAT, C.GCH_CLIPS):
        ch = find_text_channel(guild, name)
    if ch is None:
        try:
            ch = await cat.create_text_channel(
                name,
                topic=final_topic,
                slowmode_delay=desired_slow,
                overwrites=expected_overwrites,
                reason="/setup",
            )
        except Exception as ex:
            errors.append(f"روم {name}: {ex}")
            return None
    edits = {}
    if ch.category_id != cat.id:
        edits["category"] = cat
    if ch.name != name:
        edits["name"] = name
    if getattr(ch, "topic", None) != final_topic:
        edits["topic"] = final_topic
    if getattr(ch, "slowmode_delay", 0) != desired_slow:
        edits["slowmode_delay"] = desired_slow
    if dict(getattr(ch, "overwrites", {}) or {}) != expected_overwrites:
        edits["overwrites"] = expected_overwrites
    if edits:
        try:
            ch = await ch.edit(**edits, reason="/setup reconcile") or ch
        except Exception as ex:
            errors.append(f"روم {name}: تعذّر تطبيق المواصفات: {ex}")
    if ch.name != name:
        errors.append(f"روم {name}: الاسم الفعلي ما زال {ch.name}")
    if ch.category_id != cat.id:
        errors.append(f"روم {name}: لم تنتقل إلى القسم {cat.name}")
    if getattr(ch, "topic", None) != final_topic:
        errors.append(f"روم {name}: الوصف (Topic) لا يطابق الإعداد المطلوب")
    if getattr(ch, "slowmode_delay", 0) != desired_slow:
        errors.append(f"روم {name}: الـ Slowmode لا يطابق الإعداد المطلوب")
    if dict(getattr(ch, "overwrites", {}) or {}) != expected_overwrites:
        errors.append(f"روم {name}: الصلاحيات لا تطابق إعداد /setup")
    return ch


async def _bulk_order_positions(guild: discord.Guild, groups: list, reason: str = "ترتيب القنوات والأقسام") -> int:
    """يرتّب الأقسام والقنوات في طلب PATCH مجمّع واحد (bulk_channel_update) بدون أي 429 Rate Limit.
    يفصل تلقائيًا بين الأقسام والقنوات النصية والصوتية داخل كل مجموعة لتفادي تضارب فهارس ديسكورد."""
    payload = []
    seen_ids = set()
    for grp in groups:
        valid = [c for c in grp if c is not None]
        if not valid:
            continue
        # فصل الفئات (categories) عن القنوات النصية عن القنوات الصوتية لأن ديسكورد يرقّم كل نوع مستقلًا
        buckets = [[], [], []]
        for ch in valid:
            if isinstance(ch, discord.CategoryChannel):
                buckets[0].append(ch)
            elif isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
                buckets[2].append(ch)
            else:
                buckets[1].append(ch)
        for b in buckets:
            if not b:
                continue
            # نتحقق هل الترتيب الفعلي مختلف قبل إضافته للـ payload
            if all(ch.position == idx for idx, ch in enumerate(b)):
                continue
            for idx, ch in enumerate(b):
                if ch.id not in seen_ids:
                    payload.append({"id": ch.id, "position": idx})
                    seen_ids.add(ch.id)
    if not payload:
        return 0
    try:
        await guild._state.http.bulk_channel_update(guild.id, payload, reason=reason)
        return len(payload)
    except Exception:
        # fallback آمن لو فشل الطلب المجمّع
        done = 0
        for item in payload:
            ch = guild.get_channel(item["id"])
            if ch is not None:
                try:
                    await ch.edit(position=item["position"], reason=reason)
                    done += 1
                except Exception:
                    pass
        return done


async def _order_channels(channels: list):
    """يرتّب القنوات داخل القسم بدقة في طلب مجمّع واحد بدون Rate Limit."""
    valid = [c for c in channels if c is not None]
    if not valid:
        return
    await _bulk_order_positions(valid[0].guild, [valid], reason="/setup — ترتيب القنوات")


async def ensure_voice(guild, cat, name, errors, overwrites=None):
    if cat is None:
        errors.append(f"فويس {name}: القسم المطلوب غير موجود")
        return None
    expected_overwrites = dict(overwrites or {})
    ch = find_voice_channel(guild, name, cat=cat)
    if ch is None:
        try:
            ch = await cat.create_voice_channel(
                name, overwrites=expected_overwrites, reason="/setup")
        except Exception as ex:
            errors.append(f"فويس {name}: {ex}")
            return None
    edits = {}
    if ch.category_id != cat.id:
        edits["category"] = cat
    if ch.name != name:
        edits["name"] = name
    if dict(getattr(ch, "overwrites", {}) or {}) != expected_overwrites:
        edits["overwrites"] = expected_overwrites
    if edits:
        try:
            ch = await ch.edit(**edits, reason="/setup reconcile") or ch
        except Exception as ex:
            errors.append(f"فويس {name}: تعذّر تطبيق المواصفات: {ex}")
    if ch.name != name:
        errors.append(f"فويس {name}: الاسم الفعلي ما زال {ch.name}")
    if ch.category_id != cat.id:
        errors.append(f"فويس {name}: لم تنتقل إلى القسم {cat.name}")
    if dict(getattr(ch, "overwrites", {}) or {}) != expected_overwrites:
        errors.append(f"فويس {name}: الصلاحيات لا تطابق إعداد /setup")
    return ch


def _legacy_stream_platform_channel_aliases() -> set[str]:
    fixed_names = set(C.LEGACY_STREAM_PLATFORM_CHANNELS)
    retired_names = set(C.LEGACY_STREAM_ARCHIVE_CHANNEL_NAMES.values())
    aliases = {
        C.normalize_discord_name(name)
        for name in fixed_names | retired_names
    }
    aliases.update(
        C.normalize_discord_name(alias)
        for alias, canonical in C.LEGACY_CHANNEL_RENAMES.items()
        if canonical in fixed_names
    )
    return aliases


def _tracked_streamer_channel_ids(guild_id: int) -> set[int]:
    """يحمي القنوات المرتبطة بصانع محتوى من التنظيف بالاسم، حتى أثناء الترحيل."""
    ids = {
        int(row[0])
        for row in _db.execute(
            "SELECT channel_id FROM streamer_channels WHERE guild_id=?",
            (guild_id,),
        ).fetchall()
        if row[0]
    }
    for row in _db.execute(
        "SELECT ch_live,ch_yt,ch_fans FROM streamers WHERE guild_id=?",
        (guild_id,),
    ).fetchall():
        ids.update(int(channel_id) for channel_id in row if channel_id)
    return ids


# مسارات حذف القنوات القديمة لا تعمل افتراضيًا، حتى لو بدأ /setup أو التوفيق التلقائي.
_LEGACY_CHANNEL_CLEANUP_ENABLED = False


async def _delete_legacy_stream_platform_channels(
    guild: discord.Guild,
    errors: list[str],
) -> int:
    """يحذف أسماء قنوات المنصات العامة المتقاعدة صراحةً، بما فيها أرشيفات النسخة القديمة."""
    legacy_aliases = _legacy_stream_platform_channel_aliases()
    if not _LEGACY_CHANNEL_CLEANUP_ENABLED:
        if any(C.normalize_discord_name(channel.name) in legacy_aliases
               for channel in getattr(guild, "text_channels", ())):
            errors.append("حذف قنوات المنصات القديمة معطّل؛ أُبقيت القنوات | Legacy channel cleanup disabled")
        return 0
    protected_ids = _tracked_streamer_channel_ids(guild.id)
    creator_category_prefixes = {
        C.normalize_discord_name(prefix) + " —"
        for prefix in C.LEGACY_STREAM_CATEGORY_PREFIXES
    }
    removed = 0
    for channel in list(guild.text_channels):
        if C.normalize_discord_name(channel.name) not in legacy_aliases:
            continue
        category = getattr(channel, "category", None)
        category_name = C.normalize_discord_name(getattr(category, "name", ""))
        topic = str(getattr(channel, "topic", "") or "")
        is_creator_channel = (
            channel.id in protected_ids
            or "creator_id=" in topic
            or any(category_name.startswith(prefix)
                   for prefix in creator_category_prefixes)
        )
        if is_creator_channel:
            log.info(
                "أُبقيت القناة %s (%s) لأنها مرتبطة بصانع محتوى؛ لا تُحذف بالاسم",
                channel.name, channel.id,
            )
            continue
        try:
            await channel.delete(
                reason="إزالة قنوات المنصات العامة المتقاعدة؛ التنبيهات أصبحت بقنوات كل صانع",
            )
        except Exception as ex:
            errors.append(f"تعذّر حذف القناة العامة القديمة {channel.name}: {ex}")
            continue

        removed += 1
        F._STICKY_MSG_IDS.pop(channel.id, None)
        F._STICKY_COUNTERS.pop(channel.id, None)
        task = F._STICKY_TASKS.pop(channel.id, None)
        if task is not None and not task.done():
            task.cancel()
        F._db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel.id,))
        _db.execute(
            "UPDATE streamer_channels SET active=0 WHERE channel_id=?",
            (channel.id,),
        )
        _db.execute(
            "UPDATE streamers SET "
            "ch_live=CASE WHEN ch_live=? THEN NULL ELSE ch_live END, "
            "ch_yt=CASE WHEN ch_yt=? THEN NULL ELSE ch_yt END, "
            "ch_fans=CASE WHEN ch_fans=? THEN NULL ELSE ch_fans END "
            "WHERE ch_live=? OR ch_yt=? OR ch_fans=?",
            (channel.id, channel.id, channel.id, channel.id, channel.id, channel.id),
        )
    F._db.commit()
    _db.commit()
    return removed


async def _archive_streamer_channel(
    guild: discord.Guild,
    channel: discord.TextChannel,
    user_id: int,
    platform: str,
    kind: str,
    errors: list[str],
) -> bool:
    """يخفي قناة صانع/منصة مفصولة في الأرشيف مع الحفاظ على سجلها كاملًا."""
    archive_category = find_category(guild, C.CAT_OPS)
    if archive_category is None:
        errors.append(f"{channel.name}: قسم الأرشيف/العمليات غير موجود؛ تُركت القناة كما هي")
        return False
    target_name = (
        f"🗄️・creator-{user_id % 10000:04d}-{platform}-{kind}-{channel.id % 10000:04d}"
    )[:100]
    marker = f"archived_creator_id={user_id};platform={platform};kind={kind}"
    edits = {}
    if channel.name != target_name:
        edits["name"] = target_name
    if channel.category_id != archive_category.id:
        edits["category"] = archive_category
    if channel.topic != marker:
        edits["topic"] = marker
    expected = _archived_stream_channel_ows(guild)
    if dict(getattr(channel, "overwrites", {}) or {}) != expected:
        edits["overwrites"] = expected
    if edits:
        try:
            channel = await channel.edit(
                **edits,
                reason="أرشفة قناة صانع/منصة دون حذف الرسائل أو سجل الأعضاء",
            ) or channel
        except Exception as ex:
            errors.append(f"أرشفة {channel.name}: {ex}")
            return False
    if (channel.category_id != archive_category.id or channel.name != target_name
            or dict(getattr(channel, "overwrites", {}) or {}) != expected):
        errors.append(f"أرشفة {target_name}: التحقق بعد التعديل لم ينجح")
        return False
    F._STICKY_MSG_IDS.pop(channel.id, None)
    F._STICKY_COUNTERS.pop(channel.id, None)
    sticky_task = F._STICKY_TASKS.pop(channel.id, None)
    if sticky_task is not None and not sticky_task.done():
        sticky_task.cancel()
    F._db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel.id,))
    F._db.commit()
    return True


# لا يُفعّل تنظيف رسائل البوت القديمة تلقائيًا قبل تجربة معتمدة ومراجعة مستقلة.
_LEGACY_MESSAGE_CLEANUP_ENABLED = False


async def _purge_stale_bot_panels(
    channel: discord.TextChannel | None,
    keep_ids: set[int] | None = None,
    match_titles: tuple[str, ...] | list[str] | None = None,
    match_filenames: tuple[str, ...] | list[str] | None = None,
    match_component_ids: tuple[str, ...] | list[str] | None = None,
    limit: int = 100,
    errors: list[str] | None = None,
) -> int:
    """يحذف النسخ القديمة التابعة للبوت فقط، حتى لو تغيّر عنوان اللوحة أو نصها."""
    if not _LEGACY_MESSAGE_CLEANUP_ENABLED:
        if errors is not None:
            errors.append("تنظيف اللوحات القديمة معطّل | Legacy panel cleanup disabled")
        return 0
    own_id = getattr(getattr(bot, "user", None), "id", None)
    if channel is None or own_id is None:
        return 0

    def _normalise_title(value: str) -> str:
        text = C._BIDI_CLEAN_RX.sub("", str(value or ""))
        return re.sub(r"\s+", " ", text).strip().casefold()

    keep = set(keep_ids or ())
    titles_norm = [
        _normalise_title(title) for title in (match_titles or ())
        if title and _normalise_title(title)
    ]
    files_norm = {str(name).strip().casefold() for name in (match_filenames or ()) if name and str(name).strip()}
    component_ids = {str(custom_id) for custom_id in (match_component_ids or ()) if custom_id}
    if not titles_norm and not files_norm and not component_ids:
        return 0

    removed = 0
    inspected_ids: set[int] = set()

    async def _inspect(message):
        nonlocal removed
        message_id = getattr(message, "id", None)
        if message_id is not None:
            if message_id in inspected_ids:
                return
            inspected_ids.add(message_id)
        author_id = getattr(getattr(message, "author", None), "id", None)
        if message_id in keep or author_id != own_id:
            return

        filename_match = any(
            str(getattr(attachment, "filename", "")).strip().casefold() in files_norm
            for attachment in getattr(message, "attachments", ())
        )
        actual_component_ids = {
            str(getattr(component, "custom_id", ""))
            for row in (getattr(message, "components", ()) or ())
            for component in (getattr(row, "children", ()) or ())
            if getattr(component, "custom_id", None)
        }
        component_match = bool(component_ids & actual_component_ids)
        title_match = False
        if titles_norm:
            for embed in getattr(message, "embeds", ()):
                actual_title = _normalise_title(getattr(embed, "title", ""))
                if any(
                    actual_title == wanted
                    or (
                        len(actual_title) >= 16 and len(wanted) >= 16
                        and (wanted in actual_title or actual_title in wanted)
                    )
                    for wanted in titles_norm
                ):
                    title_match = True
                    break

        if not (filename_match or component_match or title_match):
            return
        try:
            await message.delete()
            removed += 1
        except (discord.Forbidden, discord.HTTPException) as ex:
            log.debug("تعذر حذف لوحة مكررة %s في %s: %s", message_id or "?", channel.id, ex)
            if errors is not None:
                errors.append(f"تعذر حذف رسالة البوت المكررة {message_id or '?'} في {channel.id}: {ex}")

    try:
        async for message in channel.history(limit=max(1, min(int(limit), 100))):
            await _inspect(message)
    except (discord.Forbidden, discord.HTTPException) as ex:
        log.warning("تعذر فحص سجل اللوحات في %s: %s", getattr(channel, "id", "?"), ex)
        if errors is not None:
            errors.append(f"تعذر فحص سجل الرسائل في {getattr(channel, 'id', '?')}: {ex}")
    except Exception as ex:
        log.debug("تعذر فحص سجل اللوحات في %s: %s", getattr(channel, "id", "?"), ex)
        if errors is not None:
            errors.append(f"تعذر فحص سجل الرسائل في {getattr(channel, 'id', '?')}: {ex}")

    # قد تبقى نسخة قديمة مثبتة خارج آخر 100 رسالة؛ افحص المثبّتات أيضًا.
    pins = getattr(channel, "pins", None)
    if pins is not None:
        try:
            for message in await pins():
                await _inspect(message)
        except (discord.Forbidden, discord.HTTPException) as ex:
            log.debug("تعذر فحص الرسائل المثبتة في %s: %s", channel.id, ex)
            if errors is not None:
                errors.append(f"تعذر فحص الرسائل المثبتة في {channel.id}: {ex}")
        except Exception as ex:
            log.debug("تعذر فحص الرسائل المثبتة في %s: %s", channel.id, ex)
            if errors is not None:
                errors.append(f"تعذر فحص الرسائل المثبتة في {channel.id}: {ex}")
    return removed


_ASSET_SHA_CACHE: dict[str, tuple[float, str]] = {}


def _component_value(value):
    return getattr(value, "value", value)


def _panel_view_custom_ids(view: discord.ui.View | None) -> list[str]:
    """المعرّفات الثابتة للأزرار والقوائم؛ تصلح لتعقّب نسخة اللوحة بعد تغيّر نصها."""
    return [
        str(custom_id)
        for child in (getattr(view, "children", ()) or ())
        if (custom_id := getattr(child, "custom_id", None))
    ]


def _panel_component_signature(component) -> dict:
    """تمثيل ثابت لكل ما يغيّر سلوك أو نص مكوّنات لوحة ديسكورد."""
    try:
        options = getattr(component, "options", ()) or ()
    except Exception:
        options = ()
    option_sig = []
    for option in options:
        try:
            emoji = getattr(option, "emoji", None)
            option_sig.append({
                "label": getattr(option, "label", None) or "",
                "value": getattr(option, "value", None) or "",
                "description": getattr(option, "description", None) or "",
                "emoji": str(emoji) if emoji is not None else None,
                "default": bool(getattr(option, "default", False)),
            })
        except Exception:
            option_sig.append({"invalid": True})
    try:
        channel_types = getattr(component, "channel_types", ()) or ()
    except Exception:
        channel_types = ()
    try:
        emoji = getattr(component, "emoji", None)
    except Exception:
        emoji = None
    signature = {
        "type": _component_value(getattr(component, "type", None)),
        "custom_id": getattr(component, "custom_id", None),
        "label": getattr(component, "label", None) or "",
        "placeholder": getattr(component, "placeholder", None) or "",
        "style": _component_value(getattr(component, "style", None)),
        "url": getattr(component, "url", None),
        "emoji": str(emoji) if emoji is not None else None,
        "disabled": bool(getattr(component, "disabled", False)),
        "min_values": getattr(component, "min_values", None),
        "max_values": getattr(component, "max_values", None),
        "channel_types": [_component_value(kind) for kind in channel_types],
        "options": option_sig,
    }
    return signature


def _asset_file_sha1(path: str | None) -> str:
    """يحسب SHA-1 لملف صورة/GIF مع كاش حسب mtime لتفادي قراءة القرص كل مرة."""
    if not path or not os.path.isfile(path):
        return ""
    try:
        mt = os.path.getmtime(path)
        hit = _ASSET_SHA_CACHE.get(path)
        if hit and hit[0] == mt:
            return hit[1]
        with open(path, "rb") as fh:
            digest = hashlib.sha1(fh.read()).hexdigest()
        _ASSET_SHA_CACHE[path] = (mt, digest)
        return digest
    except Exception:
        return ""


def _panel_fingerprint(content: str | None, embed: discord.Embed | None,
                       view: discord.ui.View | None, img_sha: str = "") -> str:
    """يحسب بصمة SHA-1 ثابتة لمحتوى اللوحة (النص + الإيمبد بدون timestamp + الأزرار + بصمة الـ GIF)
    لتجنّب تعديل أي رسالة ثابتة لم يتغيّر محتواها الفعلي."""
    ed = embed.to_dict() if embed is not None else {}
    ed.pop("timestamp", None)
    view_sig = []
    if view is not None:
        for child in getattr(view, "children", ()):
            view_sig.append(_panel_component_signature(child))
    payload = json.dumps(
        {"c": content or "", "e": ed, "v": view_sig, "i": img_sha or ""},
        sort_keys=True, ensure_ascii=False, default=str,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _message_matches_panel(msg: discord.Message, content: str | None,
                           embed: discord.Embed | None, image_name: str | None,
                           view: discord.ui.View | None = None) -> bool:
    """يقارن رسالة موجودة بالفعل بالمحتوى والواجهة المتوقّعين قبل تثبيت بصمتها."""
    if (msg.content or "") != (content or ""):
        return False
    if embed is None:
        if len(msg.embeds) != 0:
            return False
    else:
        if len(msg.embeds) != 1:
            return False
        em0 = msg.embeds[0]
        if (em0.title or "") != (embed.title or ""):
            return False
        if (em0.description or "") != (embed.description or ""):
            return False
        if (em0.author.name if em0.author else "") != (embed.author.name if embed.author else ""):
            return False
        if (em0.author.url if em0.author else "") != (embed.author.url if embed.author else ""):
            return False
        if (em0.author.icon_url if em0.author else "") != (embed.author.icon_url if embed.author else ""):
            return False
        if (em0.footer.text if em0.footer else "") != (embed.footer.text if embed.footer else ""):
            return False
        if (em0.footer.icon_url if em0.footer else "") != (embed.footer.icon_url if embed.footer else ""):
            return False
        if (em0.url or "") != (embed.url or ""):
            return False
        if (em0.color.value if em0.color else None) != (embed.color.value if embed.color else None):
            return False
        if (em0.thumbnail.url if em0.thumbnail else "") != (embed.thumbnail.url if embed.thumbnail else ""):
            return False
        if not image_name and (em0.image.url if em0.image else "") != (embed.image.url if embed.image else ""):
            return False
        if len(em0.fields) != len(embed.fields):
            return False
        for f1, f2 in zip(em0.fields, embed.fields, strict=False):
            if ((f1.name or "") != (f2.name or "")
                    or (f1.value or "") != (f2.value or "")
                    or f1.inline != f2.inline):
                return False
    existing_components = [
        child for row in (getattr(msg, "components", ()) or ())
        for child in (getattr(row, "children", ()) or ())
    ]
    expected_components = list(getattr(view, "children", ()) or ()) if view is not None else []
    if len(existing_components) != len(expected_components):
        return False
    actual_sig = [_panel_component_signature(component) for component in existing_components]
    expected_sig = [_panel_component_signature(component) for component in expected_components]
    if actual_sig != expected_sig:
        return False
    if image_name:
        image_ref = str(image_name)
        want_fn = image_ref if os.path.splitext(image_ref)[1] else f"{image_ref}.gif"
        if not any(getattr(a, "filename", "") == want_fn for a in msg.attachments):
            return False
    return True


_PANEL_MARKER_PREFIX = "CB-PANEL:v1:"
_PANEL_ATTEMPT_PREFIX = "CB-PANEL-ATTEMPT:v1:"


def _mark_panel_embed(embed, key: str):
    """Append a stable key without removing existing footer text or icon."""
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key):
        raise ValueError("Invalid panel key")
    footer = getattr(embed, "footer", None)
    text = str(getattr(footer, "text", "") or "")
    marker = _PANEL_MARKER_PREFIX + key
    if C._BIDI_CLEAN_RX.sub("", text.split("\n")[-1]) == marker:
        return
    value = text + ("\n" if text else "") + marker
    if len(value) > 2048:
        raise ValueError("Panel footer has no room for identity marker")
    icon_url = getattr(footer, "icon_url", None)
    embed.set_footer(text=value, icon_url=icon_url)


def _apply_panel_marker(embed, key: str, attempt_marker=None):
    _mark_panel_embed(embed, key)
    if attempt_marker is not None:
        if not re.fullmatch(r"[0-9a-f]{32}", attempt_marker):
            raise ValueError("Invalid publication marker")
        footer = embed.footer
        value = str(footer.text or "") + "\n" + _PANEL_ATTEMPT_PREFIX + attempt_marker
        if len(value) > 2048:
            raise ValueError("Panel footer has no room for publication marker")
        embed.set_footer(text=value, icon_url=footer.icon_url)
    C.bidi_fix_embed(embed)
    # bidi formatting can truncate long footers; never emit a broken identity.
    footer = getattr(embed, "footer", None)
    text = C._BIDI_CLEAN_RX.sub("", str(getattr(footer, "text", "") or ""))
    lines = text.splitlines()
    if _PANEL_MARKER_PREFIX + key not in lines:
        raise ValueError("Panel marker lost during footer formatting")
    if attempt_marker is not None and _PANEL_ATTEMPT_PREFIX + attempt_marker not in lines:
        raise ValueError("Publication marker lost during footer formatting")


def _panel_message_marker(message):
    """Only accept a single well-formed marker; malformed/multiple markers are ambiguous."""
    found = []
    for embed in getattr(message, "embeds", ()) or ():
        footer = getattr(embed, "footer", None)
        text = C._BIDI_CLEAN_RX.sub("", str(getattr(footer, "text", "") or ""))
        found.extend(line for line in text.splitlines() if line.startswith(_PANEL_MARKER_PREFIX))
    if not found:
        return None
    if len(found) != 1 or not re.fullmatch(r"CB-PANEL:v1:[a-z][a-z0-9_]{0,63}", found[0]):
        return ""
    return found[0][len(_PANEL_MARKER_PREFIX):]


def _panel_message_attempt_marker(message):
    found = []
    for embed in getattr(message, "embeds", ()) or ():
        footer = getattr(embed, "footer", None)
        text = C._BIDI_CLEAN_RX.sub("", str(getattr(footer, "text", "") or ""))
        found.extend(line for line in text.splitlines() if line.startswith(_PANEL_ATTEMPT_PREFIX))
    if len(found) != 1 or not re.fullmatch(r"CB-PANEL-ATTEMPT:v1:[0-9a-f]{32}", found[0]):
        return None
    return found[0][len(_PANEL_ATTEMPT_PREFIX):]


_PANEL_UPSERT_LOCKS: dict[int, asyncio.Lock] = {}
_PANEL_RECONCILE_HISTORY_LIMIT = 100


def _panel_history_identity_match(message, key: str, signatures: dict) -> bool:
    """هوية محدّدة بالـcustom_id والعنوان، مع رفض أي بصمة مشتركة بين لوحتين."""
    expected = signatures.get(key)
    if not expected:
        return False
    expected_ids, expected_title = expected
    expected_ids = {str(value) for value in expected_ids}
    expected_title = C._BIDI_CLEAN_RX.sub("", str(expected_title or "")).strip().casefold()
    identities = []
    for other_key, (other_ids, other_title) in signatures.items():
        other_ids = {str(value) for value in other_ids}
        other_title = C._BIDI_CLEAN_RX.sub("", str(other_title or "")).strip().casefold()
        if other_ids == expected_ids and other_title == expected_title:
            identities.append(other_key)
    if identities != [key]:
        return False

    actual_ids = {
        str(child.custom_id)
        for row in (getattr(message, "components", ()) or ())
        for child in (getattr(row, "children", ()) or ())
        if getattr(child, "custom_id", None)
    }
    actual_titles = {
        C._BIDI_CLEAN_RX.sub("", str(getattr(embed, "title", "") or "")).strip().casefold()
        for embed in (getattr(message, "embeds", ()) or ())
    }
    if expected_ids:
        return actual_ids == expected_ids and (not expected_title or expected_title in actual_titles)
    return bool(expected_title and expected_title in actual_titles)


async def _find_panel_history_matches(guild, channel, key, meta) -> tuple[list, list]:
    """يعثر على اللوحة المملوكة للبوت فقط؛ فشل قراءة السجل يمنع نشر نسخة عمياء."""
    own_id = getattr(getattr(bot, "user", None), "id", None)
    if own_id is None:
        raise RuntimeError("تعذّر التحقق من هوية البوت قبل فحص اللوحات غير المسجّلة")
    try:
        signatures = _panel_audit_signatures(guild)
        exact, identified = [], []
        img_sha = meta.get("img_sha", "")
        image_name = meta.get("image_name") if img_sha else None
        inspected = 0
        async for message in channel.history(limit=_PANEL_RECONCILE_HISTORY_LIMIT + 1):
            inspected += 1
            if inspected > _PANEL_RECONCILE_HISTORY_LIMIT:
                raise RuntimeError("السجل أطول من حد الفحص؛ لا يمكن الجزم بغياب نسخة قديمة")
            if getattr(getattr(message, "author", None), "id", None) != own_id:
                continue
            if _message_matches_panel(
                message, meta.get("content"), meta.get("embed"), image_name, meta.get("view")
            ):
                exact.append(message)
            elif _panel_history_identity_match(message, key, signatures):
                identified.append(message)
    except Exception as ex:
        raise RuntimeError(
            f"تعذّر فحص آخر {_PANEL_RECONCILE_HISTORY_LIMIT} رسالة في القناة؛ "
            f"لم تُنشر نسخة لتجنّب التكرار: {ex}"
        ) from ex
    return exact, identified


async def upsert_panel(guild, channel, key, sender, extra_titles=None, extra_files=None,
                       *, skip_if_unchanged: bool = True, allow_create: bool = False) -> int:
    # أقفال العملية الواحدة فقط؛ لا تُغني عن منع تشغيل أكثر من نسخة من البوت.
    lock = _PANEL_UPSERT_LOCKS.setdefault(guild.id, asyncio.Lock())
    async with lock:
        return await _upsert_panel_locked(
            guild, channel, key, sender, extra_titles, extra_files,
            skip_if_unchanged=skip_if_unchanged, allow_create=allow_create)


async def _publish_panel(guild, channel, key, sender):
    """إصلاح setup يحدّث المسجل فقط؛ النشر الجديد يحتاج مسارًا منفصلًا."""
    return await upsert_panel(guild, channel, key, sender, allow_create=False)


async def _upsert_panel_locked(guild, channel, key, sender, extra_titles=None, extra_files=None,
                               *, skip_if_unchanged: bool = True, allow_create: bool = False) -> int:
    """
    يحتفظ باللوحة المطابقة، ويعدّل المتغيّرة في مكانها دون حذف النسخ المكتشفة.
    أخطاء الجلب لا تؤدي إلى نشر نسخة عمياء، ورسائل الأعضاء لا تُعدّل أو تُحذف.
    """
    sender._last_changed = False
    sender._cleanup_errors = []
    sender._upsert_errors = []
    if channel is None or getattr(channel, "archived", False):
        raise RuntimeError("القناة غير متاحة أو مؤرشفة؛ تعذّر تحديث اللوحة")
    meta = getattr(sender, "_meta", {}) or {}
    fp = meta.get("fingerprint", "")
    img_sha = meta.get("img_sha", "")

    cfg = get_cfg(guild.id)
    panels = cfg.setdefault("panels", {})
    entry = panels.get(key)
    tracked_msg = None
    duplicates_cleaned = 0
    if entry and isinstance(entry, dict) and entry.get("msg"):
        if entry.get("ch") and entry["ch"] != channel.id:
            channel = _recorded_panel_channel(guild, channel, entry["ch"])
            if channel is None:
                raise RuntimeError(f"قناة اللوحة المسجّلة {key} غير متاحة؛ لم يُنشر بديل")
        try:
            channel = await _verify_active_panel_thread(guild, channel)
            candidate = await channel.fetch_message(entry["msg"])
        except discord.NotFound:
            candidate = None
        except Exception as ex:
            raise RuntimeError(
                f"تعذّر جلب اللوحة المسجّلة {key}؛ لم يُنشر بديل لتجنّب التكرار: {ex}"
            ) from ex

        if candidate is not None:
            own_id = getattr(getattr(bot, "user", None), "id", None)
            candidate_author_id = getattr(getattr(candidate, "author", None), "id", None)
            if own_id is None:
                raise RuntimeError(f"تعذّر التحقق من مالك اللوحة المسجّلة {key}")
            if candidate_author_id == own_id:
                tracked_msg = candidate
            else:
                # قد يكون معرّف الإعداد تالفًا؛ اترك رسالة العضو كما هي واطلب مراجعة.
                log.warning("معرّف اللوحة %s يشير إلى رسالة ليست للبوت؛ تُركت دون تعديل", key)

    if tracked_msg is None:
        # سجل تالف أو مفقود لا يُستبدل ولا يُعتمد بالتخمين، حتى أثناء /setup.
        if entry and isinstance(entry, dict) and entry.get("msg"):
            raise RuntimeError(f"مرجع اللوحة {key} غير متاح أو ليس للبوت؛ يحتاج مراجعة إدارية")
        if not allow_create:
            raise RuntimeError(f"اللوحة {key} غير مسجّلة؛ لم تُنشر أو تُعتمد نسخة")
        exact_matches, identity_matches = await _find_panel_history_matches(guild, channel, key, meta)
        if exact_matches or identity_matches:
            raise RuntimeError(f"وجدت لوحة محتملة للمفتاح {key}؛ يلزم اعتماد إداري قبل النشر")

    if tracked_msg is not None:
        expected_image = meta.get("image_name") if img_sha else None
        image_is_present = (
            not expected_image
            or any(
                getattr(attachment, "filename", "") == f"{expected_image}.gif"
                for attachment in getattr(tracked_msg, "attachments", ())
            )
        )
        content_matches = _message_matches_panel(
            tracked_msg, meta.get("content"), meta.get("embed"),
            expected_image, meta.get("view"),
        )
        image_is_current = image_is_present and (
            not expected_image or entry.get("img_sha", "") == img_sha
        )
        if skip_if_unchanged and fp and image_is_current and content_matches:
            # نقارن الرسالة الفعلية؛ بصمة الإعداد وحدها لا تكفي إذا عُدّلت الرسالة يدويًا.
            if entry.get("hash") != fp or entry.get("img_sha", "") != img_sha:
                panels[key] = {
                    "ch": channel.id, "msg": tracked_msg.id,
                    "hash": fp, "img_sha": img_sha,
                }
                save_cfg(guild.id, cfg)
            return duplicates_cleaned

        # التعديل في مكان الرسالة يحافظ على التثبيت والمعرّف ولا ينشئ نسخة ثانية.
        updated = await sender(tracked_msg)
        if updated is None:
            detail = " | ".join(sender._upsert_errors[-4:]) or "تعذّر تعديل الرسالة"
            raise RuntimeError(f"فشل تعديل اللوحة {key}; أُبقيت القديمة: {detail}")
        sender._last_changed = True
        panels[key] = {
            "ch": channel.id, "msg": tracked_msg.id,
            "hash": fp, "img_sha": img_sha,
        }
        save_cfg(guild.id, cfg)
        # لا نحذف نسخًا مكتشفة بالتخمين قبل اختبار وموافقة صريحة.
        return duplicates_cleaned

    # لوحة غير موجودة، أو أن الإعداد كان يشير إلى رسالة عضو؛ أنشئ/اعتمد لوحة البوت فقط.
    replacement = await sender(None)
    if replacement is None:
        detail = " | ".join(sender._upsert_errors[-4:]) or "لم تُرجع واجهة Discord رسالة"
        raise RuntimeError(f"فشل نشر اللوحة {key}: {detail}")
    sender._last_changed = True
    panels[key] = {
        "ch": channel.id, "msg": replacement.id,
        "hash": fp, "img_sha": img_sha,
    }
    save_cfg(guild.id, cfg)
    return duplicates_cleaned


async def _panel_sender(channel, embed, view, content=None, image_name=None, *, panel_key=None,
                        attempt_marker=None):
    """يحدّث رسالة البوت في مكانها، أو ينشئ لوحة عندما لا توجد رسالة مسجّلة."""
    if embed is not None:
        C.bidi_fix_embed(embed)
        if panel_key:
            _apply_panel_marker(embed, panel_key, attempt_marker)
        elif attempt_marker is not None:
            raise ValueError("Publication marker requires panel identity")
    elif attempt_marker is not None:
        raise ValueError("Publication marker requires an embed")
    if content:
        content = C.bidi_fix(content)
    _format_outgoing_view(view)
    img_path = asset_path(image_name) if image_name else None
    img_sha = await asyncio.to_thread(_asset_file_sha1, img_path)
    if img_path and embed is not None:
        embed.set_image(url=f"attachment://{image_name}.gif")

    def _make_file():
        return discord.File(img_path, filename=f"{image_name}.gif") if img_path else None

    async def sender(existing=None):
        try:
            if existing is not None:
                file = _make_file()
                try:
                    return await existing.edit(content=content, embed=embed, view=view,
                                               attachments=[file] if file else [],
                                               allowed_mentions=discord.AllowedMentions.none())
                finally:
                    if file is not None:
                        file.close()
            return await channel.send(content=content, embed=embed, view=view,
                                      file=_make_file(), allowed_mentions=discord.AllowedMentions.none())
        except Exception as ex:
            sender._upsert_errors.append(f"تعذّر تحديث اللوحة: {ex}")
            return None

    titles = []
    if embed and embed.title:
        titles.append(embed.title)
    files = [f"{image_name}.gif"] if image_name else []
    sender._meta = {
        "titles": titles,
        "files": files,
        "fingerprint": _panel_fingerprint(content, embed, view, img_sha),
        "img_sha": img_sha,
        "content": content,
        "embed": embed,
        "image_name": image_name,
        "view": view,
        "component_ids": _panel_view_custom_ids(view),
    }
    sender._last_changed = False
    sender._upsert_errors = []
    return sender


async def _clean_pin_system_msgs(channel, limit: int = 30) -> int:
    """يحذف إشعارات التثبيت فقط عندما يُعتمد التنظيف القديم بعد تجربة مستقلة."""
    if not _LEGACY_MESSAGE_CLEANUP_ENABLED or channel is None:
        return 0
    removed = 0
    try:
        async for m in channel.history(limit=limit):
            if m.type == discord.MessageType.pins_add:
                try:
                    await m.delete()
                    removed += 1
                except Exception:
                    pass
    except Exception:
        pass
    return removed


async def _pin_panel(channel, key: str, errors: list[str] | None = None) -> bool:
    """يثبّت لوحة البوت فقط، ويبلّغ عن الفشل بدل إخفائه عند طلب ذلك."""
    if channel is None:
        if errors is not None:
            errors.append(f"تعذّر تثبيت اللوحة {key}: القناة غير موجودة")
        return False
    try:
        panel = get_cfg(channel.guild.id).get("panels", {}).get(key)
        if not panel:
            if errors is not None:
                errors.append(f"تعذّر تثبيت اللوحة {key}: لا يوجد معرّف محفوظ")
            return False
        channel = _recorded_panel_channel(channel.guild, channel, panel.get("ch"))
        if channel is None:
            if errors is not None:
                errors.append(f"تعذّر تثبيت اللوحة {key}: القناة المسجّلة غير متاحة")
            return False
        channel = await _verify_active_panel_thread(channel.guild, channel)
        message = await channel.fetch_message(panel["msg"])
        own_id = getattr(getattr(bot, "user", None), "id", None)
        if own_id is None or getattr(getattr(message, "author", None), "id", None) != own_id:
            if errors is not None:
                errors.append(f"تعذّر تثبيت اللوحة {key}: الرسالة المسجّلة ليست للبوت")
            return False
        if not message.pinned:
            await message.pin(reason="تثبيت اللوحة الأساسية")
            await asyncio.sleep(0.4)
        await _clean_pin_system_msgs(channel, limit=12)
        return True
    except Exception as ex:
        log.warning("تعذّر تثبيت اللوحة %s في %s: %s", key, getattr(channel, "id", "?"), ex)
        if errors is not None:
            errors.append(f"تعذّر تثبيت اللوحة {key}: {ex}")
        return False


async def harden_guild(guild: discord.Guild, errors: list):
    """🔒 تقوية أمنية شاملة (Zero-Betrayal):
    1) @everyone الحد الأدنى الآمن.
    2) تحصين رتب الإدارة تحت المؤسس ضد الغدر والخيانة (نزع manage_guild/manage_roles/manage_channels/mention_everyone).
    3) رتب الأعضاء حسب سلّم المستويات والباقي صفر صلاحيات.
    4) إعدادات أمان السيرفر + 2FA."""
    # 1) صلاحيات @everyone = الحد الأدنى الآمن فقط
    try:
        perms = discord.Permissions(**{k: True for k in C.EVERYONE_SAFE_PERMS})
        if guild.default_role.permissions != perms:
            await guild.default_role.edit(permissions=perms,
                                          reason="harden: @everyone safe perms")
    except Exception as e:
        errors.append(f"🔒 @everyone: {e}")
    # 2) رتب الإدارة + رتب الأعضاء
    staff_def_map = {nm: pkeys for nm, _, _, pkeys in C.STAFF_ROLE_DEFS}
    trusted_staff_names = {
        role.id: name for name, _level, role in _trusted_staff_roles(guild)
    }
    level_perms_norm = {C.normalize_discord_name(k): v for k, v in C.LEVEL_ROLE_PERMS.items()}
    me_top = guild.me.top_role if guild.me else None
    for r in list(guild.roles):
        if r.is_default() or r.managed:
            continue
        norm_r = C.normalize_discord_name(r.name)
        trusted_staff_name = trusted_staff_names.get(r.id)
        if trusted_staff_name:
            # الأسماء المقلّدة لا تُعامل كرتب إدارة ولا تُعفى من تحصين الصلاحيات.
            pkeys = staff_def_map.get(trusted_staff_name)
            is_founder = trusted_staff_name == C.FOUNDER_ROLE
            if me_top and r < me_top:
                edits = {}
                if r.mentionable and r.name not in C.MENTIONABLE_ROLES:
                    edits["mentionable"] = False
                if pkeys is not None and not is_founder:
                    want_staff = discord.Permissions(**{k: True for k in pkeys})
                    if r.permissions.value != want_staff.value:
                        edits["permissions"] = want_staff
                if edits:
                    try:
                        await r.edit(**edits, reason="harden: zero-betrayal staff perms & anti-mass-ping")
                    except Exception:
                        pass
            continue
        keys = C.LEVEL_ROLE_PERMS.get(r.name) or level_perms_norm.get(norm_r)
        if keys:
            want = discord.Permissions(**{k: True for k in keys})
        else:
            want = discord.Permissions.none()
        if me_top and r >= me_top:
            continue
        try:
            edits = {}
            if r.permissions.value != want.value:
                edits["permissions"] = want
            # منع Mass-Ping من أي رتبة عادية (إلا لو كانت في MENTIONABLE_ROLES)
            if r.mentionable and r.name not in C.MENTIONABLE_ROLES:
                edits["mentionable"] = False
            if edits:
                await r.edit(**edits, reason="harden: level ladder / zero perms / anti-mass-ping")
        except Exception:
            pass
    # 3) إعدادات أمان السيرفر: تحقق أقوى + فلتر محتوى
    # ملاحظة: mfa_level (إلزام 2FA) يرفضه Discord API للبوتات دائمًا (403 Missing Access) — يُفعّل من مالك السيرفر يدويًا
    try:
        vmap = {"none": discord.VerificationLevel.none,
                "low": discord.VerificationLevel.low,
                "medium": discord.VerificationLevel.medium,
                "high": discord.VerificationLevel.high,
                "highest": discord.VerificationLevel.highest}
        want_ver = vmap.get(C.VERIFY_LEVEL, discord.VerificationLevel.medium)
        fmap = {"disabled": discord.ContentFilter.disabled,
                "no_role": discord.ContentFilter.no_role,
                "all_members": discord.ContentFilter.all_members}
        want_flt = fmap.get(C.CONTENT_FILTER, discord.ContentFilter.all_members)
        g_edits = {}
        if guild.verification_level != want_ver:
            g_edits["verification_level"] = want_ver
        if guild.explicit_content_filter != want_flt:
            g_edits["explicit_content_filter"] = want_flt
        if g_edits:
            await guild.edit(**g_edits, reason="harden: server safety")
    except Exception as e:
        errors.append(f"🔒 server safety: {e}")


async def run_setup(guild: discord.Guild, progress=None):
    """يبني السيرفر بالكامل — يرجع (created_roles, errors)."""
    errors = []
    created = 0
    me = guild.me
    if not me.guild_permissions.administrator:
        return 0, ["❌ محتاج صلاحية **Administrator** — أعد دعوة البوت بصلاحية كاملة."], {
        "roles_created": 0, "categories": 0, "channels": 0,
        "trap": "❌", "verify": "❌", "roles_panel": "❌"}

    # ── 0.5) ترقية أسماء الرتب والتصنيفات القديمة تلقائيًا بدون تكرار ──
    for old_nm, new_nm in C.LEGACY_ROLE_RENAMES.items():
        if get_role(guild, new_nm) is None:
            old_r = get_role(guild, old_nm)
            if old_r is not None and old_r < me.top_role:
                try:
                    await old_r.edit(name=new_nm, reason="/setup — ترقية اسم الرتبة")
                except Exception:
                    pass
    for old_cat_nm, new_cat_nm in C.LEGACY_CATEGORY_RENAMES.items():
        if new_cat_nm == C.CAT_STREAMS:
            continue  # لا ننشئ تصنيفًا عامًا؛ الأقسام الجديدة تُنشأ لكل صانع.
        if find_category(guild, new_cat_nm) is None:
            old_c = find_category(guild, old_cat_nm)
            if old_c is not None:
                try:
                    await old_c.edit(name=new_cat_nm, reason="/setup — ترقية اسم القسم")
                except Exception as ex:
                    errors.append(f"قسم قديم {old_cat_nm}: {ex}")

    # توحيد أسماء القنوات القديمة؛ أسماء المنصات الثابتة المتقاعدة تُحذف لاحقًا ولا تُعاد وجهةً للنشر.
    for old_ch_name, canonical_name in C.LEGACY_CHANNEL_RENAMES.items():
        if canonical_name in C.LEGACY_STREAM_PLATFORM_CHANNELS:
            continue
        if find_text_channel(guild, canonical_name) is not None:
            continue
        old_ch = find_text_channel(guild, old_ch_name)
        if old_ch is not None:
            try:
                await old_ch.edit(name=canonical_name, reason="/setup — ترقية اسم روم قديم")
            except Exception as ex:
                errors.append(f"روم قديم {old_ch_name}: {ex}")

    # ── 1) الرتب (mentionable=False على الكل بما فيها الإدارة لمنع الإزعاج والـ Mass-Ping) ──
    for name, color, hoist, keys in C.STAFF_ROLE_DEFS:
        perms = discord.Permissions(**{k: True for k in keys})
        trusted_before = _trusted_staff_role(guild, name)
        r = await _ensure_staff_role(guild, name, color, hoist, perms, errors)
        if trusted_before is None and r:
            created += 1
    for auth_error in await _reconcile_untrusted_staff_access(guild):
        errors.append(f"صلاحيات رتب الإدارة: {auth_error}")
    for name, color, hoist in C.SPECIAL_ROLE_DEFS:
        before = get_role(guild, name)
        r = await _ensure_role(guild, name, color, hoist, None, errors,
                               mentionable=(name in C.MENTIONABLE_ROLES))
        if before is None and r:
            created += 1
    for e, cn in C.ARAB_NATIONS + C.FOREIGN_NATIONS:
        nm = C.nation_role_name(e, cn)
        before = get_role(guild, nm)
        r = await _ensure_role(guild, nm, None, False, None, errors, mentionable=False)
        if before is None and r:
            created += 1
    # (INTERNATIONAL_ROLE مُنشأة بالفعل ضمن SPECIAL_ROLE_DEFS — بدون تكرار)
    # لا ننشئ رتب أسماء الألعاب الـ 10 — نكتفي برتبة 🎮 جيمر فقط لمنع الفوضى في الرتب

    # ── 2) ترتيب الهرم + التقوية الأمنية + توزيع رتبة المؤسس والبوتات تلقائيًا ──
    await edit_role_positions(guild, errors)
    await harden_guild(guild, errors)
    founder_r = _trusted_staff_role(guild, C.FOUNDER_ROLE)
    if founder_r and founder_r < me.top_role:
        owner_targets = set(C.OWNER_IDS)
        if guild.owner_id:
            owner_targets.add(guild.owner_id)
        for oid in owner_targets:
            om = guild.get_member(oid)
            if om and founder_r not in om.roles:
                try:
                    await om.add_roles(founder_r, reason="/setup — تعيين رتبة المؤسس للمالك")
                except Exception:
                    pass
    pro_bot_r = get_role(guild, C.PRO_BOT_ROLE)
    if pro_bot_r and pro_bot_r < me.top_role and pro_bot_r not in me.roles:
        try:
            await me.add_roles(pro_bot_r, reason="/setup — رتبة نظام الكلان البارزة على اليمين")
        except Exception:
            pass
    bots_r = get_role(guild, C.BOTS_ROLE)
    if bots_r and bots_r < me.top_role:
        for bm in guild.members:
            if bm.bot and bm.id != me.id and bots_r not in bm.roles:
                try:
                    await bm.add_roles(bots_r, reason="/setup — رتبة البوتات التلقائية")
                except Exception:
                    pass

    # ── 3) الأقسام الثابتة؛ أقسام الصنّاع تُنشأ منفصلة عند المزامنة ──
    # البوابة ← الأخبار ← أقسام الصنّاع ← الساحة العامة ← الألعاب والصوت ← السوق والدعم ← العمليات
    cats = {}
    cat_defs = _setup_category_overwrites(guild)
    sows = staff_ows(guild)
    psows = panel_staff_ows(guild)
    for name, ows in cat_defs.items():
        cats[name] = await ensure_category(guild, name, ows, errors)


    # ── 4) البوابة: قوانين ← تفعيل ← ترحيب ← رتب ← **المصيدة آخر روم** ──
    # 🔒 الغريب قبل التفعيل يرى القوانين + التفعيل فقط! الترحيب والرتب والمصيدة مخفية عنه تمامًا حتى يتفعّل.
    gw = cats[C.CAT_GATEWAY]
    rules_ch = await ensure_text(guild, gw, C.CH_RULES, errors,
                                 overwrites=gateway_unverified_ows(guild, hide_for_verified=False))
    verify_ch = await ensure_text(guild, gw, C.CH_VERIFY, errors,
                                  overwrites=gateway_unverified_ows(guild, hide_for_verified=True))
    welcome_ch = await ensure_text(guild, gw, C.CH_WELCOME, errors,
                                   overwrites={**verified_ows(guild, send=False), **psows})
    roles_ch = await ensure_text(guild, gw, C.CH_ROLES, errors,
                                 overwrites={**verified_ows(guild, send=False), **psows})
    trap = await ensure_text(guild, gw, C.CH_TRAP, errors, overwrites=trap_ows(guild))
    # ⚠️ حرج: المصيدة مخفية عن الغرباء ومفتوحة الإرسال للموثّقين فقط (لاصطياد الحسابات المخترقة)
    if trap:
        try:
            await trap.edit(overwrites=trap_ows(guild),
                            reason="trap channel: verified-only honeypot")
        except Exception:
            pass
        try:   # المصيدة آخر روم في البوابة
            gw_chs = gw.channels
            if gw_chs and gw_chs[-1].id != trap.id:
                await trap.edit(position=max(c.position for c in gw_chs) + 1,
                                reason="/setup — trap at end of gateway")
        except Exception:
            pass
        # كارت التحذير الثابت جوه المصيدة (بصورة warning.gif)
        try:
            await _publish_panel(guild, trap, "trap_warn",
                               await _panel_sender(trap, C.trap_warning_embed(),
                                                   None, image_name="warning", panel_key="trap_warn"))
        except Exception as e:
            errors.append(f"تحذير المصيدة: {e}")
        # التحذير مثبت فوق — مطابق للنص في topic الروم
        await _pin_panel(trap, "trap_warn", errors=errors)

    # ترتيب البوابة بدقة: القوانين ← التفعيل ← الترحيب ← الرتب ← المصيدة (آخر روم)
    await _order_channels([rules_ch, verify_ch, welcome_ch, roles_ch, trap])

    # ── 5) الأخبار والإنجازات ──
    news = cats[C.CAT_NEWS]
    n_ann = await ensure_text(guild, news, C.CH_ANNOUNCE, errors,
                              overwrites={**verified_ows(guild, send=False), **psows})
    n_lvl = await ensure_text(guild, news, C.CH_LEVELUP, errors,
                              overwrites={**verified_ows(guild, send=False), **psows})
    await _order_channels([n_ann, n_lvl])

    # ── 5.5) قنوات المنصات تُنشأ ديناميكيًا لكل حساب مرتبط عبر مزامنة الصنّاع أسفل /setup. ──

    # ── 6) الساحة العامة (الشات العام ← روم الأوامر ← بوابة الدعوات ← عرف نفسك ← صور وفيديو ← الاقتراحات ← شات الكلان السري) ──
    gen = cats[C.CAT_GENERAL]
    ch_chat = await ensure_text(guild, gen, C.CH_CHAT, errors)
    ch_cmds = await ensure_text(guild, gen, C.CH_COMMANDS, errors)
    ch_inv = await ensure_text(guild, gen, C.CH_INVITES, errors,
                               overwrites={**verified_ows(guild, send=False), **psows})
    ch_intro = await ensure_text(guild, gen, C.CH_INTRO, errors)
    ch_media = await ensure_text(guild, gen, C.CH_MEDIA, errors, overwrites=media_ows(guild))
    ch_sugg = await ensure_text(guild, gen, C.CH_SUGGESTIONS, errors)
    ch_clan = await ensure_text(guild, gen, C.CH_CLAN_CHAT, errors, overwrites=clan_chat_ows(guild))
    await _order_channels([ch_chat, ch_cmds, ch_inv, ch_intro, ch_media, ch_sugg, ch_clan])

    # ── 8) الصوت الموحّد داخل قسم «الألعاب والصوت» (بدون أي تكرار لـ Temp Voice أو Smart Rooms) ──
    vcat = cats[C.CAT_GAMING]
    v_ows = {**verified_ows(guild, send=False), **sows}
    v_main = await ensure_voice(guild, vcat, C.CH_VOICE_MAIN, errors, v_ows)
    afk_v = await ensure_voice(guild, vcat, C.CH_AFK, errors, afk_voice_ows(guild))
    # روم الإحصائيات — بيتحدّث لوحده (المهمة stats_task بتلاقيه بالـ ID)
    stats_v = None
    try:
        for v in guild.voice_channels:
            if v.name.startswith("👥・الأعضاء") or v.name == C.CH_STATS:
                stats_v = v
                break
        stats_ows = {**verified_ows(guild, send=False, connect=False), **psows}
        if stats_v is None:
            stats_v = await guild.create_voice_channel(
                C.CH_STATS, category=vcat,
                overwrites=stats_ows,
                reason="/setup — stats channel")
        else:
            await stats_v.edit(
                category=vcat,
                overwrites=stats_ows,
                reason="/setup — stats overwrites")
        if stats_v:
            cfg_update(guild.id, lambda d: d.__setitem__("stats_channel_id",
                                                         stats_v.id))
    except Exception:
        pass
    try:
        if afk_v and guild.afk_channel != afk_v:
            await guild.edit(afk_channel=afk_v, afk_timeout=900,
                             reason="/setup — ربط AFK (15 دقيقة)")
    except Exception as e:
        errors.append(f"ربط AFK: {e}")

    # ── 9) السوق والدعم (الدعم والتذاكر ← السوق) ──
    shop_cat = cats[C.CAT_SHOP]
    tickets_ch = await ensure_text(guild, shop_cat, C.CH_TICKETS, errors,
                                   overwrites={**verified_ows(guild, send=False), **psows})
    shop_ch = await ensure_text(guild, shop_cat, C.CH_SHOP, errors,
                                overwrites={**verified_ows(guild, send=False), **psows})
    await _order_channels([tickets_ch, shop_ch])

    # ── 10) غرفة العمليات (بها لوحة إدارة الرومات الذكية للمشرف فما فوق) ──
    ops = cats[C.CAT_OPS]
    log_ows = audit_log_ows(guild)
    ops_all_ows = {guild.default_role: ov(view_channel=False), **sows}
    ops_mod_ows = {guild.default_role: ov(view_channel=False), **staff_ows(guild, min_level=3)}
    op_chat = await ensure_text(guild, ops, C.CH_ADMIN, errors, overwrites=ops_all_ows)
    admin_rooms_ch = await ensure_text(
        guild, ops, C.CH_ADMIN_ROOMS, errors,
        overwrites=ops_mod_ows)
    op_plog = await ensure_text(guild, ops, C.CH_PUNISH_LOG, errors, overwrites=log_ows)
    op_slog = await ensure_text(guild, ops, C.CH_SERVER_LOG, errors, overwrites=log_ows)
    op_voice = await ensure_voice(guild, ops, C.CH_ADMIN_VOICE, errors, overwrites=ops_all_ows)
    deleted_stream_channels = await _delete_legacy_stream_platform_channels(
        guild, errors,
    )
    await _order_channels([op_chat, admin_rooms_ch, op_plog, op_slog, op_voice])
    if admin_rooms_ch is not None:
        try:
            await _publish_panel(
                guild, admin_rooms_ch, "admin_rooms",
                await _panel_sender(admin_rooms_ch, admin_rooms_panel_embed(),
                                    AdminRoomManagerView(), panel_key="admin_rooms"))
        except Exception as e:
            errors.append(f"لوحة إدارة الرومات: {e}")

    # ── 10.5) AutoMod أصلي — طبقة تحمي السيرفر حتى لو البوت وقع مؤقتًا ──
    try:
        existing_rules = {r.name for r in await guild.fetch_automod_rules()}
        staff_ids = [role.id for _name, _level, role in _trusted_staff_roles(guild)]
        upper_staff_ids = [
            role.id for _name, level, role in _trusted_staff_roles(guild, min_level=4)
        ]
        if "🛡️・منشن فيضاني | Mention flood" not in existing_rules:
            await guild.create_automod_rule(
                name="🛡️・منشن فيضاني | Mention flood",
                event_type=discord.AutoModRuleEventType.message_send,
                trigger=discord.AutoModTrigger(
                    type=discord.AutoModRuleTriggerType.mention_spam,
                    mention_limit=C.SPAM_MENTION_MAX_ALLOWED),
                actions=[discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.block_message)],
                exempt_roles=staff_ids, enabled=True,
                reason="/setup — AutoMod backstop (max 3 mentions)")
        if "🔕・منع منشن الجميع | Block @everyone/@here" not in existing_rules:
            await guild.create_automod_rule(
                name="🔕・منع منشن الجميع | Block @everyone/@here",
                event_type=discord.AutoModRuleEventType.message_send,
                trigger=discord.AutoModTrigger(
                    type=discord.AutoModRuleTriggerType.keyword,
                    keyword_filter=["*@everyone*", "*@here*"]),
                actions=[discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.block_message)],
                exempt_roles=upper_staff_ids, enabled=True,
                reason="/setup — AutoMod block @everyone/@here for non-upper-staff")
        if "🚫・بذاءة | Slurs backstop" not in existing_rules:
            await guild.create_automod_rule(
                name="🚫・بذاءة | Slurs backstop",
                event_type=discord.AutoModRuleEventType.message_send,
                trigger=discord.AutoModTrigger(
                    type=discord.AutoModRuleTriggerType.keyword_preset,
                    presets=discord.AutoModPresets(profanity=True, slurs=True)),
                actions=[discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.block_message)],
                enabled=True, reason="/setup — AutoMod backstop")
        if "🛡️・منع الروابط الاحتيالية والدعوات | Anti-Scam & Invites" not in existing_rules:
            await guild.create_automod_rule(
                name="🛡️・منع الروابط الاحتيالية والدعوات | Anti-Scam & Invites",
                event_type=discord.AutoModRuleEventType.message_send,
                trigger=discord.AutoModTrigger(
                    type=discord.AutoModRuleTriggerType.keyword,
                    keyword_filter=[
                        "*discord.gg/*", "*discordapp.com/invite/*", "*dsc.gg/*",
                        "*dlscord*", "*discorcl*", "*grabify.link*", "*iplogger.*",
                        "*free-nitro*", "*discordgift*",
                    ]),
                actions=[discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.block_message)],
                exempt_roles=staff_ids, enabled=True,
                reason="/setup — AutoMod scam & external invite backstop")
    except Exception as ex:
        errors.append(f"AutoMod: {ex}")

    # ── 11) ساحة الألعاب: روومات عند الطلب + قنوات ثابتة (شات + أخبار الألعاب + لقطات) بدون بحث عن فريق ──
    game_play_ch = None
    if C.GAME_SECTIONS_SEPARATE:
        try:
            await _ensure_free_games_channel(guild)
        except Exception as ex:
            errors.append(f"قناة الألعاب المجانية: {ex}")
        for e, gn in C.GAMES:
            nm = f"{e} {gn}"
            gcat = await ensure_category(guild, nm, {**verified_ows(guild), **sows}, errors)
            if gcat:
                await ensure_text(guild, gcat, C.GCH_CHAT, errors)
                await ensure_text(guild, gcat, C.GCH_CLIPS, errors, overwrites=media_ows(guild))
    else:
        gcat = cats[C.CAT_GAMING]
        game_play_ch = await ensure_text(
            guild, gcat, C.CH_GAME_PLAY, errors,
            overwrites={**verified_ows(guild, send=False), **psows})
        g_join = await ensure_voice(
            guild, gcat, C.CH_GAME_JOIN, errors,
            overwrites={**verified_ows(guild, send=False), **sows})
        g_chat = await ensure_text(guild, gcat, C.GAM_CHAT, errors)
        g_news = await ensure_text(
            guild, gcat, C.GAM_NEWS, errors,
            overwrites={**verified_ows(guild, send=False), **psows})
        try:
            g_free_games = await _ensure_free_games_channel(guild)
        except Exception as ex:
            errors.append(f"قناة الألعاب المجانية: {ex}")
            g_free_games = None
        g_clips = await ensure_text(guild, gcat, C.GAM_CLIPS, errors, overwrites=media_ows(guild))
        await _order_channels([game_play_ch, g_chat, g_news, g_free_games, g_clips, g_join, v_main, afk_v, stats_v])
    if game_play_ch is not None:
        try:
            await _publish_panel(
                guild, game_play_ch, "game_hub",
                await _panel_sender(game_play_ch, game_hub_panel_embed(),
                                    GameHubPanelView(), image_name="gaming", panel_key="game_hub"))
        except Exception as e:
            errors.append(f"لوحة روومات الألعاب: {e}")

    # ── 12) تحديث اللوحات المسجّلة فقط، كل لوحة مستقلة عن إخفاق الأخرى ──
    for panel_ch, key, factory, view_factory, image_name in (
        (verify_ch, "gate", C.gate_embed, GateView, "verify"),
        (rules_ch, "rules", C.rules_embed, None, "rules"),
        (tickets_ch, "tickets", ticket_panel_embed, TicketPanelView, "tickets"),
        (shop_ch, "shop", shop_panel_embed, ShopPanelView, "shop"),
        (ch_inv, "invites_hub", invite_hub_panel_embed, InviteHubView, "invites"),
    ):
        if panel_ch is None:
            continue
        try:
            sender = await _panel_sender(panel_ch, factory(), view_factory() if view_factory else None,
                                         image_name=image_name, panel_key=key)
            await _publish_panel(guild, panel_ch, key, sender)
            if key == "rules":
                await _pin_panel(panel_ch, key, errors=errors)
        except Exception as ex:
            errors.append(f"لوحة {key}: {ex}")
    try:
        _, _, roles_errors = await _sync_roles_panels(guild, tracked_only=True)
        errors.extend(f"لوحات الرتب: {item}" for item in roles_errors)
    except Exception as ex:
        errors.append(f"لوحات الرتب: {ex}")

    # ── 13) بطاقة الترحيب — يحتفظ بالمطابقة ويستبدل النسخة المتغيرة دون تكرار ──
    try:
        if welcome_ch:
            w_embed = _welcome_static_panel_embed()
            await _publish_panel(guild, welcome_ch, "welcome_card",
                               await _panel_sender(welcome_ch, w_embed, None,
                                                   image_name="welcome", panel_key="welcome_card"))
    except Exception as ex:
        errors.append(f"بطاقة الترحيب: {ex}")
    # ── 13.5) اللوحات المثبّتة المخصّصة: روم الأوامر للأعضاء + الترقيات + غرفة العمليات للإدارة ──
    for g_ch_name, g_key, g_emb_fn, g_vw_fn in (
        (C.CH_COMMANDS, "commands_guide", _commands_guide_embed, MemberQuickGuideView),
        (C.CH_LEVELUP, "levelup_guide", _levelup_guide_embed, LevelUpQuickView),
        (C.CH_ADMIN, "staff_ops_guide", _staff_ops_guide_embed, StaffOpsGuideView),
    ):
        g_ch = find_text_channel(guild, g_ch_name)
        if g_ch is not None:
            try:
                await _publish_panel(guild, g_ch, g_key,
                                   await _panel_sender(g_ch, g_emb_fn(), g_vw_fn(), panel_key=g_key))
                await _pin_panel(g_ch, g_key, errors=errors)
            except Exception as ex:
                errors.append(f"دليل {g_key}: {ex}")

    try:
        _legacy_cleaned, legacy_errors = await _cleanup_legacy_bot_news_guides(guild)
        if legacy_errors:
            errors.extend(legacy_errors)
    except Exception as ex:
        errors.append(f"تنظيف أدلة الأخبار القديمة: {ex}")

    try:
        await F.deploy_all_sticky_guides(guild, force_replace=False)
        _, _, sticky_errors = await F.refresh_sticky_guides_diff(guild)
        if sticky_errors:
            errors.extend(f"الأشرطة الإرشادية: {item}" for item in sticky_errors)
    except Exception as ex:
        errors.append(f"الأشرطة الإرشادية: {ex}")

    streamers_synced, streamer_channel_count, streamer_errors = await _reconcile_streamer_hubs(guild)
    if streamer_errors:
        errors.extend(f"قنوات صنّاع المحتوى: {item}" for item in streamer_errors)

    # ترتيب أقسام الصنّاع المستقلة في موضعها بين الأخبار والساحة العامة.
    ordered_categories = []
    for category_name in C.MAIN_CATEGORIES:
        if category_name == C.CAT_STREAMS:
            ordered_categories.extend(_streamer_categories_for_guild(guild))
        elif cats.get(category_name) is not None:
            ordered_categories.append(cats[category_name])
    try:
        await _bulk_order_positions(
            guild, [ordered_categories], reason="/setup — ترتيب أقسام الصنّاع وبقية الأقسام",
        )
    except Exception as ex:
        errors.append(f"ترتيب الأقسام: {ex}")

    total_channels = len(guild.channels)
    return created, errors, {
        "roles_created": created,
        "categories": len(guild.categories),
        "channels": total_channels,
        "stream_channels_deleted": deleted_stream_channels,
        "streamers_synced": streamers_synced,
        "streamer_channels": streamer_channel_count,
        "trap": trap.mention if trap else "❌",
        "verify": verify_ch.mention if verify_ch else "❌",
        "roles_panel": roles_ch.mention if roles_ch else "❌",
    }


# ── /fixperms — إرجاع أي صلاحية اتلخبطت ──
async def run_fixperms(guild: discord.Guild):
    errors = []
    sows = staff_ows(guild)
    psows = panel_staff_ows(guild)
    ops_all_ows = {guild.default_role: ov(view_channel=False), **sows}
    ops_mod_ows = {guild.default_role: ov(view_channel=False), **staff_ows(guild, min_level=3)}
    cat_defs = _setup_category_overwrites(guild)
    # ترقية أسماء الأقسام القديمة في مكانها قبل تطبيق الصلاحيات (عربي+إنجليزي → إنجليزي فقط)
    for old_cat_nm, new_cat_nm in C.LEGACY_CATEGORY_RENAMES.items():
        if new_cat_nm == C.CAT_STREAMS:
            continue  # لا تُرقِّ التصنيف الأب القديم؛ لكل صانع تصنيف مستقل.
        old_cat = find_category(guild, old_cat_nm)
        if old_cat is not None and find_category(guild, new_cat_nm) is None:
            try:
                await old_cat.edit(name=new_cat_nm, reason="/fixperms — ترقية اسم القسم لإنجليزي فقط")
            except Exception:
                pass
    # خريطة تطبيع لترقية أي اسم قديم تلقائيًا أثناء /fixperms
    canonical_by_norm = {C.normalize_discord_name(k): k for k in C.CHANNEL_SPECS}
    canonical_by_norm[C.normalize_discord_name(C.CH_STATS)] = C.CH_STATS
    for old_nm, new_nm in C.LEGACY_CHANNEL_RENAMES.items():
        canonical_by_norm[C.normalize_discord_name(old_nm)] = new_nm
    fixed = 0
    for name, ows in cat_defs.items():
        cat = find_category(guild, name)
        if cat is None:
            errors.append(f"تصنيف ناقص: {name} — شغّل /setup")
            continue
        try:
            edits = {"overwrites": ows}
            if cat.name != name:
                edits["name"] = name
            await cat.edit(**edits, reason="/fixperms")
            fixed += 1
        except Exception as e:
            errors.append(f"{name}: {e}")
        # الرومات المتخصصة جوّه (نصية + صوتية)
        for ch in cat.channels:
            try:
                norm = C.normalize_discord_name(ch.name)
                spec_name = canonical_by_norm.get(norm, ch.name)
                rename_kw = {"name": spec_name} if (spec_name in C.CHANNEL_SPECS and ch.name != spec_name) else {}
                if spec_name == C.CH_TRAP:
                    await ch.edit(
                        **rename_kw,
                        overwrites=trap_ows(guild),
                        reason="/fixperms trap (verified-only honeypot)")
                    fixed += 1
                elif spec_name == C.CH_RULES and isinstance(ch, discord.TextChannel):
                    await ch.edit(**rename_kw, overwrites=gateway_unverified_ows(guild, hide_for_verified=False),
                                  reason="/fixperms rules (unverified+verified readonly)")
                    fixed += 1
                elif spec_name == C.CH_WELCOME and isinstance(ch, discord.TextChannel):
                    await ch.edit(**rename_kw, overwrites={**verified_ows(guild, send=False), **psows},
                                  reason="/fixperms welcome (verified-only readonly)")
                    fixed += 1
                elif spec_name == C.CH_ADMIN:
                    await ch.edit(**rename_kw, overwrites=ops_all_ows,
                                  reason="/fixperms ops chat")
                    fixed += 1
                elif spec_name == C.CH_ADMIN_ROOMS:
                    await ch.edit(**rename_kw, overwrites=ops_mod_ows,
                                  reason="/fixperms ops rooms (mod+)")
                    fixed += 1
                elif spec_name == C.CH_ADMIN_VOICE and isinstance(ch, discord.VoiceChannel):
                    await ch.edit(**rename_kw, overwrites=ops_all_ows,
                                  reason="/fixperms ops voice")
                    fixed += 1
                elif spec_name in (C.CH_PUNISH_LOG, C.CH_SERVER_LOG):
                    await ch.edit(**rename_kw, overwrites=audit_log_ows(guild),
                                  reason="/fixperms readonly audit log")
                    fixed += 1
                elif spec_name == C.CH_CLAN_CHAT:
                    await ch.edit(**rename_kw, overwrites=clan_chat_ows(guild),
                                  reason="/fixperms secret clan chat")
                    fixed += 1
                elif spec_name == C.CH_INVITES and isinstance(ch, discord.TextChannel):
                    topic, slow = C.CHANNEL_SPECS.get(spec_name, (None, None))
                    edits = {**rename_kw, "overwrites": {**verified_ows(guild, send=False), **psows}}
                    if topic and ch.topic != topic:
                        edits["topic"] = topic
                    if slow is not None and ch.slowmode_delay != slow:
                        edits["slowmode_delay"] = slow
                    await ch.edit(**edits, reason="/fixperms invites readonly hub")
                    fixed += 1
                elif spec_name in C.MEDIA_ONLY_CHANNELS and isinstance(ch, discord.TextChannel):
                    topic, slow = C.CHANNEL_SPECS.get(spec_name, (None, None))
                    edits = {**rename_kw, "overwrites": media_ows(guild)}
                    if topic and ch.topic != topic:
                        edits["topic"] = topic
                    if slow is not None and ch.slowmode_delay != slow:
                        edits["slowmode_delay"] = slow
                    await ch.edit(**edits, reason="/fixperms media attach_files")
                    fixed += 1
                elif spec_name in C.STREAM_PLATFORM_CHANNELS and isinstance(ch, discord.TextChannel):
                    topic, slow = C.CHANNEL_SPECS.get(spec_name, (None, None))
                    edits = {**rename_kw, "overwrites": stream_channel_ows(guild)}
                    if topic and ch.topic != topic:
                        edits["topic"] = topic
                    if slow is not None and ch.slowmode_delay != slow:
                        edits["slowmode_delay"] = slow
                    await ch.edit(**edits, reason="/fixperms stream readonly (bot+streamers+staff)")
                    fixed += 1
                elif spec_name in C.READONLY_CHANNELS and isinstance(ch, discord.TextChannel):
                    await ch.edit(**rename_kw,
                                  overwrites={**verified_ows(guild, send=False), **psows},
                                  reason="/fixperms readonly")
                    fixed += 1
                elif spec_name == C.CH_VERIFY and isinstance(ch, discord.TextChannel):
                    await ch.edit(**rename_kw,
                                  overwrites=gateway_unverified_ows(guild, hide_for_verified=True),
                                  reason="/fixperms verify gate (unverified-only)")
                    fixed += 1
                elif spec_name == C.CH_ROLES and isinstance(ch, discord.TextChannel):
                    await ch.edit(**rename_kw,
                                  overwrites={**verified_ows(guild, send=False), **psows},
                                  reason="/fixperms roles panel")
                    fixed += 1
                elif spec_name == C.CH_GAME_PLAY and isinstance(ch, discord.TextChannel):
                    await ch.edit(**rename_kw,
                                  overwrites={**verified_ows(guild, send=False), **psows},
                                  reason="/fixperms game hub panel")
                    fixed += 1
                elif spec_name == C.CH_AFK and isinstance(ch, discord.VoiceChannel):
                    await ch.edit(**rename_kw, overwrites=afk_voice_ows(guild),
                                  reason="/fixperms afk silent")
                    fixed += 1
                elif isinstance(ch, discord.VoiceChannel) and (
                        ch.name.startswith("👥・الأعضاء") or spec_name == C.CH_STATS):
                    await ch.edit(
                        overwrites={**verified_ows(guild, send=False, connect=False), **psows},
                        reason="/fixperms stats (verified-only)")
                    fixed += 1
                elif spec_name in (C.CH_VOICE_MAIN, C.CH_TEMP_VOICE, C.CH_GAME_JOIN) and isinstance(ch, discord.VoiceChannel):
                    await ch.edit(**rename_kw,
                                  overwrites={**verified_ows(guild, send=False), **sows},
                                  reason="/fixperms voice")
                    fixed += 1
                elif spec_name in C.CHANNEL_SPECS and isinstance(ch, discord.TextChannel):
                    topic, slow = C.CHANNEL_SPECS[spec_name]
                    edits = dict(rename_kw)
                    if topic and ch.topic != topic:
                        edits["topic"] = topic
                    if slow is not None and ch.slowmode_delay != slow:
                        edits["slowmode_delay"] = slow
                    # الرومات العامة: صلاحياتها لازم تجي من القسم مباشرة —
                    # نشيل أي قفل غربي (بقايا طوارئ قديمة أو لعب يدوي)
                    if spec_name in C.INHERIT_CHANNELS:
                        vr = get_role(guild, C.VERIFIED_ROLE)
                        stray = [k for k in ch.overwrites
                                 if k in (guild.default_role, vr)]
                        if stray:
                            new_ows = dict(ch.overwrites)
                            for k in stray:
                                new_ows.pop(k, None)
                            edits["overwrites"] = new_ows
                    if edits:
                        await ch.edit(**edits, reason="/fixperms specs")
                        fixed += 1
            except Exception as e:
                errors.append(f"{ch.name}: {e}")
    for user_id, category_id in _db.execute(
        "SELECT user_id,category_id FROM streamers WHERE guild_id=?",
        (guild.id,),
    ).fetchall():
        category = guild.get_channel(category_id) if category_id else None
        if not isinstance(category, discord.CategoryChannel):
            errors.append(f"قسم الصانع {user_id} غير موجود؛ شغّل /update لإعادة إنشائه")
            continue
        member = guild.get_member(user_id)
        wanted_name = _creator_category_name(member, user_id)
        wanted_overwrites = stream_channel_ows(guild)
        edits = {}
        if category.name != wanted_name:
            edits["name"] = wanted_name
        if dict(getattr(category, "overwrites", {}) or {}) != wanted_overwrites:
            edits["overwrites"] = wanted_overwrites
        if edits:
            try:
                await category.edit(**edits, reason="/fixperms — مزامنة قسم صانع المحتوى")
                fixed += 1
            except Exception as ex:
                errors.append(f"{category.name}: {ex}")
    # التقوية الأمنية نفسها بتاعة /setup (رتب + @everyone + إعدادات السيرفر)
    await harden_guild(guild, errors)
    return fixed, errors
# ══════════════════════ منظومة الستريمرز (Multi-Streamer Hub) ══════════════════════
@bot.tree.command(name="streamer_audit", description="🔎 معاينة سجلات وقنوات صناع المحتوى دون تعديل")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def streamer_audit_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        creators, channels, truncated = await asyncio.to_thread(
            streamer_audit.snapshot, C.DB_FILE, interaction.guild.id)
        categories = {category.id for category in interaction.guild.categories}
        text_channels = {channel.id for channel in interaction.guild.text_channels}
        parents = {channel.id: channel.category_id for channel in interaction.guild.text_channels}
        summary = streamer_audit.summarize(creators, channels, categories, text_channels,
                                           set(C.PLATFORM_META), channel_parents=parents)
    except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
        log.exception("Streamer audit failed")
        return await interaction.followup.send(
            "❌ تعذّر فحص سجلات الصنّاع؛ لم نغيّر شيئًا | Audit unavailable.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    text = ("📺 **معاينة السجلات والكاش فقط | Read-only streamer audit**\n"
            f"صنّاع: {summary['creators']}، قنوات نشطة مسجلة: {summary['active_channels']}.\n"
            f"أقسام غير ظاهرة: {summary['category_unavailable']}، قنوات غير ظاهرة: {summary['channel_unavailable']}.\n"
            f"بيانات منصات غير صالحة: {summary['invalid_platforms']}، سجلات قنوات غير صالحة: {summary['invalid_channels']}، "
            f"مراجع قنوات متكررة: {summary['duplicate_channels']}، سجلات بلا صانع في العينة: {summary['orphan_rows']}.\n"
            f"أقسام مشتركة في السجل: {summary['shared_categories']}، قنوات خارج القسم المسجل: {summary['wrong_category']}.\n"
            f"مراجع متوقعة غير نشطة/غير موجودة في العينة: {summary['missing_expected']}، "
            f"قنوات نشطة غير متوقعة: {summary['unexpected_active']}.\n"
            f"{'⚠️ النتائج مقطوعة؛ الأرقام غير شاملة وقد تتأثر تقديرات النقص. ' if truncated else ''}"
            "عدم الظهور في الكاش لا يثبت الحذف؛ لم نفحص صلاحيات أو نعدل شيئًا.")
    return await interaction.followup.send(text, ephemeral=True,
                                           allowed_mentions=discord.AllowedMentions.none())


def _creator_category_name(member: discord.Member | None, user_id: int) -> str:
    """اسم قسم مستقل لكل صانع، مع معرّفه لضمان عدم مشاركة قسم عند تكرار الأسماء."""
    display = getattr(member, "display_name", None) or getattr(member, "name", None)
    display = str(display or f"creator-{user_id}")
    display = C._BIDI_CLEAN_RX.sub("", display)
    display = re.sub(r"[\x00-\x1f\x7f]+", " ", display)
    display = re.sub(r"\s+", " ", display).strip() or f"creator-{user_id}"
    suffix = f" · {user_id}"
    max_display = max(1, 100 - len(C.CAT_STREAMS) - len(" — ") - len(suffix))
    return f"{C.CAT_STREAMS} — {display[:max_display]}{suffix}"


def _is_streamer_category_name(name: str) -> bool:
    normalized = C.normalize_discord_name(name)
    prefixes = {
        C.normalize_discord_name(prefix)
        for prefix in C.LEGACY_STREAM_CATEGORY_PREFIXES
    }
    if any(normalized == prefix or normalized.startswith(prefix + " —")
           for prefix in prefixes):
        return True
    legacy_names = {
        C.normalize_discord_name(old_name)
        for old_name, new_name in C.LEGACY_CATEGORY_RENAMES.items()
        if new_name == C.CAT_STREAMS
    }
    return normalized in legacy_names


def _streamer_categories_for_guild(guild: discord.Guild) -> list[discord.CategoryChannel]:
    rows = _db.execute(
        "SELECT user_id,category_id FROM streamers WHERE guild_id=? "
        "ORDER BY user_id",
        (guild.id,),
    ).fetchall()
    categories = []
    seen = set()
    for _user_id, category_id in rows:
        category = guild.get_channel(category_id) if category_id else None
        if isinstance(category, discord.CategoryChannel) and category.id not in seen:
            categories.append(category)
            seen.add(category.id)
    return categories


def _creator_platform_channel_name(platform: str, kind: str) -> str:
    """اسم القناة يوضح المنصة/نوع المحتوى؛ اسم الصانع ظاهر في القسم الأب."""
    emoji = "📼" if kind == "videos" else C.PLATFORM_META.get(platform, ("📡", platform))[0]
    suffix = "youtube-videos" if kind == "videos" else f"{platform}-live"
    return f"{emoji}・{suffix}"[:100]


# Retiring/moving old creator channels or deleting their category is disabled
# until an explicit reviewed staging workflow exists.
_STREAMER_AUTO_ARCHIVE_ENABLED = False


async def _sync_streamer_platform_channels(
    guild: discord.Guild,
    user_id: int,
    member: discord.Member | None = None,
) -> list[str]:
    """ينشئ قسمًا باسم الصانع وقناة لكل حساب مرتبط، مع فصل فيديوهات YouTube."""
    errors: list[str] = []
    row = _db.execute(
        "SELECT platforms,category_id,ch_live,ch_yt,ch_fans "
        "FROM streamers WHERE guild_id=? AND user_id=?",
        (guild.id, user_id),
    ).fetchone()
    if not row:
        return [f"لا يوجد سجل صانع محتوى للعضو {user_id}"]
    platforms_json, previous_category_id, previous_live_id, previous_yt_id, previous_fans_id = row
    try:
        platforms = streamer_audit.parse_platforms(platforms_json, set(C.PLATFORM_META))
    except (ValueError, TypeError):
        return ["بيانات المنصات غير صالحة أو ملتبسة؛ لم نغيّر قنوات | Invalid platform data; no changes"]
    if previous_category_id and not isinstance(guild.get_channel(previous_category_id), discord.CategoryChannel):
        return ["قسم الصانع المسجل غير ظاهر؛ لم نُنشئ بديلًا | Recorded category unavailable"]
    existing_rows = _db.execute(
        "SELECT platform,kind,channel_id,active FROM streamer_channels "
        "WHERE guild_id=? AND user_id=?",
        (guild.id, user_id),
    ).fetchall()
    recorded_ids = {channel_id for _platform, _kind, channel_id, _active in existing_rows}
    recorded_ids.update(value for value in (previous_live_id, previous_yt_id, previous_fans_id) if value)
    if any(not isinstance(guild.get_channel(channel_id), discord.TextChannel) for channel_id in recorded_ids):
        return ["قناة صانع مسجلة غير ظاهرة؛ لم نُنشئ بديلًا | Recorded channel unavailable"]
    member = member or guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except Exception as ex:
            return errors + [f"تعذّر العثور على صاحب الحساب {user_id}: {ex}"]

    target_category_name = _creator_category_name(member, user_id)
    previous_category = (
        guild.get_channel(previous_category_id) if previous_category_id else None
    )
    if not isinstance(previous_category, discord.CategoryChannel):
        previous_category = None
    category = (
        previous_category
        if previous_category is not None
        and C.normalize_discord_name(previous_category.name)
        == C.normalize_discord_name(target_category_name)
        else find_category(guild, target_category_name)
    )
    matching_categories = [item for item in guild.categories
                           if C.normalize_discord_name(item.name) == C.normalize_discord_name(target_category_name)]
    if len(matching_categories) > 1:
        return ["أقسام الصانع متكررة؛ راجعها دون تعديل | Ambiguous creator categories"]
    if category is not None and _db.execute(
            "SELECT 1 FROM streamers WHERE category_id=? AND (guild_id<>? OR user_id<>?) LIMIT 1",
            (category.id, guild.id, user_id)).fetchone():
        return ["القسم مسجل لصانع آخر؛ لم نغيّره | Category belongs to another creator"]
    expected_category_ows = stream_channel_ows(guild)
    if category is None:
        try:
            category = await guild.create_category(
                target_category_name,
                overwrites=expected_category_ows,
                reason=f"إنشاء قسم {target_category_name} لصانع محتوى معتمد",
            )
        except Exception as ex:
            return errors + [f"تعذّر إنشاء قسم {target_category_name}: {ex}"]
    else:
        edits = {}
        if category.name != target_category_name:
            edits["name"] = target_category_name
        if dict(getattr(category, "overwrites", {}) or {}) != expected_category_ows:
            edits["overwrites"] = expected_category_ows
        if edits:
            try:
                category = await category.edit(
                    **edits, reason="مزامنة قسم صانع المحتوى",
                ) or category
            except Exception as ex:
                errors.append(f"قسم {target_category_name}: تعذّر مزامنة الإعدادات: {ex}")
    if (category.name != target_category_name
            or dict(getattr(category, "overwrites", {}) or {}) != expected_category_ows):
        return errors + [f"قسم {target_category_name} لم يجتز التحقق من الاسم أو الصلاحيات"]

    desired: list[tuple[str, str]] = []
    for platform in C.PLATFORM_META:
        if platforms.get(platform):
            desired.append((platform, "live"))
            if platform == "youtube":
                desired.append((platform, "videos"))
    if previous_category is None:
        old_channel_ids = [previous_live_id, previous_yt_id, previous_fans_id]
        old_channel_ids.extend(channel_id for _platform, _kind, channel_id, _active in existing_rows)
        for old_channel_id in old_channel_ids:
            old_channel = guild.get_channel(old_channel_id) if old_channel_id else None
            old_category = getattr(old_channel, "category", None)
            if (isinstance(old_category, discord.CategoryChannel)
                    and old_category.id != category.id):
                previous_category = old_category
                break
    mapped = {(platform, kind): (channel_id, bool(active))
              for platform, kind, channel_id, active in existing_rows}
    active_ids: list[int] = []
    ensured_ids: dict[tuple[str, str], int] = {}
    ordered_channels: list[discord.TextChannel] = []
    retirement_pending = False

    for platform, kind in desired:
        marker = f"creator_id={user_id};platform={platform};kind={kind}"
        topic = f"Creator Channels • {marker}"
        saved = mapped.get((platform, kind))
        target_name = _creator_platform_channel_name(platform, kind)
        candidates = [candidate for candidate in guild.text_channels
                      if (candidate.topic or "") in (marker, topic)]
        channel = guild.get_channel(saved[0]) if saved else None
        conflict = (len(candidates) > 1 or any(
            marker in (candidate.topic or "") and (candidate.topic or "") not in (marker, topic)
            for candidate in guild.text_channels) or (channel is not None and any(
                candidate.id != channel.id for candidate in candidates)))
        if channel is None and len(candidates) == 1:
            channel = candidates[0]
        if channel is not None:
            existing_topic = getattr(channel, "topic", None) or ""
            conflict |= "creator_id=" in existing_topic and existing_topic not in (marker, topic)
            conflict |= bool(_db.execute(
                "SELECT 1 FROM streamer_channels WHERE channel_id=? "
                "AND (guild_id<>? OR user_id<>? OR platform<>? OR kind<>?) LIMIT 1",
                (channel.id, guild.id, user_id, platform, kind)).fetchone())
            conflict |= bool(_db.execute(
                "SELECT 1 FROM streamers WHERE (guild_id<>? OR user_id<>?) "
                "AND (ch_live=? OR ch_yt=? OR ch_fans=?) LIMIT 1",
                (guild.id, user_id, channel.id, channel.id, channel.id)).fetchone())
        elif any(candidate.name == target_name for candidate in category.text_channels):
            # A name alone does not prove ownership of an unrelated channel.
            conflict = True
        if conflict:
            retirement_pending = True
            errors.append(f"{target_name}: مرجع ملتبس؛ لم نعدّل القناة | Ambiguous channel")
            continue
        if channel is None:
            try:
                channel = await category.create_text_channel(
                    target_name,
                    topic=topic,
                    slowmode_delay=0,
                    overwrites={},
                    reason=f"إنشاء قناة {platform}/{kind} لصانع المحتوى {user_id}",
                )
            except Exception as ex:
                _db.execute(
                    "UPDATE streamer_channels SET active=0 WHERE guild_id=? AND user_id=? "
                    "AND platform=? AND kind=?",
                    (guild.id, user_id, platform, kind),
                )
                errors.append(f"{target_name}: تعذّر إنشاء القناة: {ex}")
                continue
        else:
            edits = {}
            if channel.name != target_name:
                edits["name"] = target_name
            if channel.category_id != category.id:
                edits["category"] = category
            if (channel.topic or "") != topic:
                edits["topic"] = topic
            if getattr(channel, "slowmode_delay", 0) != 0:
                edits["slowmode_delay"] = 0
            if dict(getattr(channel, "overwrites", {}) or {}):
                edits["overwrites"] = {}
            if edits:
                try:
                    channel = await channel.edit(
                        **edits, reason="مزامنة قناة صانع/منصة دون لمس الرسائل",
                    ) or channel
                except Exception as ex:
                    _db.execute(
                        "UPDATE streamer_channels SET active=0 WHERE guild_id=? AND user_id=? "
                        "AND platform=? AND kind=?",
                        (guild.id, user_id, platform, kind),
                    )
                    errors.append(f"{target_name}: تعذّر إصلاح القناة: {ex}")
                    continue
        if (channel.category_id != category.id or channel.name != target_name
                or (channel.topic or "") != topic
                or dict(getattr(channel, "overwrites", {}) or {})):
            _db.execute(
                "UPDATE streamer_channels SET active=0 WHERE guild_id=? AND user_id=? "
                "AND platform=? AND kind=?",
                (guild.id, user_id, platform, kind),
            )
            errors.append(f"{target_name}: فشل التحقق من الاسم/القسم/الموضوع/الصلاحيات")
            continue
        try:
            _db.execute(
                "INSERT INTO streamer_channels(guild_id,user_id,platform,kind,channel_id,active) "
                "VALUES(?,?,?,?,?,1) ON CONFLICT(guild_id,user_id,platform,kind) DO UPDATE SET "
                "channel_id=excluded.channel_id,active=1",
                (guild.id, user_id, platform, kind, channel.id),
            )
        except sqlite3.IntegrityError as ex:
            errors.append(f"{target_name}: القناة مسجلة بالفعل لصانع/منصة أخرى: {ex}")
            continue
        active_ids.append(channel.id)
        ensured_ids[(platform, kind)] = channel.id
        ordered_channels.append(channel)

    wanted = set(desired)
    for platform, kind, channel_id, _active in existing_rows:
        if (platform, kind) in wanted:
            continue
        if not _STREAMER_AUTO_ARCHIVE_ENABLED:
            retirement_pending = True
            errors.append("قناة منصة قديمة تحتاج مراجعة؛ لم تُنقل أو يُغيّر سجلها | Review old channel")
            continue
        # أعِد محاولة أرشفة الصفوف غير النشطة أيضًا؛ قد تكون محاولة نقل سابقة قد فشلت.
        _db.execute(
            "UPDATE streamer_channels SET active=0 WHERE guild_id=? AND user_id=? "
            "AND platform=? AND kind=?",
            (guild.id, user_id, platform, kind),
        )
        channel = guild.get_channel(channel_id)
        if isinstance(channel, discord.TextChannel):
            await _archive_streamer_channel(
                guild, channel, user_id, platform, kind, errors,
            )

    # ترحيل القناة العامة القديمة لصانع المحتوى إلى أرشيف مخفي دون حذف المحادثات أو الرسائل.
    known_ids = {channel_id for _platform, _kind, channel_id, _active in existing_rows}
    for legacy_id in {previous_live_id, previous_yt_id, previous_fans_id} - {None, 0}:
        if legacy_id in known_ids or legacy_id in active_ids:
            continue
        legacy_channel = guild.get_channel(legacy_id)
        if isinstance(legacy_channel, discord.TextChannel) and not _STREAMER_AUTO_ARCHIVE_ENABLED:
            retirement_pending = True
            errors.append("قناة قديمة تحتاج مراجعة؛ لم تُنقل | Review legacy channel")
            continue
        if isinstance(legacy_channel, discord.TextChannel):
            await _archive_streamer_channel(
                guild, legacy_channel, user_id, "legacy", "hub", errors,
            )

    if (isinstance(previous_category, discord.CategoryChannel)
            and previous_category.id != category.id
            and _is_streamer_category_name(previous_category.name)
            and not _STREAMER_AUTO_ARCHIVE_ENABLED):
        retirement_pending = True
        errors.append("القسم القديم يحتاج مراجعة؛ لم يُنقل أو يُحذف | Review legacy category")
    if (isinstance(previous_category, discord.CategoryChannel)
            and previous_category.id != category.id
            and _is_streamer_category_name(previous_category.name)
            and _STREAMER_AUTO_ARCHIVE_ENABLED):
        shared_legacy_category = _db.execute(
            "SELECT 1 FROM streamers WHERE guild_id=? AND category_id=? AND user_id!=? LIMIT 1",
            (guild.id, previous_category.id, user_id),
        ).fetchone()
        if shared_legacy_category:
            log.info(
                "إرجاء تنظيف القسم القديم %s حتى تنتقل بقية حساباته إلى أقسامها الخاصة",
                previous_category.name,
            )
        else:
            for old_channel in list(previous_category.text_channels):
                await _archive_streamer_channel(
                    guild, old_channel, user_id, "legacy", "category", errors,
                )
            archive_category = find_category(guild, C.CAT_OPS)
            for old_channel in list(previous_category.channels):
                if isinstance(old_channel, discord.TextChannel):
                    continue
                if archive_category is None:
                    errors.append(f"{old_channel.name}: لا يوجد قسم عمليات لنقل القناة القديمة")
                    continue
                try:
                    await old_channel.edit(
                        name=f"🗄️・legacy-stream-{old_channel.id}"[:100],
                        category=archive_category,
                        overwrites=_archived_stream_channel_ows(guild),
                        reason="نقل قناة قديمة بعد تحويل القسم إلى أقسام صناع منفصلة",
                    )
                except Exception as ex:
                    errors.append(f"تعذّر نقل القناة القديمة {old_channel.name}: {ex}")
            if not previous_category.channels:
                try:
                    await previous_category.delete(
                        reason="إزالة القسم العام القديم بعد نقل كل صانع إلى قسمه الخاص",
                    )
                except Exception as ex:
                    errors.append(f"تعذّر إزالة القسم القديم {previous_category.name}: {ex}")

    live_id = next((ensured_ids[(platform, "live")]
                    for platform in C.PLATFORM_META if (platform, "live") in ensured_ids), None)
    youtube_id = ensured_ids.get(("youtube", "videos"))
    category_id = category.id
    if not retirement_pending:
        _db.execute(
            "UPDATE streamers SET category_id=?,ch_live=?,ch_yt=?,ch_fans=? "
            "WHERE guild_id=? AND user_id=?",
            (category_id, live_id, youtube_id, live_id, guild.id, user_id),
        )
    if ordered_channels:
        try:
            await _order_channels(ordered_channels)
        except Exception as ex:
            errors.append(f"ترتيب قنوات الصانع {user_id}: {ex}")
    _db.commit()
    return errors


async def create_streamer_hub(
    guild: discord.Guild, user_id: int, *, refresh_select: bool = True,
) -> str:
    """يعتمد الصانع ويجهّز قسمًا باسمه وقنوات المنصات المرتبطة فقط، بلا غرفة عامة موحّدة."""
    if guild is None:
        return "❌ الأمر متاح داخل السيرفر فقط."
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except Exception:
            return "❌ مقدرتش ألاقي العضو في السيرفر."

    previous = _db.execute(
        "SELECT followers_role_id FROM streamers WHERE guild_id=? AND user_id=?",
        (guild.id, user_id),
    ).fetchone()
    previous_role_id = previous[0] if previous else 0
    display_name = (member.display_name or member.name or f"creator-{user_id}").strip()
    role_slug = re.sub(r"[^\w-]+", "-", display_name, flags=re.UNICODE).strip("-")[:18]
    role_slug = role_slug or f"creator-{user_id}"
    follower_role_name = f"💖・محبي-{role_slug}-{user_id % 10000:04d}｜Fans"
    followers_role = guild.get_role(previous_role_id) if previous_role_id else None
    if followers_role is None:
        try:
            followers_role = await guild.create_role(
                name=follower_role_name,
                colour=discord.Colour(0xE74C3C),
                mentionable=False,
                reason=f"إنشاء رتبة متابعي صانع المحتوى {member}",
            )
        except Exception as ex:
            return f"❌ مقدرتش أعمل رتبة المتابعين: {ex}"
    else:
        role_edits = {}
        if followers_role.name != follower_role_name:
            role_edits["name"] = follower_role_name
        if followers_role.colour.value != 0xE74C3C:
            role_edits["colour"] = discord.Colour(0xE74C3C)
        if followers_role.mentionable:
            role_edits["mentionable"] = False
        if role_edits:
            try:
                followers_role = await followers_role.edit(
                    **role_edits, reason="مزامنة رتبة متابعي صانع المحتوى",
                ) or followers_role
            except Exception as ex:
                return f"⚠️ رتبة المتابعين موجودة لكن تعذّر إصلاحها: {ex}"

    _db.execute(
        "INSERT INTO streamers(guild_id,user_id,followers_role_id,live_until) VALUES(?,?,?,0) "
        "ON CONFLICT(guild_id,user_id) DO UPDATE SET followers_role_id=excluded.followers_role_id",
        (guild.id, user_id, followers_role.id),
    )
    _db.commit()
    streamer_role = get_role(guild, C.STREAMER_ROLE)
    if streamer_role and streamer_role not in member.roles:
        try:
            await member.add_roles(streamer_role, reason="اعتماد صانع محتوى")
        except Exception as ex:
            log.warning("تعذّر منح رتبة صانع المحتوى %s: %s", user_id, ex)

    sync_errors = await _sync_streamer_platform_channels(guild, user_id, member)
    if sync_errors:
        if refresh_select:
            await refresh_streamer_select(guild)
        return (
            f"⚠️ تم اعتماد {member.mention}، لكن مزامنة قنوات المنصات غير مكتملة:\n"
            + "\n".join(f"• {error}" for error in sync_errors[:5])
        )

    active_channels = _db.execute(
        "SELECT platform,kind,channel_id FROM streamer_channels "
        "WHERE guild_id=? AND user_id=? AND active=1 ORDER BY platform,kind",
        (guild.id, user_id),
    ).fetchall()
    if active_channels:
        lines = [f"• **{C.PLATFORM_META.get(platform, ('•', platform))[1]} / {kind}:** <#{channel_id}>"
                 for platform, kind, channel_id in active_channels]
        channels_text = "\n".join(lines)
    else:
        channels_text = "اربط منصة من لوحة **`/creator`** ليُنشئ البوت قنواتها تلقائيًا."
    if refresh_select:
        await refresh_streamer_select(guild)
    return (
        f"✅ تم اعتماد {member.mention} في قسم **{_creator_category_name(member, user_id)}**.\n"
        f"🎥 رتبة الصانع: {streamer_role.mention if streamer_role else C.STREAMER_ROLE}\n"
        f"👥 رتبة المتابعين: {followers_role.mention}\n"
        f"📡 القنوات المرتبطة بحساباته فقط:\n{channels_text}\n"
        "-# لا تُنشأ قنوات لمنصات غير مربوطة، وقناة فيديوهات يوتيوب مستقلة عن تنبيهات البث."
    )


async def _retire_unreferenced_streamer_categories(
    guild: discord.Guild,
    errors: list[str],
) -> None:
    """ينقل الأقسام القديمة غير المرتبطة بصنّاع معتمدين إلى أرشيف خاص، ويحذف القسم الفارغ."""
    streamer_rows = _db.execute(
        "SELECT user_id,category_id FROM streamers WHERE guild_id=?",
        (guild.id,),
    ).fetchall()
    kept_ids = {category_id for _user_id, category_id in streamer_rows if category_id}
    kept_names = {
        C.normalize_discord_name(
            _creator_category_name(guild.get_member(user_id), user_id)
        )
        for user_id, _category_id in streamer_rows
    }
    archive_category = find_category(guild, C.CAT_OPS)
    archive_ows = _archived_stream_channel_ows(guild)
    retired_names = _legacy_stream_platform_channel_aliases()
    categories = [
        category for category in list(guild.categories)
        if _is_streamer_category_name(category.name)
        and category.id not in kept_ids
        and C.normalize_discord_name(category.name) not in kept_names
    ]
    for category in categories:
        for channel in list(category.text_channels):
            if C.normalize_discord_name(channel.name) in retired_names:
                # القناة الثابتة فشل حذفها؛ لا نحوّلها إلى أرشيف أو نعيد تسميتها.
                continue
            match = re.search(
                r"creator_id=(\d+);platform=([a-z]+);kind=([a-z]+)",
                channel.topic or "",
            )
            if match is None:
                match = re.search(r"creator_id=(\d+)", channel.topic or "")
            owner_id = int(match.group(1)) if match else channel.id
            platform = match.group(2) if match and match.lastindex and match.lastindex >= 2 else "legacy"
            kind = match.group(3) if match and match.lastindex and match.lastindex >= 3 else "unmanaged"
            archived = await _archive_streamer_channel(
                guild, channel, owner_id, platform, kind, errors,
            )
            if not archived:
                try:
                    await channel.edit(
                        overwrites=archive_ows,
                        reason="إخفاء قناة قديمة غير مرتبطة بصانع معتمد دون حذف سجلها",
                    )
                except Exception as ex:
                    errors.append(f"تعذّر إخفاء القناة القديمة {channel.name}: {ex}")

        for channel in list(category.channels):
            if isinstance(channel, discord.TextChannel):
                continue
            if archive_category is None:
                errors.append(f"{channel.name}: لا يوجد قسم عمليات لنقل القناة القديمة")
                try:
                    await channel.edit(overwrites=archive_ows)
                except Exception as ex:
                    errors.append(f"تعذّر إخفاء القناة القديمة {channel.name}: {ex}")
                continue
            try:
                await channel.edit(
                    name=f"🗄️・legacy-stream-{channel.id}"[:100],
                    category=archive_category,
                    overwrites=archive_ows,
                    reason="نقل قناة قديمة بعد فصل أقسام صنّاع المحتوى",
                )
            except Exception as ex:
                errors.append(f"تعذّر نقل القناة القديمة {channel.name}: {ex}")
                try:
                    await channel.edit(overwrites=archive_ows)
                except Exception as lock_ex:
                    errors.append(f"تعذّر إخفاء القناة القديمة {channel.name}: {lock_ex}")

        if not category.channels:
            try:
                await category.delete(
                    reason="إزالة قسم بث قديم بلا صانع محتوى معتمد",
                )
            except Exception as ex:
                errors.append(f"تعذّر حذف القسم القديم {category.name}: {ex}")
        elif any(
            C.normalize_discord_name(channel.name) in retired_names
            for channel in category.channels
        ):
            errors.append(
                f"القسم {category.name}: بقيت قناة منصة متقاعدة بعد تعذّر حذفها؛ لم تُؤرشف"
            )
        else:
            try:
                await category.edit(
                    name=f"🗄️・Legacy-Streamers-{category.id % 10000:04d}",
                    overwrites=archive_ows,
                    reason="إخفاء قسم بث قديم لا يرتبط بصانع معتمد",
                )
            except Exception as ex:
                errors.append(f"تعذّر إخفاء القسم القديم {category.name}: {ex}")


async def _reconcile_streamer_hubs(guild: discord.Guild) -> tuple[int, int, list[str]]:
    """يعيد توفيق قنوات كل صانع؛ لا يحذف قنوات أو رسائل، ويخفي القنوات غير النشطة بأرشفتها."""
    rows = _db.execute(
        "SELECT user_id FROM streamers WHERE guild_id=? ORDER BY user_id",
        (guild.id,),
    ).fetchall()
    errors: list[str] = []
    synced = 0
    for (user_id,) in rows:
        result = await create_streamer_hub(guild, user_id, refresh_select=False)
        if result.startswith(("❌", "⚠️")):
            errors.append(result)
        else:
            synced += 1

    if not rows:
        await _delete_legacy_stream_platform_channels(guild, errors)
        channel_rows = _db.execute(
            "SELECT user_id,platform,kind,channel_id FROM streamer_channels "
            "WHERE guild_id=?",
            (guild.id,),
        ).fetchall()
        for user_id, platform, kind, channel_id in channel_rows:
            _db.execute(
                "UPDATE streamer_channels SET active=0 WHERE guild_id=? AND user_id=? "
                "AND platform=? AND kind=?",
                (guild.id, user_id, platform, kind),
            )
            channel = guild.get_channel(channel_id)
            if isinstance(channel, discord.TextChannel):
                await _archive_streamer_channel(
                    guild, channel, user_id, platform, kind, errors,
                )

    await _retire_unreferenced_streamer_categories(guild, errors)
    _db.commit()
    channel_count = _db.execute(
        "SELECT COUNT(*) FROM streamer_channels WHERE guild_id=? AND active=1",
        (guild.id,),
    ).fetchone()[0]
    return synced, channel_count, errors


async def remove_streamer_hub(guild: discord.Guild, user_id: int) -> str:
    """يفصل اعتماد الصانع ويؤرشف قنواته دون حذف أي رسالة أو محتوى منشور."""
    row = _db.execute(
        "SELECT followers_role_id,ch_live,ch_yt,ch_fans FROM streamers "
        "WHERE guild_id=? AND user_id=?",
        (guild.id, user_id),
    ).fetchone()
    if not row:
        return "❌ مفيش سجل صانع محتوى للعضو ده."
    followers_role_id, *legacy_ids = row
    errors: list[str] = []
    channel_rows = _db.execute(
        "SELECT platform,kind,channel_id FROM streamer_channels "
        "WHERE guild_id=? AND user_id=?",
        (guild.id, user_id),
    ).fetchall()
    mapped_ids = {channel_id for _platform, _kind, channel_id in channel_rows}
    for platform, kind, channel_id in channel_rows:
        channel = guild.get_channel(channel_id)
        if isinstance(channel, discord.TextChannel):
            if await _archive_streamer_channel(
                guild, channel, user_id, platform, kind, errors,
            ):
                _db.execute(
                    "UPDATE streamer_channels SET active=0 WHERE guild_id=? AND user_id=? "
                    "AND platform=? AND kind=?",
                    (guild.id, user_id, platform, kind),
                )
    for channel_id in {cid for cid in legacy_ids if cid} - mapped_ids:
        channel = guild.get_channel(channel_id)
        if isinstance(channel, discord.TextChannel):
            if await _archive_streamer_channel(guild, channel, user_id, "legacy", "hub", errors):
                _db.execute(
                    "UPDATE streamers SET "
                    "ch_live=CASE WHEN ch_live=? THEN NULL ELSE ch_live END, "
                    "ch_yt=CASE WHEN ch_yt=? THEN NULL ELSE ch_yt END, "
                    "ch_fans=CASE WHEN ch_fans=? THEN NULL ELSE ch_fans END "
                    "WHERE guild_id=? AND user_id=?",
                    (channel_id, channel_id, channel_id, guild.id, user_id),
                )
    _db.commit()
    if errors:
        return (
            "⚠️ لم يُحذف سجل الصانع لأن أرشفة بعض القنوات لم تكتمل؛ "
            "كل الرسائل محفوظة، أعد المحاولة بعد إصلاح صلاحيات البوت.\n"
            + "\n".join(f"• {error}" for error in errors[:5])
        )

    if followers_role_id:
        followers_role = guild.get_role(followers_role_id)
        if followers_role:
            try:
                await followers_role.delete(reason="إزالة اعتماد صانع المحتوى بعد أرشفة القنوات")
            except Exception as ex:
                log.warning("تعذّر حذف رتبة متابعي %s: %s", user_id, ex)
    streamer_role = get_role(guild, C.STREAMER_ROLE)
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except Exception:
            member = None
    if member and streamer_role and streamer_role in member.roles:
        try:
            await member.remove_roles(streamer_role, reason="إزالة اعتماد صانع محتوى")
        except Exception as ex:
            log.warning("تعذّر سحب رتبة صانع المحتوى %s: %s", user_id, ex)

    for platform in C.PLATFORM_META:
        STREAM_DUE.pop((guild.id, user_id, platform), None)
        STREAM_FAILS.pop((guild.id, user_id, platform), None)
    _db.execute("DELETE FROM streamer_channels WHERE guild_id=? AND user_id=?", (guild.id, user_id))
    _db.execute("DELETE FROM streamer_platform_state WHERE guild_id=? AND user_id=?", (guild.id, user_id))
    _db.execute("DELETE FROM streamers WHERE guild_id=? AND user_id=?", (guild.id, user_id))
    _db.commit()

    _synced, _active_count, cleanup_errors = await _reconcile_streamer_hubs(guild)
    await refresh_streamer_select(guild)
    result = (
        "✅ اتشال اعتماد صانع المحتوى. أُرشفت قنواته للطاقم فقط مع الحفاظ على سجلها؛ "
        "وعند إزالة آخر صانع يُحذف أو يُخفى أي قسم بث قديم لا يرتبط بصانع معتمد."
    )
    if cleanup_errors:
        result += "\n⚠️ بعض القنوات القديمة تحتاج إصلاح صلاحيات؛ راجع السجل أو شغّل `/update`."
    return result


async def refresh_streamer_select(guild: discord.Guild):
    """يعيد مزامنة لوحات الرتب ببصمتها؛ المتغيّر يُستبدل بأمان بدل تحريره في مكانه."""
    try:
        changed, _cleaned, errors = await _sync_roles_panels(guild)
        if errors:
            for error in errors:
                log.warning("تعذّرت مزامنة لوحة الرتب في %s: %s", guild.id, error)
        elif changed:
            log.info("تم استبدال %d لوحة رتبة متغيرة في السيرفر %s", changed, guild.id)
    except Exception as ex:
        log.warning("تعذّرت إعادة مزامنة لوحات الرتب في %s: %s", guild.id, ex)


# ══════════════════════ الفويس المؤقت الذكي ══════════════════════
async def handle_temp_voice_join(member: discord.Member, channel: discord.VoiceChannel):
    guild = member.guild
    key = (guild.id, member.id)
    now = time.time()
    if now - TEMP_VOICE_COOLDOWN.get(key, 0) < 10:
        return
    inflight_key = ("tv", guild.id, member.id)
    if inflight_key in _USER_CREATE_INFLIGHT:
        return
    _USER_CREATE_INFLIGHT.add(inflight_key)
    TEMP_VOICE_COOLDOWN[key] = now
    try:
        # اسم الروم = اللعبة التي يلعبها العضو حاليًا من نشاط ديسكورد (أو اسمه)
        detected = _gr_detect_member_game(member)
        if detected:
            em, gn = detected
            ch_name = f"{em}・{C.beautify_en(gn)} ｜ {member.display_name}"[:32]
        else:
            ch_name = f"🔊・{member.display_name}"[:32]
        vcat = find_category(guild, C.CAT_VOICE) or channel.category
        # بدون manage_channels أو move_members الخام — التحكم عبر اللوحة،
        # وكل أعضاء السكواد يقدروا يكتبوا في شات الفويس (مع قفل الإزعاج والتطبيقات الخارجية والـ Polls)
        overwrites = {
            **verified_ows(guild, send=True),
            member: ov(view_channel=True, connect=True, speak=True, stream=True,
                       send_messages=True, read_message_history=True,
                       **_ZERO_NOISE_MEMBER_LOCK),
            **staff_ows(guild),
        }
        try:
            vc = await guild.create_voice_channel(ch_name, category=vcat,
                                                  overwrites=overwrites,
                                                  user_limit=4,
                                                  reason=f"فويس مؤقت — {member.display_name}")
        except Exception:
            return
        _db.execute("INSERT OR REPLACE INTO temp_voices (guild_id, channel_id, owner_id, "
                    "created_at) VALUES (?,?,?,?)",
                    (guild.id, vc.id, member.id, time.time()))
        _db.commit()
        try:
            await member.move_to(vc, reason="فويس مؤقت")
        except Exception:
            pass
        # لوحة تحكم في شات الفويس
        try:
            await vc.send(
                f"🎛️ **{member.display_name}** — ده رومك الخاص!",
                view=TempVoiceControlView(vc.id, member.id))
        except Exception:
            pass
    finally:
        _USER_CREATE_INFLIGHT.discard(inflight_key)


class TempVoiceNameModal(_SafeModal, title="✏️ تغيير اسم الروم"):
    new_name = discord.ui.Label(text="الاسم الجديد", component=discord.ui.TextInput(max_length=32))

    def __init__(self, channel_id: int):
        super().__init__()
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction):
        ch = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
        if ch is None:
            return await interaction.response.send_message("❌ الروم مش موجود.",
                                                           ephemeral=True)
        val = str(self.new_name.component.value).strip()
        if not val:
            return await interaction.response.send_message("❌ الاسم فاضي.", ephemeral=True)
        if staff_level(interaction.user) < 3 and (
                profanity_hit(val) is not None or _has_blocked_link(val)):
            return await interaction.response.send_message(
                "❌ الاسم ده غير مسموح به.", ephemeral=True)
        await ch.edit(name=val, reason="rename by owner")
        await interaction.response.send_message(f"✅ اتسمّي `{val}`",
                                                ephemeral=True)


def _tv_build_overwrites(guild: discord.Guild, ch: discord.VoiceChannel,
                         owner_id: int, *, locked: bool) -> dict:
    """بناء صلاحيات الفويس المؤقت: لو الروم مقفولة أو مكتملة العدد (full)،
    اللي برّه الروم ما يقدروش يكتبوا في شات الفويس بتاعها — الكتابة للي جوه الروم والمالك بس."""
    humans = [m for m in getattr(ch, "members", []) if not m.bot]
    limit_n = getattr(ch, "user_limit", 0) or 0
    is_full = (limit_n > 0 and len(humans) >= limit_n)
    chat_restricted = locked or is_full

    ows = {
        guild.default_role: ov(view_channel=False, connect=False,
                               send_messages=False, **_ZERO_NOISE_MEMBER_LOCK),
        guild.me: ov(view_channel=True, connect=True, speak=True,
                     send_messages=True, manage_channels=True,
                     manage_messages=True, move_members=True),
    }
    vr = get_role(guild, C.VERIFIED_ROLE)
    if vr:
        ows[vr] = ov(view_channel=True, read_message_history=True,
                     connect=not locked, speak=True, stream=True,
                     send_messages=not chat_restricted,
                     **_ZERO_NOISE_MEMBER_LOCK)
    # المالك + الأعضاء الموجودين فعليًا جوه الروم يقدروا يكتبوا في شات الفويس حتى لو مقفولة أو ممتلئة
    allowed_members = list(humans) if chat_restricted else []
    owner = guild.get_member(owner_id) if owner_id else None
    if owner and not owner.bot and all(m.id != owner.id for m in allowed_members):
        allowed_members.append(owner)
    for m in allowed_members:
        ows[m] = ov(view_channel=True, connect=True, speak=True, stream=True,
                    send_messages=True, read_message_history=True,
                    **_ZERO_NOISE_MEMBER_LOCK)
    ows.update(staff_ows(guild))
    return ows


async def _tv_sync_overwrites(ch: discord.VoiceChannel, *, locked: bool | None = None,
                              reason: str = "temp voice sync"):
    """مزامنة صلاحيات شات الفويس المؤقت عند القفل/الفتح/تغيير العدد/الدخول/الخروج."""
    row = _db.execute("SELECT owner_id FROM temp_voices WHERE channel_id=?",
                      (ch.id,)).fetchone()
    if not row:
        return
    owner_id = row[0]
    vr = get_role(ch.guild, C.VERIFIED_ROLE)
    target_role = vr or ch.guild.default_role
    if locked is None:
        locked = (ch.overwrites_for(target_role).connect is False)
    new_ows = _tv_build_overwrites(ch.guild, ch, owner_id, locked=locked)
    try:
        await ch.edit(overwrites=new_ows, reason=reason)
    except Exception:
        pass


class TempVoiceControlView(_SafeView):
    """لوحة تحكم الفويس المؤقت — stateless: الروم = interaction.channel
    والمالك يتقرا من جدول temp_voices (تشتغل بعد أي restart)."""
    def __init__(self, channel_id: int = 0, owner_id: int = 0):
        super().__init__(timeout=None)
        self.channel_id = channel_id
        self.owner_id = owner_id

    def _owner_of(self, ch_id: int) -> int:
        row = _db.execute("SELECT owner_id FROM temp_voices WHERE channel_id=?",
                          (ch_id,)).fetchone()
        return row[0] if row else 0

    async def _resolve_channel(self, interaction) -> discord.VoiceChannel | None:
        """بيجيب روم الفويس الصحيح — أو يرد برسالة خطأ ويرجّع None.
        async + awaited send عشان يشتغل صح ومفيش رسايل واقفة."""
        ch = interaction.channel
        if self.channel_id:
            ch = interaction.guild.get_channel(self.channel_id) or ch
        if not isinstance(ch, discord.VoiceChannel):
            try:
                await interaction.response.send_message("❌ الروم مش موجود.",
                                                        ephemeral=True)
            except Exception:
                pass
            return None
        return ch

    def _owner_of_ch(self, ch_id: int) -> int:
        return self._owner_of(ch_id)

    def _is_manager(self, interaction, owner_id: int) -> bool:
        """القفل/الاسم/العدد/النقل: لصاحب الروم أو الإدارة بس —
        الباقيين جوه الروم ما يقدروش يلمسوا إعدادات روم حد تاني."""
        return (interaction.user.id == owner_id or
                staff_level(interaction.user) >= 3)

    @discord.ui.button(label="🔒/فتح قفل | Lock", style=discord.ButtonStyle.secondary,
                       custom_id="tv_lock")
    async def lock(self, interaction: discord.Interaction, button: discord.ui.Button):
        ch = await self._resolve_channel(interaction)
        if ch is None:
            return
        owner_id = self.owner_id or self._owner_of(ch.id)
        if not self._is_manager(interaction, owner_id):
            return await interaction.response.send_message(
                "❌ القفل لصاحب الروم أو الإدارة فقط.", ephemeral=True)
        vr = get_role(interaction.guild, C.VERIFIED_ROLE)
        target_role = vr or interaction.guild.default_role
        ow = ch.overwrites_for(target_role)
        # لو connect مش False يبقى الروم مفتوح وهنقفله دلوقتي
        will_lock = (ow.connect is not False)
        new_ows = _tv_build_overwrites(interaction.guild, ch, owner_id, locked=will_lock)
        await ch.edit(overwrites=new_ows, reason="temp voice lock")
        await interaction.response.send_message(
            "🔒 اتقفل الروم وشاته — محدش جديد يقدر يدخل أو يكتب من برّه." if will_lock
            else "🔓 اتفتح الروم للجميع.", ephemeral=True)

    @discord.ui.button(label="✏️ تغيير الاسم | Rename", style=discord.ButtonStyle.primary,
                       custom_id="tv_rename")
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button):
        ch = await self._resolve_channel(interaction)
        if ch is None:
            return
        owner_id = self.owner_id or self._owner_of(ch.id)
        if not self._is_manager(interaction, owner_id):
            return await interaction.response.send_message(
                "❌ الاسم لصاحب الروم أو الإدارة فقط.", ephemeral=True)
        await interaction.response.send_modal(TempVoiceNameModal(ch.id))

    @discord.ui.button(label="👥 تحديد العدد | Limit", style=discord.ButtonStyle.secondary,
                       custom_id="tv_limit")
    async def limit(self, interaction: discord.Interaction, button: discord.ui.Button):
        ch = await self._resolve_channel(interaction)
        if ch is None:
            return
        owner_id = self.owner_id or self._owner_of(ch.id)
        if not self._is_manager(interaction, owner_id):
            return await interaction.response.send_message(
                "❌ تحديد العدد لصاحب الروم أو الإدارة فقط.", ephemeral=True)
        await interaction.response.send_message(
            "اختار أقصى عدد:", ephemeral=True,
            view=TempVoiceLimitView(ch.id))

    @discord.ui.button(label="👑 استلام الملكية | Claim", style=discord.ButtonStyle.success,
                       custom_id="tv_claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        """متاح لأي حد جوه الروم — بس لو صاحب الروم الأصلي خرج."""
        ch = await self._resolve_channel(interaction)
        if ch is None:
            return
        member = interaction.user
        if not isinstance(member, discord.Member) or not member.voice or \
                member.voice.channel != ch:
            return await interaction.response.send_message(
                "❌ لازم تكون داخل الروم الأول.", ephemeral=True)
        # الملكية بتنتقل لو الأصل مش موجود
        row = _db.execute("SELECT owner_id FROM temp_voices WHERE channel_id=?",
                          (ch.id,)).fetchone()
        old_owner = interaction.guild.get_member(row[0]) if row else None
        if old_owner and old_owner.voice and old_owner.voice.channel == ch:
            return await interaction.response.send_message(
                "❌ صاحب الروم لسه موجود جواه.", ephemeral=True)
        _db.execute("UPDATE temp_voices SET owner_id=? WHERE channel_id=?",
                    (member.id, ch.id))
        _db.commit()
        await _tv_sync_overwrites(ch, reason="claim ownership")
        await interaction.response.send_message(
            f"👑 {member.mention} استلم ملكية الروم!", ephemeral=True)

    @discord.ui.button(label="↔️ نقل عضو | Move", style=discord.ButtonStyle.secondary,
                       custom_id="tv_move")
    async def move_member(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        ch = await self._resolve_channel(interaction)
        if ch is None:
            return
        owner_id = self.owner_id or self._owner_of(ch.id)
        if not self._is_manager(interaction, owner_id):
            return await interaction.response.send_message(
                "❌ النقل لصاحب الروم أو الإدارة فقط.", ephemeral=True)
        await interaction.response.send_message(
            "↔️ اختار **العضو** الأول، وبعدين **الروم الوجهة**، وضغط انقل:",
            ephemeral=True, view=TempVoiceMoveView(ch))


class TempVoiceMoveView(_SafeView):
    """↔️ نقل عضو من روم لروم — stateless بيشتغل من الـ selects."""

    def __init__(self, ch: discord.VoiceChannel):
        super().__init__(timeout=90)
        self.ch = ch
        self.member_id = 0
        self.target_id = 0
        members = [m for m in ch.members if not m.bot][:25]
        m_opts = [discord.SelectOption(label=(m.display_name or m.name)[:100],
                                          value=str(m.id), emoji="👤")
                  for m in members] or [discord.SelectOption(label="مفيش حد في الروم",
                                                               value="0", emoji="💤")]
        ms = discord.ui.Select(placeholder="👤 اختار العضو اللي هينتقل",
                               options=m_opts, custom_id="tvm_member", row=0)
        ms.callback = self._pick_member
        self._member_sel = ms
        self.add_item(ms)
        v_opts = [discord.SelectOption(label=v.name[:100], value=str(v.id),
                                          emoji="🔊")
                  for v in ch.guild.voice_channels if v.id != ch.id][:25] or \
                 [discord.SelectOption(label="مفيش رومات تانية", value="0",
                                       emoji="🚫")]
        vs = discord.ui.Select(placeholder="🎯 اختار الروم الوجهة",
                               options=v_opts, custom_id="tvm_target", row=1)
        vs.callback = self._pick_target
        self._target_sel = vs
        self.add_item(vs)

    async def _pick_member(self, interaction: discord.Interaction):
        val = int((self._member_sel.values[0] if self._member_sel.values else "0") or 0)
        if not val:
            return await interaction.response.send_message("مفيش أعضاء في الروم دلوقتي.",
                                                           ephemeral=True)
        self.member_id = val
        m = interaction.guild.get_member(val)
        await interaction.response.send_message(
            f"👤 اختارت: **{m.display_name if m else val}** — دلوقت اختار الوجهة.",
            ephemeral=True)

    async def _pick_target(self, interaction: discord.Interaction):
        val = int((self._target_sel.values[0] if self._target_sel.values else "0") or 0)
        if not val:
            return await interaction.response.send_message("اختار روم صوتي صحيح.",
                                                           ephemeral=True)
        self.target_id = val
        ch = interaction.guild.get_channel(val)
        await interaction.response.send_message(
            f"🎯 الوجهة: **{ch.name if ch else val}** — اضغط زر النقل.",
            ephemeral=True)

    @discord.ui.button(label="↔️ انقله دلوقتي", style=discord.ButtonStyle.primary,
                       custom_id="tvm_go", row=2)
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.member_id or not self.target_id:
            return await interaction.response.send_message(
                "اختار العضو الأول والوجهة الأول.", ephemeral=True)
        member = interaction.guild.get_member(self.member_id)
        target = interaction.guild.get_channel(self.target_id)
        if member is None or not isinstance(target, discord.VoiceChannel):
            return await interaction.response.send_message(
                "❌ العضو أو الروم مش موجودين.", ephemeral=True)
        if member.voice is None or member.voice.channel != self.ch:
            return await interaction.response.send_message(
                "❌ العضو مش في الروم الأصلي دلوقتي.", ephemeral=True)
        try:
            await member.move_to(target, reason=f"نقل بواسطة {interaction.user}")
        except Exception as e:
            return await interaction.response.send_message(f"❌ مقدرتش أنقله: {e}",
                                                           ephemeral=True)
        await interaction.response.send_message(
            f"✅ {member.mention} اتنقل لـ {target.mention} بنجاح!", ephemeral=True)
        self.stop()


class TempVoiceLimitView(_SafeView):
    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = channel_id

    @discord.ui.button(label="2", style=discord.ButtonStyle.secondary)
    async def l2(self, i, b):
        await self._set(i, 2)

    @discord.ui.button(label="4", style=discord.ButtonStyle.secondary)
    async def l4(self, i, b):
        await self._set(i, 4)

    @discord.ui.button(label="5", style=discord.ButtonStyle.secondary)
    async def l5(self, i, b):
        await self._set(i, 5)

    @discord.ui.button(label="10", style=discord.ButtonStyle.secondary)
    async def l10(self, i, b):
        await self._set(i, 10)

    async def _set(self, interaction, n):
        ch = interaction.guild.get_channel(self.channel_id)
        if ch is None:
            return await interaction.response.send_message("❌ مش موجود.", ephemeral=True)
        await ch.edit(user_limit=n, reason="temp voice limit")
        await _tv_sync_overwrites(ch, reason="temp voice limit chat sync")
        await interaction.response.send_message(f"👥 العدد: {n}", ephemeral=True)
        self.stop()


@tasks.loop(seconds=30)
async def temp_voice_cleanup():
    """بيمسح الروم المؤقت أول ما يفضى."""
    if not _AUTO_ROOM_CLEANUP_ENABLED:
        return
    try:
        now = time.time()
        rows = _db.execute("SELECT guild_id, channel_id, created_at FROM temp_voices").fetchall()
        for gid, cid, created in rows:
            try:
                if now - created < 10:      # تأخير أمان بعد الإنشاء
                    continue
                guild = bot.get_guild(gid)
                if guild is None:
                    continue
                ch = guild.get_channel(cid)
                if ch is None:
                    _db.execute("DELETE FROM temp_voices WHERE channel_id=?", (cid,))
                    _db.commit()
                    continue
                humans = [m for m in ch.members if not m.bot]
                if not humans:
                    try:
                        await ch.delete(reason="فويس مؤقت فاضي")
                    except Exception:
                        pass
                    _db.execute("DELETE FROM temp_voices WHERE channel_id=?", (cid,))
                    _db.commit()
            except Exception as ex:
                print(f"[temp-voice-cleanup] {cid}: {ex}")
    except Exception as ex:
        print(f"[temp-voice-cleanup] {ex}")


@temp_voice_cleanup.before_loop
async def _before_tvc():
    await bot.wait_until_ready()


# ══════════════════════ الروومات الذكية للألعاب ══════════════════════
# روم كاملة (شات + فويسين) تتولد بالضغطة باسم اللعبة وأيقونتها، مع:
# كارت حي بيتحدث لوحده • إعلان تلقائي في LFG بتاعة اللعبة يجمع اللاعبين
# • لوحة تحكم كاملة للمالك • استلام الملكية لو المالك مشي • ملخص للإدارة
# • حذف تلقائي أول ما الفويس يفضى — صفر رومات مهجورة.

SR_COOLDOWN = {}       # (guild_id, user_id) -> آخر إنشاء
SR_CARD_DEBOUNCE = {}  # (guild_id, cat_id) -> آخر تحديث للكارت
SR_PENDING = {}        # (guild_id, cat_id) -> تحديث مؤجل في الطريق
SR_JOINED = set()      # الروومات اللي حد دخل فويسها قبل كده
SR_OWNER_GONE = set()  # الروومات اللي المالك مشي ولسه فيها ناس


def _sr_row(category_id: int):
    row = _db.execute(
        "SELECT guild_id, category_id, chat_id, voice_ids, owner_id, kind, "
        "game, limit_n, locked, peak, card_id, created_at "
        "FROM smart_rooms WHERE category_id=?", (category_id,)).fetchone()
    if row is None:
        return None
    try:
        voice_ids = json.loads(row[3])
    except Exception:
        voice_ids = []
    if not isinstance(voice_ids, list):
        voice_ids = []
    return {"guild_id": row[0], "category_id": row[1], "chat_id": row[2],
            "voice_ids": voice_ids, "owner_id": row[4], "kind": row[5],
            "game": row[6], "limit_n": row[7], "locked": bool(row[8]),
            "peak": row[9], "card_id": row[10], "created_at": row[11]}


def _sr_by_chat(chat_id: int):
    row = _db.execute("SELECT category_id FROM smart_rooms WHERE chat_id=?",
                      (chat_id,)).fetchone()
    return _sr_row(row[0]) if row else None


def _sr_by_voice(voice_id: int, guild_id: int = None):
    if guild_id is not None:
        rows = _db.execute(
            "SELECT category_id, voice_ids FROM smart_rooms WHERE guild_id=?",
            (guild_id,)).fetchall()
    else:
        rows = _db.execute(
            "SELECT category_id, voice_ids FROM smart_rooms").fetchall()
    for cat_id, vjson in rows:
        try:
            if voice_id in json.loads(vjson):
                return _sr_row(cat_id)
        except Exception:
            continue
    return None


def _sr_save(room: dict):
    _db.execute(
        "INSERT OR REPLACE INTO smart_rooms (guild_id, category_id, chat_id, "
        "voice_ids, owner_id, kind, game, limit_n, locked, peak, card_id, "
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (room["guild_id"], room["category_id"], room["chat_id"],
         json.dumps(room["voice_ids"]), room["owner_id"], room["kind"],
         room["game"], room["limit_n"], int(room["locked"]), room["peak"],
         room["card_id"], room["created_at"]))
    _db.commit()


def _sr_delete(category_id: int):
    _db.execute("DELETE FROM smart_rooms WHERE category_id=?", (category_id,))
    _db.commit()


def _sr_names(kind: str, game_tuple=None):
    """(اسم التصنيف، اسم الشات، أساس اسم الفويس، عنوان الروم)."""
    if kind == "game":
        e, gn = game_tuple or ("🎮", "Other")
        return (f"{e}│{gn} ⏳",
                f"chat-{gn.lower().replace(' ', '-')}",
                gn, f"{e} {gn}")
    icon, ar, en = C.SMART_HANGOUT if kind == "hangout" else C.SMART_CINEMA
    slug = "hangout" if kind == "hangout" else "cinema"
    return (f"{icon}│{ar}｜{en} ⏳", f"{slug}-chat", ar,
            f"{icon} {ar} | {en}")


def _sr_title(room: dict) -> str:
    return room["game"] or _sr_names(room["kind"])[3]


def _sr_voices(room: dict) -> list:
    guild = bot.get_guild(room["guild_id"])
    if guild is None:
        return []
    out = []
    for vid in room["voice_ids"]:
        ch = guild.get_channel(vid)
        if isinstance(ch, discord.VoiceChannel):
            out.append(ch)
    return out


def _sr_in_voice(room: dict) -> list:
    """الأعضاء البشر داخل فويسات الروم دلوقتي."""
    seen, out = set(), []
    for vc in _sr_voices(room):
        for m in vc.members:
            if not m.bot and m.id not in seen:
                seen.add(m.id)
                out.append(m)
    return out


def _sr_owner_overwrite() -> discord.PermissionOverwrite:
    # بدون manage_channels / move_members / mute_members الخام (منع إنشاء رومات أو كتم الإدارة)
    return ov(view_channel=True, send_messages=True, read_message_history=True,
              connect=True, speak=True, stream=True, manage_messages=True)


def _sr_color(room: dict) -> int:
    return {"game": 0x3498DB, "hangout": 0x2ECC71}.get(room["kind"], 0xE67E22)


def _sr_card_embed(room: dict) -> discord.Embed:
    """الكارت الحي — بيتحدث لوحده مع كل دخول وخروج."""
    voices = _sr_voices(room)
    inside = _sr_in_voice(room)
    cap = room["limit_n"] * max(1, len(voices))
    live = f"{len(inside)}/{cap}" if cap else str(len(inside))
    names = "، ".join(m.display_name for m in inside[:12]) or \
        "لا أحد لسه | Nobody yet"
    e = discord.Embed(title=f"⏳ روم «{_sr_title(room)}» | Smart Room",
                      color=_sr_color(room), timestamp=discord.utils.utcnow())
    e.description = (
        "روم مؤقتة — الحذف التلقائي متوقف للمراجعة.\n"
        "*Temporary room — automatic cleanup is disabled for review.*")
    e.add_field(name="👑 المالك | Owner", value=f"<@{room['owner_id']}>")
    e.add_field(name="👥 الحد لكل فويس | Limit",
                value="بلا حدود | Unlimited" if not room["limit_n"]
                else f"{room['limit_n']} أعضاء")
    e.add_field(name="🟢 الفويس الآن | Live", value=live)
    e.add_field(name="🔊 اللي جوه | In voice", value=names, inline=False)
    e.add_field(name="🔥 الذروة | Peak", value=str(room["peak"]))
    e.set_footer(text="🎛️ التحكم للمالك — 👑 استلم الملكية لو المالك مشي | "
                      "Owner controls — claim it if the owner left")
    return e


def _sr_panel_embed(room: dict) -> discord.Embed:
    inside = _sr_in_voice(room)
    state = "🔒 مقفولة" if room["locked"] else "🔓 مفتوحة للجميع"
    return discord.Embed(
        title=f"🎛️ تحكم روم «{_sr_title(room)}» | Room controls",
        description=(
            f"👑 المالك: <@{room['owner_id']}>\n"
            f"🟢 في الفويس دلوقتي: {len(inside)} — 🔥 الذروة: {room['peak']}\n"
            f"👥 الحد لكل فويس: {room['limit_n'] or 'بلا حدود'}\n"
            f"الحالة: {state}\n\n"
            "⏳ الحذف التلقائي متوقف للمراجعة؛ استخدم التحكم اليدوي بحذر."),
        color=_sr_color(room))


def sr_panel_embed() -> discord.Embed:
    """لوحة مصنع الروومات في روم الإنشاء."""
    return discord.Embed(
        title="🎮 مصنع الروومات الذكية | Smart Room Factory",
        description=(
            "**اضغط الزر واختار نوع الروم:**\n"
            "• 🎮 **روم لعب** — بتتعمل باسم اللعبة وأيقونتها: شات + فويسين "
            "بحد السكواد الصح + إعلان تلقائي في روم البحث عن فريق يجمع اللاعبين\n"
            "• 💬 **دردشة وتجمّع (Hangout)** — روم دردشة وصوت لأي تجمع\n"
            "• 🎬 **سينما** — تتفرجوا على بث أو فيلم مع بعض\n"
            "• 👑 أنت المالك: قفل • اسم • حد • طرد • تسليم • حذف\n"
            "• ⏳ الحذف التلقائي متوقف للمراجعة\n"
            "───────────────\n"
            "**EN:** press the button → 🎮 Game / 💬 Hangout / 🎬 Cinema.\n"
            "Game rooms get a squad-sized setup + auto Find Team shoutout.\n"
            "Automatic room cleanup is disabled for review."),
        color=0x9B59B6, timestamp=discord.utils.utcnow())


async def create_smart_room(guild: discord.Guild, owner: discord.Member,
                            kind: str, game_tuple=None):
    """إنشاء روم ذكية كاملة — يرجع (room أو None، رسالة خطأ)."""
    inflight_key = ("sr", guild.id, owner.id)
    if inflight_key in _USER_CREATE_INFLIGHT:
        return None, "جاري إنشاء رومك دلوقتي بالفعل — استنى لحظة."
    _USER_CREATE_INFLIGHT.add(inflight_key)
    try:
        return await _create_smart_room_inner(guild, owner, kind, game_tuple)
    finally:
        _USER_CREATE_INFLIGHT.discard(inflight_key)


async def _create_smart_room_inner(guild: discord.Guild, owner: discord.Member,
                                   kind: str, game_tuple=None):
    now = time.time()
    # ── حواجز الذكاء ضد الفوضى ──
    last = SR_COOLDOWN.get((guild.id, owner.id), 0)
    if now - last < C.SMART_COOLDOWN:
        return None, (f"استنى {C.SMART_COOLDOWN - int(now - last)} ثانية "
                      "بين كل روم والتانية.")
    n_own = _db.execute(
        "SELECT COUNT(*) FROM smart_rooms WHERE guild_id=? AND owner_id=?",
        (guild.id, owner.id)).fetchone()[0]
    if n_own >= C.SMART_MAX_PER_OWNER:
        return None, ("عندك روم ذكية شغالة أصلًا — افتحها بـ `/myroom` "
                      "وامسحها بـ 🗑️ الأول.")
    n_all = _db.execute("SELECT COUNT(*) FROM smart_rooms WHERE guild_id=?",
                        (guild.id,)).fetchone()[0]
    if n_all >= C.SMART_MAX_ACTIVE:
        return None, (f"السيرفر مليان الروومات دلوقتي ({C.SMART_MAX_ACTIVE}) "
                      "— استنى واحدة تفضى.")

    cat_name, chat_name, voice_base, title = _sr_names(kind, game_tuple)
    v_role = get_role(guild, C.VERIFIED_ROLE)
    ows = {guild.default_role: ov(view_channel=False)}
    if v_role:
        ows[v_role] = ov(view_channel=True, send_messages=True,
                         read_message_history=True, connect=True, speak=True,
                         stream=True)
    ows[owner] = _sr_owner_overwrite()
    ows.update(staff_ows(guild))

    # التصنيف بيقع بعد منطقة الصوت مباشرة
    pos = None
    vcat = discord.utils.get(guild.categories, name=C.CAT_VOICE)
    if vcat:
        pos = vcat.position + 1
    try:
        cat = await guild.create_category(cat_name, overwrites=ows,
                                          reason=f"روم ذكية — {owner.display_name}")
    except Exception as ex:
        return None, f"مقدرتش أعمل تصنيف الروم: {ex}"
    if pos is not None:
        try:
            await cat.edit(position=pos, reason="ترتيب الرومات الذكية")
        except Exception:
            pass

    try:
        chat = await cat.create_text_channel(
            chat_name,
            topic=(f"⏳ روم مؤقتة للـ {title} — بتتحذف لو الفويس فضى | "
                   f"Temporary room for {title}"),
            reason="روم ذكية")
        limit = 0
        if kind == "game" and game_tuple:
            limit = C.SMART_GAME_SQUADS.get(game_tuple[1], 0)
        v1 = await cat.create_voice_channel(
            f"🔊・{voice_base} 1", user_limit=limit or None, reason="روم ذكية")
        v2 = await cat.create_voice_channel(
            f"🔊・{voice_base} 2", user_limit=limit or None, reason="روم ذكية")
    except Exception as ex:
        for ch in [c for c in (locals().get("chat"), locals().get("v1"),
                               locals().get("v2")) if c]:
            try:
                await ch.delete(reason="تراجع إنشاء الروم")
            except Exception:
                pass
        try:
            await cat.delete(reason="تراجع إنشاء الروم")
        except Exception:
            pass
        return None, f"مقدرتش أعمل رومات الروم: {ex}"

    room = {"guild_id": guild.id, "category_id": cat.id, "chat_id": chat.id,
            "voice_ids": [v1.id, v2.id], "owner_id": owner.id, "kind": kind,
            "game": title, "limit_n": limit, "locked": False, "peak": 0,
            "card_id": 0, "created_at": now}
    _sr_save(room)

    # كارت الروم الحي — stateless من قاعدة البيانات، بيشتغل بعد أي restart
    try:
        card = await chat.send(embed=_sr_card_embed(room), view=SmartCardView())
        room["card_id"] = card.id
        _sr_save(room)
    except Exception:
        pass
    try:
        await chat.send(
            f"🎮 **روم «{title}» جاهزة!** | Room is live!\n"
            f"👑 {owner.mention} أنت المالك — عدّل كل حاجة من زر "
            f"**🎛️ التحكم** في الكارت فوق.\n"
            "⏳ الحذف التلقائي متوقف للمراجعة | Automatic cleanup disabled.")
    except Exception:
        pass
    SR_COOLDOWN[(guild.id, owner.id)] = now

    # تم إلغاء روم البحث عن فريق — اللاعب يفتح رومه وينتظر أصحابه مباشرة دون إعلان إضافي
    return room, ""


async def _sr_announce_lfg(guild: discord.Guild, room: dict,
                           game_tuple, owner: discord.Member):
    e, gn = game_tuple
    lfg = None
    gcat = discord.utils.get(guild.categories, name=f"{e} {gn}")
    if gcat is not None:
        lfg = discord.utils.get(gcat.text_channels, name=C.GCH_LFG)
    if lfg is None:
        # الوضع الموحد الافتراضي (CAT_GAMING → GAM_LFG)
        lfg = discord.utils.get(guild.text_channels, name=C.GAM_LFG)
    if lfg is None:
        return
    role = get_role(guild, C.game_role_name(e, gn))
    chat = guild.get_channel(room["chat_id"])
    try:
        await lfg.send(
            content=(f"{role.mention} " if role else "") +
                    f"🎮 سكواد **{gn}** جديد بيتكوّن دلوقتي!",
            embed=discord.Embed(
                title=f"🎮 روم {gn} فتحت أبوابها | {gn} room is open",
                description=(
                    f"👑 المالك: {owner.mention}\n"
                    f"👥 الحد لكل فويس: {room['limit_n'] or 'بلا حدود'}\n"
                    f"🕒 فتحت: {C.discord_ts_full(room['created_at'])}\n" +
                    (f"⬅️ ادخل من {chat.mention}" if chat else "")),
                color=0x3498DB, timestamp=discord.utils.utcnow()))
    except Exception:
        pass


async def delete_smart_room(room: dict, reason: str = "الفويس فضى"):
    """Delete only verified recorded resources; preserve records on uncertainty."""
    guild = bot.get_guild(room["guild_id"])
    if guild is None:
        return False
    cat = guild.get_channel(room["category_id"])
    if (not isinstance(cat, discord.CategoryChannel)
            or getattr(getattr(cat, "guild", None), "id", None) != guild.id):
        return False
    ids = [*room["voice_ids"], room["chat_id"]]
    if (not ids or len(ids) != len(set(ids))
            or {channel.id for channel in cat.channels} != set(ids)):
        return False
    channels = [guild.get_channel(channel_id) for channel_id in ids]
    if (any(not isinstance(channel, discord.VoiceChannel) for channel in channels[:-1])
            or not isinstance(channels[-1], discord.TextChannel)
            or any(getattr(channel, "category_id", None) != cat.id
                   or getattr(getattr(channel, "guild", None), "id", None) != guild.id
                   for channel in channels)):
        return False
    # No extra channel is ever deleted merely because it is in the category.
    # A partial or uncertain network outcome keeps the SQLite record for review.
    for channel in channels:
        try:
            await channel.delete(reason=f"روم ذكية: {reason}")
        except (discord.HTTPException, OSError):
            log.warning("Smart room deletion requires review")
            return False
    if any(channel.id not in set(ids) for channel in cat.channels):
        return False
    try:
        await cat.delete(reason=f"روم ذكية: {reason}")
    except (discord.HTTPException, OSError):
        log.warning("Smart room category deletion requires review")
        return False
    try:
        _sr_delete(room["category_id"])
    except sqlite3.Error:
        log.exception("Smart room deletion record requires review")
        return False
    SR_OWNER_GONE.discard(room["category_id"])
    dur = max(1, int(time.time() - room["created_at"]))
    await _send_server_log(
        guild, "🗑️ روم ذكية اتقفلت | Smart room closed",
        f"الروم: **{_sr_title(room)}**\n"
        f"👑 المالك: <@{room['owner_id']}>\n"
        f"⏱️ عاشت: {dur // 60} دقيقة و{dur % 60} ثانية\n"
        f"🔥 الذروة: {room['peak']} عضو\n"
        f"السبب: {reason}", 0x95A5A6)

    return True


async def sr_update_card(room: dict, force: bool = False):
    """تحديث الكارت الحي — مع debounce عشان موجة الانضمامات ما تضغطش الرسايل."""
    key = (room["guild_id"], room["category_id"])
    now = time.time()
    if not force and now - SR_CARD_DEBOUNCE.get(key, 0) < 2:
        if not SR_PENDING.get(key):
            SR_PENDING[key] = True

            async def _later():
                await asyncio.sleep(3)
                if SR_PENDING.get(key):
                    SR_PENDING[key] = False
                    fresh = _sr_row(room["category_id"])
                    if fresh:
                        await sr_update_card(fresh, force=True)

            asyncio.create_task(_later())
        return
    SR_CARD_DEBOUNCE[key] = now
    guild = bot.get_guild(room["guild_id"])
    if guild is None or not room["card_id"]:
        return
    chat = guild.get_channel(room["chat_id"])
    if not isinstance(chat, discord.TextChannel):
        return
    try:
        msg = await chat.fetch_message(room["card_id"])
    except Exception:
        return
    try:
        await msg.edit(embed=_sr_card_embed(room))
    except Exception:
        pass


async def _sr_transfer(guild: discord.Guild, room: dict,
                       new_owner: discord.Member):
    """نقل الملكية: صلاحيات + قاعدة بيانات + كارت + إعلان."""
    cat = guild.get_channel(room["category_id"])
    old_id = room["owner_id"]
    if isinstance(cat, discord.CategoryChannel):
        try:
            ows = {k: v for k, v in cat.overwrites.items()
                   if not (isinstance(k, discord.Member) and k.id == old_id)}
            ows[new_owner] = _sr_owner_overwrite()
            await cat.edit(overwrites=ows, reason="نقل ملكية الروم")
        except Exception:
            pass
    room["owner_id"] = new_owner.id
    _sr_save(room)
    SR_OWNER_GONE.discard(room["category_id"])
    await sr_update_card(room, force=True)
    chat = guild.get_channel(room["chat_id"])
    if chat:
        try:
            await chat.send(f"👑 {new_owner.mention} بقى **مالك الروم** | "
                            f"new room owner!")
        except Exception:
            pass

def _sr_wizard_embed() -> discord.Embed:
    return discord.Embed(
        title="🧞 مصنع الروومات | Room Wizard",
        description=(
            "اختار **نوع الروم** من القائمة تحت:\n"
            "• 🎮 **روم لعب** — بتتعمل باسم اللعبة وأيقونتها: شات + فويسين "
            "بحد السكواد الصح + إعلان تلقائي يجمع اللاعبين\n"
            "• 💬 **دردشة وتجمّع (Hangout)** — روم دردشة وصوت لأي تجمع\n"
            "• 🎬 **سينما** — مشاهدة جماعية مع بعض\n"
            "⏳ الحذف التلقائي متوقف للمراجعة.\n"
            "───────────────\n"
            "**EN:** pick a type — game rooms get a full squad setup "
            "with squad-sized voice limits. Automatic cleanup is disabled."),
        color=0x9B59B6)


def _sr_game_embed() -> discord.Embed:
    return discord.Embed(
        title="🎮 هتلعب إيه؟ | Pick your game",
        description=(
            "الروم بتتعمل باسم اللعبة وأيقونتها، وحد السكواد الصح "
            "للعبة بيتحدد تلقائيًا.\n"
            "لعبة مش موجودة؟ اختار **🎲 Other**.\n"
            "*The room takes the game's name & icon with the right "
            "squad size — pick 🎲 Other for anything else.*"),
        color=0x9B59B6)


class SmartRoomCreateView(_SafeView):
    """اللوحة الثابتة في روم «اعمل رومك» — زر واحد يفتح المعالج."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🎮 إنشاء روم | Create Room",
                       style=discord.ButtonStyle.success, custom_id="sr_new")
    async def open_wizard(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        member = interaction.user
        if not isinstance(member, discord.Member):
            return await interaction.response.send_message(
                "للسيرفرات فقط.", ephemeral=True)
        v_role = get_role(interaction.guild, C.VERIFIED_ROLE)
        if v_role is None:
            return await interaction.response.send_message(
                "⚠️ السيرفر متجهزش — شغّل `/setup` الأول.", ephemeral=True)
        if v_role not in member.roles:
            return await interaction.response.send_message(
                "⚠️ فعّل عضويتك الأول من روم التفعيل.", ephemeral=True)
        n_own = _db.execute(
            "SELECT COUNT(*) FROM smart_rooms WHERE guild_id=? AND owner_id=?",
            (interaction.guild_id, member.id)).fetchone()[0]
        if n_own >= C.SMART_MAX_PER_OWNER:
            return await interaction.response.send_message(
                "🎮 عندك روم شغالة أصلًا — استخدمها أو افتحها بـ `/myroom` "
                "وامسحها الأول.", ephemeral=True)
        await interaction.response.send_message(embed=_sr_wizard_embed(),
                                                view=SmartWizardView(),
                                                ephemeral=True)


class SmartWizardView(_SafeView):
    """معالج الإنشاء: نوع → (لعبة) → إنشاء فوري + لوحة تحكم."""
    def __init__(self):
        super().__init__(timeout=180)
        self._add_type_select()

    def _add_type_select(self):
        sel = discord.ui.Select(
            placeholder="١) نوع الروم؟ | Room type",
            options=[
                discord.SelectOption(label="🎮 روم لعب | Game Room",
                                     value="game",
                                     description="شات + فويسين باسم لعبتك + إعلان تجميع فريق"),
                discord.SelectOption(label="💬 دردشة وتجمّع | Hangout",
                                     value="hangout",
                                     description="روم دردشة وصوت عامة"),
                discord.SelectOption(label="🎬 سينما | Cinema",
                                     value="cinema",
                                     description="مشاهدة جماعية مع بعض"),
            ], custom_id="srw_type")
        sel.callback = self._pick_type
        self.add_item(sel)

    def _add_game_select(self):
        opts = []
        for e, gn in C.GAMES:
            cap = C.SMART_GAME_SQUADS.get(gn, 0)
            opts.append(discord.SelectOption(
                label=f"{e} {gn}", value=f"{e}|{gn}",
                description=(f"حد السكواد: {cap}" if cap else "بلا حدود")))
        opts.append(discord.SelectOption(
            label="🎲 لعبة تانية | Other", value="other|Other",
            description="روم عامة لأي لعبة مش في القايمة"))
        sel = discord.ui.Select(placeholder="٢) هتلعب إيه؟ | Pick your game",
                                options=opts, custom_id="srw_game")
        sel.callback = self._pick_game
        self.add_item(sel)

    def _clear_selects(self):
        for item in list(self.children):
            if isinstance(item, discord.ui.Select):
                self.remove_item(item)

    async def _pick_type(self, interaction: discord.Interaction):
        kind = (interaction.data or {}).get("values", ["game"])[0]
        if kind == "game":
            self._clear_selects()
            self._add_game_select()
            await interaction.response.edit_message(embed=_sr_game_embed(),
                                                    view=self)
        else:
            await self._finish(interaction, kind, None)

    async def _pick_game(self, interaction: discord.Interaction):
        raw = (interaction.data or {}).get("values", ["other|Other"])[0]
        e, gn = raw.split("|", 1)
        await self._finish(interaction, "game", (e, gn))

    async def _finish(self, interaction: discord.Interaction,
                      kind: str, game_tuple):
        await interaction.response.edit_message(
            embed=discord.Embed(title="⏳ بيجهز الروم… | Building your room…",
                                color=0x9B59B6),
            view=None)
        room, err = await create_smart_room(interaction.guild,
                                            interaction.user, kind,
                                            game_tuple)
        if room is None:
            await interaction.followup.send(f"❌ {err}", ephemeral=True)
            self.stop()
            return
        guild = interaction.guild
        parts = []
        chat = guild.get_channel(room["chat_id"])
        if chat:
            parts.append(f"💬 {chat.mention}")
        for vid in room["voice_ids"]:
            vc = guild.get_channel(vid)
            if vc:
                parts.append(f"🔊 {vc.name}")
        limit_txt = "بلا حدود" if not room["limit_n"] \
            else f"{room['limit_n']} لكل فويس"
        e = discord.Embed(
            title=f"✅ اتعملت روم «{_sr_title(room)}» | Room created",
            description=(
                "\n".join(parts) +
                f"\n👥 الحد: {limit_txt}\n\n"
                "🎛️ **لوحة التحكم تحت** — قفل • اسم • حد • طرد • تسليم • حذف\n"
                "⏳ الحذف التلقائي متوقف للمراجعة."),
            color=_sr_color(room))
        await interaction.followup.send(
            embed=e, view=SmartOwnerPanelView(room["category_id"]),
            ephemeral=True)
        self.stop()


class SmartCardView(_SafeView):
    """كارت الروم الحي — stateless: الروم بتتقرا من قاعدة البيانات
    حسب روم الشات اللي الزر فيها، فبيشتغل بعد أي restart."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🎛️ التحكم | Controls", custom_id="sr_ctl",
                       style=discord.ButtonStyle.primary)
    async def controls(self, interaction: discord.Interaction,
                       button: discord.ui.Button):
        room = _sr_by_chat(interaction.channel_id)
        if room is None:
            return await interaction.response.send_message(
                "❌ الروم دي اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and \
                staff_level(interaction.user) < 3:
            return await interaction.response.send_message(
                "❌ لوحة التحكم لصاحب الروم بس | Owner only.", ephemeral=True)
        await interaction.response.send_message(
            embed=_sr_panel_embed(room),
            view=SmartOwnerPanelView(room["category_id"]), ephemeral=True)

    @discord.ui.button(label="👑 استلام الملكية | Claim", custom_id="sr_claim",
                       style=discord.ButtonStyle.success)
    async def claim(self, interaction: discord.Interaction,
                    button: discord.ui.Button):
        room = _sr_by_chat(interaction.channel_id)
        if room is None:
            return await interaction.response.send_message(
                "❌ الروم دي اتقفلت.", ephemeral=True)
        member = interaction.user
        if not isinstance(member, discord.Member) or not member.voice or \
                member.voice.channel.id not in room["voice_ids"]:
            return await interaction.response.send_message(
                "❌ لازم تكون جوه فويس الروم الأول.", ephemeral=True)
        if member.id == room["owner_id"]:
            return await interaction.response.send_message(
                "👑 أنت المالك أصلًا!", ephemeral=True)
        old = interaction.guild.get_member(room["owner_id"])
        if old and old.voice and old.voice.channel.id in room["voice_ids"]:
            return await interaction.response.send_message(
                "❌ المالك لسه موجود في الفويس.", ephemeral=True)
        await _sr_transfer(interaction.guild, room, member)
        await interaction.response.send_message(
            f"👑 {member.mention} استلم ملكية الروم — مبروك!",
            ephemeral=True)


class SmartOwnerPanelView(_SafeView):
    """لوحة المالك — ephemeral بسياق الروم (cat_id)، بتشتغل من أي مكان."""
    def __init__(self, cat_id: int):
        super().__init__(timeout=600)
        self.cat_id = cat_id

    async def _room(self, interaction: discord.Interaction):
        room = _sr_row(self.cat_id)
        if room is None:
            await interaction.response.send_message(
                "❌ الروم اتقفلت.", ephemeral=True)
            return None
        if interaction.user.id != room["owner_id"] and \
                staff_level(interaction.user) < 3:
            await interaction.response.send_message(
                "❌ لصاحب الروم فقط.", ephemeral=True)
            return None
        return room

    @discord.ui.button(label="🔒 قفل/فتح | Lock", custom_id="sro_lock", row=0,
                       style=discord.ButtonStyle.secondary)
    async def lock(self, interaction: discord.Interaction,
                   button: discord.ui.Button):
        room = await self._room(interaction)
        if room is None:
            return
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        v_role = get_role(guild, C.VERIFIED_ROLE)
        new_locked = not room["locked"]
        for vc in _sr_voices(room):
            try:
                if new_locked and v_role:
                    await vc.set_permissions(v_role, connect=False,
                                             reason="قفل روم ذكية")
                elif v_role:
                    await vc.set_permissions(v_role, overwrite=None,
                                             reason="فتح روم ذكية")
            except Exception:
                pass
        room["locked"] = new_locked
        _sr_save(room)
        await interaction.followup.send(
            "🔒 اتقفل الروم — محدش جديد يقدر يدخل." if new_locked
            else "🔓 اتفتحت الروم للجميع.", ephemeral=True)

    @discord.ui.button(label="👥 الحد | Limit", custom_id="sro_limit", row=0,
                       style=discord.ButtonStyle.secondary)
    async def limit(self, interaction: discord.Interaction,
                    button: discord.ui.Button):
        room = await self._room(interaction)
        if room is None:
            return
        await interaction.response.send_message(
            "👥 اختار الحد الجديد لكل فويس:", ephemeral=True,
            view=SmartLimitSelectView(room["category_id"]))

    @discord.ui.button(label="✏️ اسم | Rename", custom_id="sro_rename", row=0,
                       style=discord.ButtonStyle.primary)
    async def rename(self, interaction: discord.Interaction,
                     button: discord.ui.Button):
        room = await self._room(interaction)
        if room is None:
            return
        await interaction.response.send_modal(
            SmartRenameModal(room["category_id"]))

    @discord.ui.button(label="🚫 طرد | Kick", custom_id="sro_kick", row=0,
                       style=discord.ButtonStyle.secondary)
    async def kick(self, interaction: discord.Interaction,
                   button: discord.ui.Button):
        room = await self._room(interaction)
        if room is None:
            return
        await interaction.response.send_message(
            "🚫 اختار العضو اللي هيتطرد من الروم:", ephemeral=True,
            view=SmartKickSelectView(room["category_id"]))

    @discord.ui.button(label="👑 تسليم | Transfer", custom_id="sro_transfer",
                       style=discord.ButtonStyle.success, row=1)
    async def transfer(self, interaction: discord.Interaction,
                       button: discord.ui.Button):
        room = await self._room(interaction)
        if room is None:
            return
        await interaction.response.send_message(
            "👑 اختار العضو اللي هيبقى المالك:", ephemeral=True,
            view=SmartTransferSelectView(room["category_id"]))

    @discord.ui.button(label="🗑️ حذف | Delete", custom_id="sro_delete",
                       style=discord.ButtonStyle.danger, row=1)
    async def delete(self, interaction: discord.Interaction,
                     button: discord.ui.Button):
        room = await self._room(interaction)
        if room is None:
            return
        await interaction.response.defer(ephemeral=True)
        deleted = await delete_smart_room(
            room, reason=f"حذف يدوي بواسطة {interaction.user.display_name}")
        if not deleted:
            return await interaction.followup.send(
                "⚠️ الإغلاق غير مكتمل أو غير مؤكد؛ السجل يحتاج مراجعة | Review required.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.followup.send(
            "🗑️ اتمسحت الروم وقنواتها المسجلة | Recorded room closed.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
        self.stop()


class SmartLimitSelectView(_SafeView):
    def __init__(self, cat_id: int):
        super().__init__(timeout=60)
        self.cat_id = cat_id
        opts = [discord.SelectOption(label=str(n), value=str(n), emoji="👥")
                for n in (2, 3, 4, 5, 6, 8, 10)]
        opts.append(discord.SelectOption(label="بلا حدود | Unlimited",
                                         value="0", emoji="♾️"))
        sel = discord.ui.Select(placeholder="الحد الجديد", options=opts,
                                custom_id="srl_limit")
        sel.callback = self._pick
        self.add_item(sel)

    async def _pick(self, interaction: discord.Interaction):
        room = _sr_row(self.cat_id)
        if room is None:
            return await interaction.response.send_message(
                "❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and \
                staff_level(interaction.user) < 3:
            return await interaction.response.send_message(
                "❌ لصاحب الروم أو الإدارة فقط.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        n = int((interaction.data or {}).get("values", ["0"])[0])
        for vc in _sr_voices(room):
            try:
                await vc.edit(user_limit=n or None, reason="حد روم ذكية")
            except Exception:
                pass
        room["limit_n"] = n
        _sr_save(room)
        await interaction.followup.send(
            f"👥 الحد بقى {n or 'بلا حدود'} لكل فويس.", ephemeral=True)
        self.stop()


class SmartKickSelectView(_SafeView):
    def __init__(self, cat_id: int):
        super().__init__(timeout=60)
        self.cat_id = cat_id
        usel = discord.ui.UserSelect(placeholder="🚫 العضو المطرود",
                                     custom_id="srk_user")
        usel.callback = self._pick
        self.add_item(usel)

    async def _pick(self, interaction: discord.Interaction):
        room = _sr_row(self.cat_id)
        if room is None:
            return await interaction.response.send_message(
                "❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and \
                staff_level(interaction.user) < 3:
            return await interaction.response.send_message(
                "❌ لصاحب الروم أو الإدارة فقط.", ephemeral=True)
        uid = int((interaction.data or {}).get("values", ["0"])[0])
        if uid == room["owner_id"]:
            return await interaction.response.send_message(
                "❌ ده المالك نفسه!", ephemeral=True)
        member = interaction.guild.get_member(uid)
        if member is None:
            return await interaction.response.send_message(
                "❌ مش موجود في السيرفر.", ephemeral=True)
        if _is_exempt(interaction.guild, member) or staff_level(member) >= 2:
            return await interaction.response.send_message(
                "❌ ممنوع طرد أحد أعضاء الإدارة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        cat = interaction.guild.get_channel(room["category_id"])
        try:
            # فصل الصوت فقط لو العضو فعلًا جوه فويس الروم دي (منع فصل أي حد في روم تانية)
            if member.voice and member.voice.channel and \
                    member.voice.channel.id in room["voice_ids"]:
                await member.move_to(None, reason="طرد من روم ذكية")
        except Exception:
            pass
        try:
            if isinstance(cat, discord.CategoryChannel):
                await cat.set_permissions(member, view_channel=False,
                                          reason="طرد من روم ذكية")
        except Exception:
            pass
        await interaction.followup.send(
            f"🚫 {member.display_name} اتطرد من الروم.", ephemeral=True)
        self.stop()


class SmartTransferSelectView(_SafeView):
    def __init__(self, cat_id: int):
        super().__init__(timeout=60)
        self.cat_id = cat_id
        usel = discord.ui.UserSelect(placeholder="👑 المالك الجديد",
                                     custom_id="srt_user")
        usel.callback = self._pick
        self.add_item(usel)

    async def _pick(self, interaction: discord.Interaction):
        room = _sr_row(self.cat_id)
        if room is None:
            return await interaction.response.send_message(
                "❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and \
                staff_level(interaction.user) < 3:
            return await interaction.response.send_message(
                "❌ لصاحب الروم أو الإدارة فقط.", ephemeral=True)
        uid = int((interaction.data or {}).get("values", ["0"])[0])
        member = interaction.guild.get_member(uid)
        if member is None or member.bot:
            return await interaction.response.send_message(
                "❌ اختار عضو حقيقي.", ephemeral=True)
        if uid == room["owner_id"]:
            return await interaction.response.send_message(
                "👑 ده المالك أصلًا.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        await _sr_transfer(interaction.guild, room, member)
        await interaction.followup.send(
            f"👑 الملكية اتسلمت لـ {member.display_name}.", ephemeral=True)
        self.stop()


class SmartRenameModal(_SafeModal, title="✏️ اسم الروم الجديد"):
    new_name = discord.ui.Label(text="الاسم (للتصنيف والفويسين)", component=discord.ui.TextInput(
                                    max_length=30))

    def __init__(self, cat_id: int):
        super().__init__()
        self.cat_id = cat_id

    async def on_submit(self, interaction: discord.Interaction):
        room = _sr_row(self.cat_id)
        if room is None:
            return await interaction.response.send_message(
                "❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and \
                staff_level(interaction.user) < 3:
            return await interaction.response.send_message(
                "❌ لصاحب الروم أو الإدارة فقط.", ephemeral=True)
        value = str(self.new_name.component.value).strip()
        if not value:
            return await interaction.response.send_message(
                "❌ الاسم فاضي.", ephemeral=True)
        if staff_level(interaction.user) < 3 and (
                profanity_hit(value) is not None or _has_blocked_link(value)):
            return await interaction.response.send_message(
                "❌ الاسم ده غير مسموح به.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        cat = guild.get_channel(room["category_id"])
        if isinstance(cat, discord.CategoryChannel):
            try:
                prefix = cat.name.split("│", 1)[0] if "│" in cat.name else "⏳"
                await cat.edit(name=f"{prefix}│{value} ⏳",
                               reason="تسمية روم ذكية")
            except Exception:
                pass
        for i, vid in enumerate(room["voice_ids"], start=1):
            vc = guild.get_channel(vid)
            if vc:
                try:
                    await vc.edit(name=f"🔊・{value} {i}",
                                  reason="تسمية روم ذكية")
                except Exception:
                    pass
        room["game"] = value
        _sr_save(room)
        await sr_update_card(room, force=True)
        await interaction.followup.send(
            f"✅ الروم اتسمّت «{value}».", ephemeral=True)


async def smart_owner_left_guild(member: discord.Member):
    """صاحب روم ساب السيرفر — تحديث الكارت + فتح باب الاستلام."""
    rows = _db.execute(
        "SELECT category_id FROM smart_rooms WHERE guild_id=? AND owner_id=?",
        (member.guild.id, member.id)).fetchall()
    for (cat_id,) in rows:
        room = _sr_row(cat_id)
        if room is None:
            continue
        await sr_update_card(room, force=True)
        if _sr_in_voice(room):
            cid = room["category_id"]
            if cid not in SR_OWNER_GONE:
                SR_OWNER_GONE.add(cid)
                chat = member.guild.get_channel(room["chat_id"])
                if chat:
                    try:
                        await chat.send(
                            "👑 **صاحب الروم ساب السيرفر!**\n"
                            "اللي عايز ياخدها يدوس زر **👑 استلام الملكية** "
                            "في كارت الروم فوق.\n"
                            "*Owner left — press **Claim** on the room card.*")
                    except Exception:
                        pass


async def smart_voice_track(member: discord.Member, before, after):
    """🧠 التتبع الذكي: كارت حي + ذروة + إشعار استلام + حذف فوري عند الفراغ."""
    guild = member.guild
    if guild is None:
        return
    left_room = _sr_by_voice(before.channel.id, guild.id) if before.channel else None
    right_room = _sr_by_voice(after.channel.id, guild.id) if after.channel else None
    same = (left_room is not None and right_room is not None and
            left_room["category_id"] == right_room["category_id"])
    # انضمام داخل الروم
    if right_room:
        SR_JOINED.add(right_room["category_id"])
        humans = _sr_in_voice(right_room)
        if len(humans) > right_room["peak"]:
            right_room["peak"] = len(humans)
            _sr_save(right_room)
        if right_room["owner_id"] == member.id:
            SR_OWNER_GONE.discard(right_room["category_id"])
        await sr_update_card(right_room)
    # خروج من الروم (مش انتقال بين فويسين ليها)
    if left_room and not same:
        await sr_update_card(left_room)
        if left_room["owner_id"] == member.id and _sr_in_voice(left_room):
            cid = left_room["category_id"]
            if cid not in SR_OWNER_GONE:
                SR_OWNER_GONE.add(cid)
                chat = guild.get_channel(left_room["chat_id"])
                if chat:
                    try:
                        await chat.send(
                            "👑 **المالك مشي والروم لسه فيها ناس!**\n"
                            "اللي عايز الملكية يدوس زر **👑 استلام الملكية** "
                            "في كارت الروم فوق.\n"
                            "*Owner left — press **Claim** on the room card.*")
                    except Exception:
                        pass
        # الحذف الفوري عند الفراغ — بجدولة قصيرة بدل انتظار الدورة
        if _AUTO_ROOM_CLEANUP_ENABLED and not _sr_in_voice(left_room):
            asyncio.create_task(_sr_sweep_empty(left_room["category_id"]))


async def _sr_sweep_empty(cat_id: int):
    if not _AUTO_ROOM_CLEANUP_ENABLED:
        return
    await asyncio.sleep(max(1, C.SMART_EMPTY_GRACE))
    room = _sr_row(cat_id)
    if not _AUTO_ROOM_CLEANUP_ENABLED or room is None or _sr_in_voice(room):
        return
    await delete_smart_room(room, reason="الفويس فضى — حذف تلقائي")


@tasks.loop(seconds=30)
async def smart_room_cleanup():
    """⏳ شبكة الأمان الدورية: روم فاضية = حذف فوري."""
    if not _AUTO_ROOM_CLEANUP_ENABLED:
        return
    try:
        now = time.time()
        rows = _db.execute("SELECT category_id FROM smart_rooms").fetchall()
        for (cat_id,) in rows:
            try:
                room = _sr_row(cat_id)
                if room is None:
                    continue
                if _sr_in_voice(room):
                    continue
                age = now - room["created_at"]
                if room["category_id"] in SR_JOINED:
                    # كانت شغالة — بتموت أول ما تفضى (بعد مهلة الأمان القصيرة)
                    if age >= C.SMART_EMPTY_GRACE:
                        await delete_smart_room(room,
                                                reason="الفويس فضى — حذف تلقائي")
                elif age >= C.SMART_MIN_LIFE:
                    # محدش دخلها خالص — بتتحذف عشان مفيش رومات مهجورة
                    await delete_smart_room(room,
                                            reason="محدش دخلها — حذف تلقائي")
            except Exception as ex:
                print(f"[smart-room-cleanup] {cat_id}: {ex}")
    except Exception as ex:
        print(f"[smart-room-cleanup] {ex}")


@smart_room_cleanup.before_loop
async def _before_smart_cleanup():
    await bot.wait_until_ready()


async def smart_reconcile(guild: discord.Guild):
    """إصلاح ذاتي بعد أي restart: تنظيف اليتيمة + حذف الفاضي + تحديث الكارت."""
    rows = _db.execute("SELECT category_id FROM smart_rooms WHERE guild_id=?",
                       (guild.id,)).fetchall()
    for (cat_id,) in rows:
        room = _sr_row(cat_id)
        if room is None:
            continue
        voices = _sr_voices(room)
        chat = guild.get_channel(room["chat_id"])
        cat = guild.get_channel(room["category_id"])
        if cat is None or not voices or \
                not isinstance(chat, discord.TextChannel):
            if not _AUTO_ROOM_CLEANUP_ENABLED:
                continue
            for ch in voices:
                try:
                    await ch.delete(reason="تنظيف روم ذكية يتيمة")
                except Exception:
                    pass
            if isinstance(chat, discord.TextChannel):
                try:
                    await chat.delete(reason="تنظيف روم ذكية يتيمة")
                except Exception:
                    pass
            if isinstance(cat, discord.CategoryChannel):
                try:
                    await cat.delete(reason="تنظيف روم ذكية يتيمة")
                except Exception:
                    pass
            _sr_delete(cat_id)
            continue
        if not _sr_in_voice(room):
            if _AUTO_ROOM_CLEANUP_ENABLED and time.time() - room["created_at"] >= C.SMART_MIN_LIFE:
                await delete_smart_room(room, reason="اتلقت فاضية بعد إعادة التشغيل")
        else:
            await sr_update_card(room, force=True)


# ══════════════════════ روومات الألعاب الذكية عند الطلب (Dynamic Game Rooms) ══════════════════════
# روم صوتي واحد بشاته المدمج مباشرة تحت قسم الألعاب (صفر زحمة تصنيفات):
# • 5 أوضاع: General (مفتوح) • Squad (بعدد اللعبة) • Trio (3) • Duo (2) • Solo (1 خاص)
# • حذف تلقائي بعد مهلة 10 ثوانٍ من خروج آخر لاعب (يمسح الصوت والشات وكل الرسايل + كارت النداء)
# • 8 ميزات ذكية: اكتشاف تلقائي للعبة + احترام حد 2/10د وتثبيت الاسم • استئذان Knock بكولداون
#   • سماح/بلوك مع حماية الإدارة • حالة الفويس الحيّة • نقل الملكية التلقائي لأقدم لاعب
#   • حفظ آخر روم (⚡ نفس آخر روم) • تبديل الوضع لحظيًا • نداء السكواد الذكي بكولداون + أنشطة ديسكورد

_GR_COOLDOWN: dict[tuple[int, int], float] = {}      # (guild_id, user_id) -> last_create_ts
_GR_KNOCK_CD: dict[tuple[int, int], float] = {}      # (requester_id, channel_id) -> last_knock_ts
_GR_CALL_CD: dict[tuple[int, int], float] = {}       # (guild_id, user_id) -> last_call_ts (كولداون 5 دقائق)
_GR_RENAME_TS: dict[int, list[float]] = {}           # channel_id -> [rename_timestamps in 10m]
_GR_JOIN_ORDER: dict[int, dict[int, float]] = {}     # channel_id -> {member_id: joined_ts}
_GR_DELETING: set[int] = set()
_GAME_CREATE_INFLIGHT: set[tuple[int, str]] = set()  # (guild_id, canonical_game)


def _gr_row(channel_id: int) -> dict | None:
    r = _db.execute(
        "SELECT channel_id, guild_id, owner_id, game, emoji, mode, limit_n, "
        "locked, name_pinned, status_text, panel_msg_id, lfg_msg_id, "
        "lfg_channel_id, permitted_ids, blocked_ids, peak, joined_ever, "
        "empty_since, created_at FROM game_rooms WHERE channel_id=?",
        (channel_id,)).fetchone()
    if r is None:
        return None
    try:
        perm = json.loads(r[13]) if r[13] else []
    except Exception:
        perm = []
    try:
        blk = json.loads(r[14]) if r[14] else []
    except Exception:
        blk = []
    return {
        "channel_id": r[0], "guild_id": r[1], "owner_id": r[2],
        "game": r[3], "emoji": r[4], "mode": r[5], "limit_n": r[6],
        "locked": bool(r[7]), "name_pinned": bool(r[8]),
        "status_text": r[9] or "", "panel_msg_id": r[10] or 0,
        "lfg_msg_id": r[11] or 0, "lfg_channel_id": r[12] or 0,
        "permitted_ids": [int(x) for x in perm if str(x).isdigit()],
        "blocked_ids": [int(x) for x in blk if str(x).isdigit()],
        "peak": r[15] or 0, "joined_ever": bool(r[16]),
        "empty_since": float(r[17] or 0), "created_at": float(r[18] or 0),
    }


def _gr_save(room: dict):
    _db.execute(
        "INSERT OR REPLACE INTO game_rooms "
        "(channel_id, guild_id, owner_id, game, emoji, mode, limit_n, "
        "locked, name_pinned, status_text, panel_msg_id, lfg_msg_id, "
        "lfg_channel_id, permitted_ids, blocked_ids, peak, joined_ever, "
        "empty_since, created_at) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (room["channel_id"], room["guild_id"], room["owner_id"],
         room["game"], room["emoji"], room["mode"], int(room["limit_n"]),
         int(room["locked"]), int(room["name_pinned"]), room["status_text"],
         int(room["panel_msg_id"]), int(room["lfg_msg_id"]),
         int(room["lfg_channel_id"]),
         json.dumps(room["permitted_ids"]), json.dumps(room["blocked_ids"]),
         int(room["peak"]), int(room["joined_ever"]),
         float(room["empty_since"]), float(room["created_at"])))
    _db.commit()


def _gr_delete_db(channel_id: int):
    _db.execute("DELETE FROM game_rooms WHERE channel_id=?", (channel_id,))
    _db.commit()


def _gr_save_preset(guild_id: int, user_id: int, game: str, emoji: str,
                    mode: str, status_text: str = ""):
    _db.execute(
        "INSERT INTO game_room_presets (guild_id, user_id, game, emoji, mode, "
        "status_text, updated_at) VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(guild_id, user_id) DO UPDATE SET "
        "game=excluded.game, emoji=excluded.emoji, mode=excluded.mode, "
        "status_text=excluded.status_text, updated_at=excluded.updated_at",
        (guild_id, user_id, game, emoji, mode, status_text, time.time()))
    _db.commit()


def _gr_get_preset(guild_id: int, user_id: int) -> dict | None:
    r = _db.execute(
        "SELECT game, emoji, mode, status_text FROM game_room_presets "
        "WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)).fetchone()
    if not r:
        return None
    return {"game": r[0], "emoji": r[1], "mode": r[2], "status_text": r[3] or ""}


def _gr_mode_limit(game: str, mode: str) -> int:
    """يرجّع الحد الأقصى للروم حسب اللعبة والوضع (0 = مفتوح بلا حدود)."""
    info = C.GAME_ROOM_MODES.get(mode, C.GAME_ROOM_MODES["general"])
    base_limit = info[3]
    if base_limit is None:  # squad = حسب اللعبة
        return C.SMART_GAME_SQUADS.get(game, 4)
    return int(base_limit)


def _gr_mode_meta(mode: str) -> tuple:
    return C.GAME_ROOM_MODES.get(mode, C.GAME_ROOM_MODES["general"])


_GR_MODE_AR_SHORT = {
    "general": "عام",
    "squad": "سكواد",
    "trio": "تريو",
    "duo": "ديو",
    "solo": "سولو",
}


def _gr_channel_name(emoji: str, game: str, mode: str) -> str:
    m_icon, m_en, _, _, _ = _gr_mode_meta(mode)
    m_ar_short = _GR_MODE_AR_SHORT.get(mode, "عام")
    if game == "General":
        if mode == "general":
            return f"{m_icon}・لعب عام ｜ {C.beautify_en('General')}"[:100]
        return f"{m_icon}・عام ｜ {m_ar_short} {C.beautify_en(m_en)}"[:100]
    return f"{emoji}・{C.beautify_en(game)} ｜ {m_ar_short} {C.beautify_en(m_en)}"[:100]


def _gr_default_status(game: str, mode: str, limit_n: int) -> str:
    m_icon, m_en, _, _, _ = _gr_mode_meta(mode)
    m_ar_short = _GR_MODE_AR_SHORT.get(mode, "عام")
    g_clean = C.proper_english_case(game)
    if mode == "solo":
        return f"🧍 سولو Solo • {g_clean}"
    if mode == "general":
        return f"🌐 عام General • الكل مرحّب ｜ {g_clean}"
    return f"{m_icon} {m_ar_short} {m_en} ({limit_n} لاعبين) • {g_clean}"


def _gr_can_rename(channel_id: int) -> tuple[bool, int]:
    """احترام حد ديسكورد (تعديلين فقط كل 10 دقائق لكل روم)."""
    now = time.time()
    lst = _GR_RENAME_TS.setdefault(channel_id, [])
    lst[:] = [t for t in lst if now - t < C.GAME_ROOM_RENAME_WINDOW]
    if len(lst) < C.GAME_ROOM_RENAME_MAX:
        return True, 0
    wait = int(C.GAME_ROOM_RENAME_WINDOW - (now - lst[0])) + 1
    return False, max(wait, 1)


def _gr_record_rename(channel_id: int):
    now = time.time()
    lst = _GR_RENAME_TS.setdefault(channel_id, [])
    lst[:] = [t for t in lst if now - t < C.GAME_ROOM_RENAME_WINDOW]
    lst.append(now)


def _gr_match_game_name(raw_name: str) -> tuple[str, str]:
    """مطابقة اسم لعبة من Presence مع ألعاب السيرفر (أو استخدام اسم اللعبة نفسها)."""
    low = (raw_name or "").strip().lower()
    if low in C.GAME_ACTIVITY_ALIASES:
        return C.GAME_ACTIVITY_ALIASES[low]
    for k, pair in C.GAME_ACTIVITY_ALIASES.items():
        if k in low:
            return pair
    for em, gn in C.GAMES:
        if gn.lower() in low or low in gn.lower():
            return em, gn
    clean = (raw_name or "General").strip()[:30]
    return "🎮", clean


def _gr_canonical_game(game: str, emoji: str = "🎮") -> tuple[str, str]:
    """توحيد الاسم المستعار/الحالة الكتابية إلى اسم لعبة ثابت قبل البحث أو الإنشاء."""
    raw = (game or "Gamer").strip()[:30] or "Gamer"
    canonical_emoji, canonical_name = _gr_match_game_name(raw)
    if canonical_emoji == "🎮" and canonical_name == raw:
        canonical_emoji = (emoji or "🎮")[:16]
    return canonical_emoji, canonical_name


def _gr_find_active_game_room(guild: discord.Guild, canonical_game: str):
    """Do not erase records or choose among ambiguous or invisible rooms."""
    target = canonical_game.casefold()
    rows = _db.execute(
        "SELECT channel_id, game, emoji FROM game_rooms "
        "WHERE guild_id=? ORDER BY created_at ASC, channel_id ASC",
        (guild.id,),
    ).fetchall()
    matches = [(channel_id, saved_game, saved_emoji) for channel_id, saved_game, saved_emoji in rows
               if _gr_canonical_game(saved_game, saved_emoji)[1].casefold() == target]
    if len(matches) > 1:
        raise RuntimeError("روومات اللعبة متعددة؛ راجع السجلات | Duplicate game rooms require review")
    if not matches:
        return None, None
    channel_id = matches[0][0]
    channel = guild.get_channel(channel_id)
    room = _gr_row(channel_id)
    if not isinstance(channel, discord.VoiceChannel) or room is None:
        raise RuntimeError("الروم المسجلة غير متاحة؛ لم ننشئ بديلًا | Recorded room unavailable")
    return room, channel


@bot.tree.command(name="game_room_audit", description="🔎 معاينة سجل روومات الألعاب المكررة دون تعديل")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def game_room_audit_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        groups, unresolved, truncated, shared = await asyncio.to_thread(
            game_room_identity.read_report, C.DB_FILE, interaction.guild.id, include_shared_channels=True)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        log.exception("Game room audit failed")
        return await interaction.followup.send(
            "❌ تعذّر فحص السجل؛ لم نغيّر شيئًا | Audit failed; no changes.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    lines = ["🎮 **مرشحات تكرار في السجل فقط | Read-only room candidates**",
             "الأسماء الدقيقة قرائن؛ لا نفحص إشغال أو حالة القنوات ولا نحذف أو ننقل."]
    omitted = False
    for (_guild_id, game_id), rooms in groups.items():
        rendered = ", ".join(f"<#{channel_id}>" for channel_id, _ in rooms[:6])
        line = f"• `{game_id}`: {rendered}" + (" …" if len(rooms) > 6 else "")
        if sum(len(item) + 1 for item in lines) + len(line) > 1500:
            omitted = True
            break
        lines.append(line)
        omitted |= len(rooms) > 6
    if not groups:
        lines.append("لا مرشح تكرار معروف في السجل المفحوص | No known duplicate in scanned records.")
    for channel_id, names in shared.items():
        line = f"• ⚠️ <#{channel_id}>: {len(names)} سجلات لنفس القناة | Shared channel records"
        if sum(len(item) + 1 for item in lines) + len(line) > 1500:
            omitted = True
            break
        lines.append(line)
    lines.append(f"⚠️ غير مصنف: {len(unresolved)}؛ {'السجل مقطوع' if truncated else 'ضمن حد الفحص'}؛ "
                 f"{'بعض النتائج غير معروضة' if omitted else 'لا نتائج معروفة مخفية'}. لا إثبات للشمول.")
    return await interaction.followup.send("\n".join(lines), ephemeral=True,
                                           allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="game_room_intents", description="🔎 تدقيق سجل حجز غرف الألعاب دون تعديل")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def game_room_intents_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        counts, truncated = await asyncio.to_thread(game_room_reservations.audit_ledger, C.DB_FILE, interaction.guild.id)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return await interaction.followup.send(
            "⚠️ سجل الحجز غير متاح أو غير مجهز؛ لم نغيّر شيئًا | Ledger unavailable.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    return await interaction.followup.send(
        "📋 **تدقيق سجلات الغرف والحجز | Read-only ledger audit**\n"
        f"غرف في العينة: {counts['rooms']}، حجز معلّق: {counts['reserved']}، "
        f"نتيجة مجهولة: {counts['unknown']}، مراجع مسجلة: {counts['recorded']}.\n"
        f"غرف بلا هوية: {counts['unresolved_rooms']}، ألعاب مكررة: {counts['duplicate_games']}، "
        f"نيات غير صالحة: {counts['invalid_intents']}.\n"
        f"حجوزات مالكين: {counts['owner_locks']}، نيات بلا مالك مطابق: {counts['unpaired_pending']}، "
        f"حجوزات مالكين بلا نية مطابقة: {counts['orphan_owner_locks']}، غير صالحة: {counts['invalid_owner_locks']}.\n"
        f"غرف بلا حجز مطابق: {counts['untracked_rooms']}، مراجع بلا غرفة مطابقة: {counts['stale_recorded']}.\n"
        f"{'⚠️ العينة مقطوعة؛ المقارنات غير شاملة. ' if truncated else ''}"
        "السجل لا يثبت حالة Discord؛ لا حذف أو تحرير أو إعادة إنشاء | No reconciliation performed.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


_ROOM_BACKFILL_PREVIEW_LIMIT = 12


def _room_backfill_visible(guild, identities):
    """Check only cached channel identity; not a live or occupancy verification."""
    if not identities or len(identities) > _ROOM_BACKFILL_PREVIEW_LIMIT:
        return False
    seen = set()
    for _game_id, channel_id in identities:
        channel = guild.get_channel(channel_id)
        if (channel_id in seen or not isinstance(channel, discord.VoiceChannel)
                or getattr(channel, "id", None) != channel_id
                or getattr(getattr(channel, "guild", None), "id", None) != guild.id):
            return False
        seen.add(channel_id)
    return True


async def _apply_room_backfill(guild, identities, expected_digest):
    if not _GAME_ROOM_BACKFILL_ENABLED:
        raise RuntimeError("الاعتماد معطّل للمراجعة | Backfill disabled")
    current, digest = await asyncio.to_thread(game_room_reservations.preview_backfill, C.DB_FILE, guild.id)
    if (current != identities or digest != expected_digest or not _room_backfill_visible(guild, current)):
        raise RuntimeError("المعاينة تغيّرت أو الرومات غير ظاهرة | Preview changed or unavailable")
    # Atomic snapshot recheck and SQLite writes; no Discord requests while locked.
    return await asyncio.to_thread(game_room_reservations.backfill_reviewed, C.DB_FILE, guild.id, digest)


class RoomBackfillConfirmView(_SafeView):
    def __init__(self, guild_id, user_id, identities, digest):
        super().__init__(timeout=120)
        self.guild_id, self.user_id = guild_id, user_id
        self.identities, self.digest = tuple(identities), digest
        self.used = False

    @discord.ui.button(label="اعتماد السجل | Confirm records", style=discord.ButtonStyle.danger)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        if (not interaction.guild or interaction.guild.id != self.guild_id
                or not isinstance(interaction.user, discord.Member) or interaction.user.id != self.user_id
                or staff_level(interaction.user) < 4):
            return await interaction.response.send_message("❌ غير مصرح | Not authorized.", ephemeral=True,
                                                           allowed_mentions=discord.AllowedMentions.none())
        if self.used:
            return await interaction.response.send_message("⚠️ التأكيد استُخدم | Already used.", ephemeral=True,
                                                           allowed_mentions=discord.AllowedMentions.none())
        self.used = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            count = await _apply_room_backfill(interaction.guild, list(self.identities), self.digest)
        except (RuntimeError, ValueError, TypeError, sqlite3.Error, OSError):
            log.exception("Room reservation backfill failed")
            return await interaction.followup.send(
                "❌ لم يكتمل الاعتماد؛ راجع السجل قبل أي محاولة | Review records.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        self.stop()
        return await interaction.followup.send(
            f"✅ سُجّل {count} مرجع فقط؛ لم تُعدل أو تُحذف روم | Records saved only.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="game_room_prepare", description="🔎 معاينة اعتماد سجلات رومات الألعاب")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def game_room_prepare_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        identities, digest = await asyncio.to_thread(game_room_reservations.preview_backfill,
                                                     C.DB_FILE, interaction.guild.id)
    except (RuntimeError, ValueError, TypeError, sqlite3.Error, OSError):
        return await interaction.followup.send(
            "⚠️ السجل مكرر أو غير مصنف أو جدول الاعتماد غير جاهز؛ راجع الإدارة | Review required.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    lines = ["🔎 **معاينة فقط — اعتماد سجلات الألعاب | Read-only preview**",
             "التقرير من السجل والكاش فقط؛ لا يثبت حالة الرومات أو إشغالها."]
    for game_id, channel_id in identities[:_ROOM_BACKFILL_PREVIEW_LIMIT]:
        lines.append(f"• `{game_id}`: <#{channel_id}>")
    if len(identities) > _ROOM_BACKFILL_PREVIEW_LIMIT:
        lines.append("⚠️ نتائج إضافية غير معروضة؛ الاعتماد متوقف | More results; approval blocked.")
    view = None
    if _GAME_ROOM_BACKFILL_ENABLED and _room_backfill_visible(interaction.guild, identities):
        view = RoomBackfillConfirmView(interaction.guild.id, interaction.user.id, identities, digest)
        lines.append("راجع كل روم أولًا؛ التأكيد يسجّل المرجع فقط ولا ينقل أو يحذف.")
    else:
        lines.append("⚠️ الاعتماد غير متاح أو الرومات غير ظاهرة؛ لم نغيّر شيئًا | Approval unavailable.")
    return await interaction.followup.send("\n".join(lines), ephemeral=True, view=view,
                                           allowed_mentions=discord.AllowedMentions.none())


def _gr_detect_member_game(member: discord.Member) -> tuple[str, str] | None:
    """قراءة اللعبة المفتوحة حاليًا من حالة العضو في ديسكورد (Presence)."""
    for act in getattr(member, "activities", []) or []:
        if getattr(act, "type", None) == discord.ActivityType.playing and getattr(act, "name", None):
            return _gr_match_game_name(act.name)
    return None


def _gr_majority_game(vc: discord.VoiceChannel) -> tuple[str, str] | None:
    """حساب أغلبية اللعبة بين اللاعبين داخل الفويس (عند التعادل: الأقدم دخولًا يفوز)."""
    humans = [m for m in vc.members if not m.bot]
    if not humans:
        return None
    order = _GR_JOIN_ORDER.get(vc.id, {})
    humans.sort(key=lambda m: order.get(m.id, float("inf")))
    counts: dict[str, int] = {}
    emoji_map: dict[str, str] = {}
    first_seen: dict[str, int] = {}
    for idx, m in enumerate(humans):
        det = _gr_detect_member_game(m)
        if det:
            em, gn = det
            counts[gn] = counts.get(gn, 0) + 1
            emoji_map.setdefault(gn, em)
            first_seen.setdefault(gn, idx)
    if not counts:
        return None
    best = max(counts.keys(), key=lambda g: (counts[g], -first_seen[g]))
    return emoji_map[best], best


def _gr_humans(vc: discord.VoiceChannel | None) -> list[discord.Member]:
    if vc is None:
        return []
    return [m for m in vc.members if not m.bot]


def _gr_build_overwrites(guild: discord.Guild, owner_id: int, mode: str,
                         locked: bool, permitted_ids: list[int],
                         blocked_ids: list[int], *, limit_n: int = 0,
                         vc: discord.VoiceChannel | None = None) -> dict:
    """بناء صلاحيات الروم بأمان:
    - بدون manage_channels / move_members / mute_members الخام.
    - لو الروم مقفولة أو Solo أو السكواد مكتمل (is_full): اللي برّه الروم ما يقدروش يكتبوا في شاتها؛
      الكتابة تكون للموجودين داخل الفويس والمسموح لهم والمالك فقط."""
    is_closed = locked or (mode == "solo")
    in_room_members = _gr_humans(vc) if vc is not None else []
    is_full = (limit_n > 0 and len(in_room_members) >= limit_n)
    chat_restricted = is_closed or is_full

    ows = {
        guild.default_role: ov(view_channel=False, **_ZERO_NOISE_MEMBER_LOCK),
        guild.me: ov(view_channel=True, connect=True, speak=True,
                     send_messages=True, manage_channels=True,
                     manage_messages=True, move_members=True),
    }
    vr = get_role(guild, C.VERIFIED_ROLE)
    if vr:
        ows[vr] = ov(view_channel=True, read_message_history=True,
                     send_messages=not chat_restricted, speak=True, stream=True,
                     connect=not is_closed, **_ZERO_NOISE_MEMBER_LOCK)
    blocked_set = set(blocked_ids or [])
    # الموجودون فعليًا داخل الفويس يقدروا يكتبوا في شاتها حتى لو اتقفلت أو اكتملت
    if chat_restricted:
        for m in in_room_members:
            if m.id not in blocked_set and m.id != owner_id:
                ows[m] = ov(view_channel=True, connect=True, speak=True,
                            stream=True, send_messages=True,
                            read_message_history=True, **_ZERO_NOISE_MEMBER_LOCK)
    # المسموح لهم (Permit / Knock Accept) يدخلوا ويكتبوا حتى لو الروم مقفولة أو Solo
    for uid in permitted_ids:
        m = guild.get_member(uid)
        if m and not m.bot and uid not in blocked_set:
            ows[m] = ov(view_channel=True, connect=True, speak=True,
                        stream=True, send_messages=True, read_message_history=True,
                        **_ZERO_NOISE_MEMBER_LOCK)
    # المحظورين (Block) — مع حماية كاملة لرتب الإدارة
    for uid in blocked_ids:
        m = guild.get_member(uid)
        if m and not m.bot and not _is_exempt(guild, m) and staff_level(m) < 2 and uid != owner_id:
            ows[m] = ov(view_channel=False, connect=False, send_messages=False)
    owner = guild.get_member(owner_id)
    if owner:
        ows[owner] = ov(view_channel=True, connect=True, speak=True,
                        stream=True, send_messages=True,
                        read_message_history=True, manage_messages=True,
                        **_ZERO_NOISE_MEMBER_LOCK)
    ows.update(staff_ows(guild))
    return ows


async def _gr_apply_status(vc: discord.VoiceChannel, status_text: str):
    """تحديث حالة الفويس الحيّة بأمان (Voice Channel Status)."""
    try:
        await vc.edit(status=(status_text or "").strip()[:500] or None,
                      reason="game room status")
    except Exception:
        pass


def game_hub_panel_embed() -> discord.Embed:
    """لوحة ساحة الألعاب: إنشاء روم عام والتحكم في رومات اللعب."""
    e = discord.Embed(
        title="🎮 ساحة الألعاب",
        description=C.bilingual_text(
            "**أنشئ روم لعبك**\n"
            "• اختر حجم الروم من زر الإنشاء: عام، سكواد، تريو، ديو، أو سولو.\n"
            "• استخدم اكتشاف اللعبة لتسمية الروم تلقائيًا إذا كانت لعبتك ظاهرة في Discord.\n"
            "• نراجع الروم المسجلة؛ لو في التباس مش هنختار أو ننشئ بديل.\n"
            "• استأذن المالك قبل دخول الرومات المقفولة.\n"
            "• الحذف التلقائي متوقف للمراجعة؛ قد تحتاج الغرف الفارغة لمراجعة يدوية.",
            "Create or join a game room and choose its size. Ask the owner before joining a locked room. Automatic room cleanup is disabled for review.",
        ),
        color=0x5865F2)
    e.set_footer(text="إنشاء روم • اكتشاف اللعبة • طلب الإذن للدخول")
    return C.bidi_fix_embed(e)


def _gr_panel_embed(room: dict, vc: discord.VoiceChannel | None = None) -> discord.Embed:
    m_icon, m_en, m_ar, _, _ = _gr_mode_meta(room["mode"])
    humans = _gr_humans(vc)
    cap = room["limit_n"]
    live_str = f"{len(humans)}/{cap}" if cap else f"{len(humans)} (مفتوح)"
    lock_str = "🔒 مقفولة" if (room["locked"] or room["mode"] == "solo") else "🔓 مفتوحة"
    pin_str = "📌 مثبّت" if room["name_pinned"] else "🤖 تلقائي"
    desc_lines = [
        f"👑 **المالك:** <@{room['owner_id']}>",
        f"🎮 **اللعبة:** {room['emoji']} **{room['game']}** • **الوضع:** {m_icon} **{m_en}** ({m_ar})",
        f"🔊 **اللاعبون الآن:** `{live_str}` • 🔥 **الذروة:** `{room['peak']}`",
        f"🔐 **الحالة:** {lock_str} • 🏷️ **الاسم:** {pin_str}",
    ]
    if room["status_text"]:
        desc_lines.append(f"💬 **حالة الفويس:** `{room['status_text']}`")
    desc_lines.append("⏳ الحذف التلقائي متوقف للمراجعة | Automatic cleanup disabled.")
    e = discord.Embed(
        title=f"🎛️ تحكم روم {room['emoji']} {room['game']}｜{m_en}",
        description="\n".join(desc_lines),
        color=0x2ECC71 if not (room["locked"] or room["mode"] == "solo") else 0xE67E22,
        timestamp=discord.utils.utcnow())
    e.set_footer(text="الأزرار الأساسية تحت • باقي الأدوات وسحب اسم اللعبة في القائمة المنسدلة ⚙️")
    return C.bidi_fix_embed(e)


async def _gr_refresh_panel(room: dict, vc: discord.VoiceChannel | None = None):
    guild = bot.get_guild(room["guild_id"])
    if guild is None:
        return
    vc = vc or guild.get_channel(room["channel_id"])
    if not isinstance(vc, discord.VoiceChannel) or not room["panel_msg_id"]:
        return
    try:
        m = await vc.fetch_message(room["panel_msg_id"])
        await m.edit(embed=_gr_panel_embed(room, vc), view=GameRoomPanelView())
    except Exception:
        pass


async def _gr_refresh_lfg(room: dict, vc: discord.VoiceChannel | None = None):
    """تحديث كارت نداء السكواد في روم LFG تلقائيًا (مفتوح / مكتمل)."""
    if not room["lfg_msg_id"] or not room["lfg_channel_id"]:
        return
    guild = bot.get_guild(room["guild_id"])
    if guild is None:
        return
    lfg_ch = guild.get_channel(room["lfg_channel_id"])
    vc = vc or guild.get_channel(room["channel_id"])
    if not isinstance(lfg_ch, discord.TextChannel) or not isinstance(vc, discord.VoiceChannel):
        return
    humans = _gr_humans(vc)
    cap = room["limit_n"]
    full = (cap > 0 and len(humans) >= cap)
    m_icon, m_en, _, _, _ = _gr_mode_meta(room["mode"])
    need = max(cap - len(humans), 0) if cap else 0
    if full:
        title = f"✅ مكتمل | Full — {room['emoji']} {room['game']} ({m_en})"
        color = 0x95A5A6
        status_line = f"🔒 السكواد اكتمل (`{len(humans)}/{cap}`)"
    else:
        need_txt = f"محتاجين **+{need}**" if cap else "مفتوح للجميع"
        title = f"📣 {room['emoji']} {room['game']}｜{m_en} — {need_txt}"
        color = 0x2ECC71
        status_line = f"🔊 ادخل مباشرة: {vc.mention} (`{len(humans)}/{cap or '∞'}`)"
    names = "، ".join(m.display_name for m in humans[:10]) or "في انتظار الدخول..."
    e = discord.Embed(
        title=title[:256],
        description=(
            f"👑 **القائد:** <@{room['owner_id']}>\n"
            f"{status_line}\n"
            f"👥 **داخل الروم:** {names}\n" +
            (f"💬 **الحالة:** `{room['status_text']}`\n" if room["status_text"] else "") +
            f"🕒 فتحت {C.discord_ts(room['created_at'], 'R')}"),
        color=color, timestamp=discord.utils.utcnow())
    e.set_footer(text="يتحدّث تلقائيًا ويُحذف فور إغلاق الروم | Auto-updates & auto-cleans")
    try:
        m = await lfg_ch.fetch_message(room["lfg_msg_id"])
        await m.edit(embed=e)
    except Exception:
        pass


async def create_game_room(guild: discord.Guild, owner: discord.Member,
                           game: str, emoji: str, mode: str,
                           custom_status: str = "",
                           auto_move: bool = True) -> tuple[dict | None, str]:
    """استخدم رومًا مشتركة واحدة لكل لعبة canonical، أو أنشئها إن لم تكن موجودة."""
    requested_game = game
    emoji, game = _gr_canonical_game(game, emoji)
    reservation_game = None
    if _GAME_ROOM_RESERVATIONS_ENABLED:
        try:
            reservation_game = game_room_identity.identify(requested_game)
            canonical_id = game_room_identity.identify(game)
        except (TypeError, ValueError):
            reservation_game = canonical_id = None
        if reservation_game is None or canonical_id != reservation_game:
            return None, "⚠️ هوية اللعبة غير معروفة أو ملتبسة؛ راجع الإدارة | Unknown or ambiguous game identity."
    try:
        active_room, active_channel = _gr_find_active_game_room(guild, game)
    except RuntimeError as ex:
        return None, str(ex)
    if active_room is not None:
        if _GAME_ROOM_RESERVATIONS_ENABLED:
            try:
                intent = await asyncio.to_thread(game_room_reservations.lookup, C.DB_FILE, guild.id, reservation_game)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                return None, "⚠️ سجل الحجز غير متاح؛ راجع الإدارة | Reservation unavailable."
            if intent is None or intent[0] != "recorded" or intent[2] != active_room["channel_id"]:
                return None, "⚠️ سجل الحجز لا يطابق الروم؛ راجع الإدارة | Reservation mismatch."
        humans = _gr_humans(active_channel)
        already_inside = any(member.id == owner.id for member in humans)
        cap = int(active_room["limit_n"] or 0)
        if cap > 0 and len(humans) >= cap and not already_inside:
            return None, (
                f"⛔ الروم المشتركة للعبة **{active_room['game']}** ممتلئة بالفعل "
                f"(`{len(humans)}/{cap}`): <#{active_room['channel_id']}>. "
                "مش هنعمل نسخة تانية؛ جرّب لاحقًا أو استأذن صاحب الروم من لوحة الألعاب."
            )

        permitted = owner.id in active_room["permitted_ids"]
        join_blocked = bool(
            (active_room["locked"] or active_room["mode"] == "solo")
            and owner.id != active_room["owner_id"]
            and not permitted
            and not already_inside
        )
        move_failed = False
        if (auto_move and owner.voice and owner.voice.channel is not None
                and not join_blocked and not already_inside):
            try:
                await owner.move_to(
                    active_channel, reason="الانضمام إلى روم اللعبة المشتركة")
            except Exception:
                latest_humans = _gr_humans(active_channel)
                if (cap > 0 and len(latest_humans) >= cap
                        and not any(member.id == owner.id for member in latest_humans)):
                    return None, (
                        f"⛔ الروم المشتركة للعبة **{active_room['game']}** امتلأت أثناء الانضمام "
                        f"(`{len(latest_humans)}/{cap}`): <#{active_room['channel_id']}>. "
                        "مش هنعمل نسخة تانية؛ جرّب بعد ما يفضى مكان."
                    )
                move_failed = True
        reused_room = dict(active_room)
        reused_room["reused"] = True
        reused_room["join_blocked"] = join_blocked
        reused_room["move_failed"] = move_failed
        return reused_room, ""

    game_key = (guild.id, game.casefold())
    if game_key in _GAME_CREATE_INFLIGHT:
        return None, f"⏳ روم لعبة **{game}** قيد الإنشاء بالفعل — استنى لحظات وجرب تاني."

    inflight_key = ("gr", guild.id, owner.id)
    if inflight_key in _USER_CREATE_INFLIGHT:
        return None, "⏳ جاري إنشاء رومك دلوقتي بالفعل — انتظر ثانية."
    _GAME_CREATE_INFLIGHT.add(game_key)
    _USER_CREATE_INFLIGHT.add(inflight_key)
    try:
        now = time.time()
        last = _GR_COOLDOWN.get((guild.id, owner.id), 0)
        if now - last < C.GAME_ROOM_COOLDOWN:
            wait = int(C.GAME_ROOM_COOLDOWN - (now - last)) + 1
            return None, f"⏳ استنى {wait} ثانية قبل إنشاء روم جديدة."
        # تحقق من عدم وجود روم نشطة مملوكة لنفس العضو
        own_rows = _db.execute(
            "SELECT channel_id FROM game_rooms WHERE guild_id=? AND owner_id=?",
            (guild.id, owner.id)).fetchall()
        alive_own = []
        for (cid,) in own_rows:
            if isinstance(guild.get_channel(cid), discord.VoiceChannel):
                alive_own.append(cid)
            else:
                return None, "⚠️ روم مسجلة باسمك غير متاحة؛ راجعها قبل الإنشاء | Recorded room unavailable."
        if len(alive_own) >= C.GAME_ROOM_MAX_PER_OWNER:
            return None, f"📍 عندك روم لعبة شغّالة بالفعل: <#{alive_own[0]}> — استخدم `/gameroom` أو اقفلها الأول."
        n_all = _db.execute(
            "SELECT COUNT(*) FROM game_rooms WHERE guild_id=?",
            (guild.id,)).fetchone()[0]
        if n_all >= C.GAME_ROOM_MAX_ACTIVE:
            return None, f"⚠️ عدد روومات الألعاب وصل للحد الأقصى ({C.GAME_ROOM_MAX_ACTIVE}) — استنى روم تفضى."

        if mode not in C.GAME_ROOM_MODES:
            mode = "general"
        limit_n = _gr_mode_limit(game, mode)
        locked = C.GAME_ROOM_MODES[mode][4]
        status_text = (custom_status or "").strip() or _gr_default_status(game, mode, limit_n)
        ch_name = _gr_channel_name(emoji, game, mode)
        cat = find_category(guild, C.CAT_GAMING)
        ows = _gr_build_overwrites(guild, owner.id, mode, locked, [], [], limit_n=limit_n)

        reservation_nonce = None
        if _GAME_ROOM_RESERVATIONS_ENABLED:
            try:
                reservation_nonce = await asyncio.to_thread(
                    game_room_reservations.reserve_reviewed, C.DB_FILE, guild.id, reservation_game,
                    owner.id, C.GAME_ROOM_MAX_PER_OWNER, C.GAME_ROOM_MAX_ACTIVE)
            except (game_room_reservations.RoomReservationConflict, sqlite3.Error, OSError, ValueError, TypeError):
                return None, "⚠️ السجل أو الحجز يحتاج مراجعة؛ لم ننشئ روم | Reservation requires review."
        try:
            vc = await guild.create_voice_channel(
                ch_name, category=cat, overwrites=ows,
                user_limit=limit_n or None,
                reason=f"روم لعبة ذكية ({game}/{mode}) — {owner.display_name}")
        except Exception as ex:
            if reservation_nonce is not None:
                # An API error may still mean the channel was created. Leave the
                # durable intent reserved and never retry automatically.
                return None, "⚠️ نتيجة الإنشاء غير مؤكدة؛ راجع الإدارة قبل إعادة المحاولة | Creation uncertain."
            return None, f"❌ مقدرتش أعمل الروم: {ex}"

        if reservation_nonce is None:
            await _gr_apply_status(vc, status_text)
        room = {
            "channel_id": vc.id, "guild_id": guild.id, "owner_id": owner.id,
            "game": game, "emoji": emoji, "mode": mode, "limit_n": limit_n,
            "locked": locked, "name_pinned": False, "status_text": status_text,
            "panel_msg_id": 0, "lfg_msg_id": 0, "lfg_channel_id": 0,
            "permitted_ids": [], "blocked_ids": [], "peak": 0,
            "joined_ever": False, "empty_since": 0.0, "created_at": now,
        }
        if reservation_nonce is not None:
            try:
                await asyncio.to_thread(game_room_reservations.record_created, C.DB_FILE,
                                        guild.id, reservation_game, reservation_nonce, room)
            except (game_room_reservations.RoomReservationConflict, sqlite3.Error, OSError, ValueError, TypeError, KeyError):
                log.exception("Created room could not be recorded; intent retained")
                return None, "⚠️ نتيجة تسجيل الروم غير مؤكدة؛ راجع الإدارة ولا تعِد الإنشاء | Review required."
            await _gr_apply_status(vc, status_text)
        else:
            _gr_save(room)
        _gr_save_preset(guild.id, owner.id, game, emoji, mode, status_text)
        _GR_COOLDOWN[(guild.id, owner.id)] = now

        # نقل العضو فورًا لو داخل أي روم صوتي
        if auto_move and owner.voice and owner.voice.channel is not None:
            try:
                await owner.move_to(vc, reason="نقل لروم اللعبة الذكية")
                _GR_JOIN_ORDER.setdefault(vc.id, {})[owner.id] = now
                room["joined_ever"] = True
                room["peak"] = 1
                _gr_save(room)
            except Exception:
                pass

        # إرسال لوحة التحكم النظيفة داخل الشات المدمج للفويس
        try:
            pmsg = await vc.send(
                content=f"🎮 {owner.mention} — رومك جاهزة!",
                embed=_gr_panel_embed(room, vc),
                view=GameRoomPanelView())
            room["panel_msg_id"] = pmsg.id
            _gr_save(room)
        except Exception:
            pass
        return room, ""
    finally:
        _USER_CREATE_INFLIGHT.discard(inflight_key)
        _GAME_CREATE_INFLIGHT.discard(game_key)


async def delete_game_room(room: dict, reason: str = "انتهت مهلة 10 ثوانٍ"):
    """حذف روم اللعبة الصوتي (مع شاته المدمج وكل رسايله + حذف كارت LFG تلقائيًا)."""
    cid = room["channel_id"]
    if cid in _GR_DELETING:
        return
    _GR_DELETING.add(cid)
    try:
        guild = bot.get_guild(room["guild_id"])
        if guild is None:
            return False
        vc = guild.get_channel(cid)
        if (not isinstance(vc, discord.VoiceChannel)
                or getattr(getattr(vc, "guild", None), "id", None) != guild.id):
            return False
        participants = list(dict.fromkeys([room["owner_id"]] + list(_GR_JOIN_ORDER.get(cid, []))))
        try:
            await vc.delete(reason=f"روم لعبة ذكية: {reason}")
        except (discord.HTTPException, OSError):
            log.warning("Game room deletion requires review")
            return False
        try:
            _gr_delete_db(cid)
        except sqlite3.Error:
            log.exception("Game room deletion record requires review")
            return False
        _GR_JOIN_ORDER.pop(cid, None)
        _GR_RENAME_TS.pop(cid, None)
        for k in [k for k in list(_GR_KNOCK_CD) if k[1] == cid]:
            _GR_KNOCK_CD.pop(k, None)
        # Optional announcement cleanup occurs only after the room is removed.
        if room["lfg_msg_id"] and room["lfg_channel_id"]:
            lfg_ch = guild.get_channel(room["lfg_channel_id"])
            if isinstance(lfg_ch, discord.TextChannel):
                try:
                    lmsg = await lfg_ch.fetch_message(room["lfg_msg_id"])
                    await lmsg.delete()
                except (discord.HTTPException, OSError):
                    log.warning("Game room announcement cleanup requires review")
        dur = max(int((time.time() - room["created_at"]) / 60), 1)
        try:
            await F.send_after_action_card(guild, room, dur, participants)
        except Exception:
            pass
        await _send_server_log(
            guild, "🧹 إغلاق روم لعبة ذكية | Game Room Closed",
            f"**{room['emoji']} {room['game']}** ({room['mode']}) — "
            f"المالك: <@{room['owner_id']}>\n"
            f"⏱️ المدة: ~{dur} دقيقة • 🔥 الذروة: {room['peak']} لاعب\n"
            f"السبب: {reason}", 0x95A5A6)
        return True
    finally:
        _GR_DELETING.discard(cid)


async def handle_game_join_voice(member: discord.Member, channel: discord.VoiceChannel):
    """دخول Join-to-Play يفضّل روم اللعبة المكتشفة، ثم يرجع للروم الشخصية عند غياب اللعبة."""
    guild = member.guild
    # اللعبة الحالية لها الأولوية على أي روم قديمة يملكها العضو.
    preset = _gr_get_preset(guild.id, member.id)
    detected = _gr_detect_member_game(member)
    if detected:
        emoji, game = detected
        preset_game = _gr_canonical_game(preset["game"], preset["emoji"])[1] if preset else ""
        mode = preset["mode"] if (
            preset and preset_game.casefold() == game.casefold()
        ) else "squad"
        _, error = await create_game_room(
            guild, member, game, emoji, mode, auto_move=True)
        if error:
            try:
                await channel.send(
                    f"{member.mention} — {error}", delete_after=15,
                    allowed_mentions=discord.AllowedMentions(
                        users=[member], everyone=False, roles=False),
                )
            except Exception:
                pass
        return

    # بدون لعبة ظاهرة، رجّعه لرومه الحالية إن وجدت؛ وإلا استخدم الروم العامة المشتركة.
    own = _db.execute(
        "SELECT channel_id FROM game_rooms WHERE guild_id=? AND owner_id=?",
        (guild.id, member.id),
    ).fetchone()
    if own:
        existing = guild.get_channel(own[0])
        if isinstance(existing, discord.VoiceChannel):
            try:
                await member.move_to(existing, reason="رجوع لروم اللعبة النشطة")
            except Exception:
                pass
            return
        try:
            await channel.send(
                "⚠️ رومك المسجلة غير متاحة؛ راجع الإدارة قبل إنشاء بديل | Recorded room unavailable.",
                delete_after=15, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Could not notify about an unavailable recorded game room")
        return

    _, error = await create_game_room(
        guild, member, "Gamer", "🎮", "general", auto_move=True)
    if error:
        try:
            await channel.send(
                f"{member.mention} — {error}", delete_after=15,
                allowed_mentions=discord.AllowedMentions(
                    users=[member], everyone=False, roles=False),
            )
        except Exception:
            pass


async def game_voice_track(member: discord.Member, before, after):
    """تتبع دخول/خروج روومات الألعاب: نقل ملكية تلقائي + عدّاد 60ث للحذف + تحديث الكارت و LFG."""
    guild = member.guild
    if guild is None or member.bot:
        return
    left_ch = before.channel if before and before.channel else None
    right_ch = after.channel if after and after.channel else None
    if left_ch and right_ch and left_ch.id == right_ch.id:
        return  # mute/deafen فقط — لا تغيير

    now = time.time()
    # 1) دخول روم لعبة
    if isinstance(right_ch, discord.VoiceChannel):
        room = _gr_row(right_ch.id)
        if room is not None:
            _GR_JOIN_ORDER.setdefault(right_ch.id, {})[member.id] = now
            humans = _gr_humans(right_ch)
            room["joined_ever"] = True
            room["empty_since"] = 0.0
            if len(humans) > room["peak"]:
                room["peak"] = len(humans)
            _gr_save(room)
            # إذا كانت الروم مقفولة أو Solo أو وصلت للحد الأقصى للعدد ← قفل الشات عن اللي برّه والسماح للي جوه
            if room["locked"] or room["mode"] == "solo" or (room["limit_n"] > 0 and len(humans) >= room["limit_n"]):
                try:
                    ows = _gr_build_overwrites(
                        guild, room["owner_id"], room["mode"], room["locked"],
                        room["permitted_ids"], room["blocked_ids"],
                        limit_n=room["limit_n"], vc=right_ch)
                    await right_ch.edit(overwrites=ows, reason="game room chat access sync on join")
                except Exception:
                    pass
            await _gr_refresh_panel(room, right_ch)
            await _gr_refresh_lfg(room, right_ch)

    # 2) خروج من روم لعبة
    if isinstance(left_ch, discord.VoiceChannel):
        room = _gr_row(left_ch.id)
        if room is not None:
            _GR_JOIN_ORDER.get(left_ch.id, {}).pop(member.id, None)
            humans = _gr_humans(left_ch)
            if not humans:
                # بدء عدّاد الـ 60 ثانية للحذف التلقائي
                room["empty_since"] = now
                _gr_save(room)
                await _gr_refresh_panel(room, left_ch)
                await _gr_refresh_lfg(room, left_ch)
                try:
                    await left_ch.send(
                        "⏳ الروم فاضية؛ الحذف التلقائي متوقف للمراجعة | Automatic cleanup disabled.",
                        allowed_mentions=discord.AllowedMentions.none())
                except Exception:
                    pass
            else:
                # نقل الملكية التلقائي لأقدم لاعب موجود لو المالك خرج!
                owner_changed = False
                if member.id == room["owner_id"]:
                    order = _GR_JOIN_ORDER.get(left_ch.id, {})
                    new_owner = min(humans, key=lambda m: order.get(m.id, float("inf")))
                    room["owner_id"] = new_owner.id
                    _gr_save(room)
                    owner_changed = True
                # مزامنة شات الفويس عند تغيّر المالك أو الخروج من روم مقفولة/Solo أو لم تعد مكتملة
                if (owner_changed or room["locked"] or room["mode"] == "solo"
                        or (room["limit_n"] > 0 and len(humans) == room["limit_n"] - 1)):
                    try:
                        ows = _gr_build_overwrites(
                            guild, room["owner_id"], room["mode"], room["locked"],
                            room["permitted_ids"], room["blocked_ids"],
                            limit_n=room["limit_n"], vc=left_ch)
                        await left_ch.edit(
                            overwrites=ows,
                            reason="auto-transfer game room owner" if owner_changed else "game room chat access sync on leave")
                    except Exception:
                        pass
                if owner_changed:
                    try:
                        await left_ch.send(
                            f"👑 انتقلت ملكية الروم تلقائيًا إلى {new_owner.mention} (أقدم لاعب داخل الروم)!")
                    except Exception:
                        pass
                await _gr_refresh_panel(room, left_ch)
                await _gr_refresh_lfg(room, left_ch)


async def _gr_identity_change_allowed(room: dict, proposed_game: str) -> bool:
    """With reservation mode enabled, do not silently move a room to a new identity."""
    if not _GAME_ROOM_RESERVATIONS_ENABLED:
        return True
    try:
        current_id = game_room_identity.identify(room.get("game"))
        new_id = game_room_identity.identify(proposed_game)
        if current_id is None or current_id != new_id:
            return False
        reference = await asyncio.to_thread(game_room_reservations.lookup, C.DB_FILE,
                                            room["guild_id"], current_id)
        return (reference is not None and reference[0] == "recorded"
                and reference[2] == room["channel_id"])
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
        return False


async def game_presence_track(before: discord.Member, after: discord.Member):
    """اكتشاف تغيير اللعبة تلقائيًا وتحديث اسم الروم (مع احترام حد 2/10د وخيار تثبيت الاسم)."""
    if after.bot or after.guild is None:
        return
    if not after.voice or not isinstance(after.voice.channel, discord.VoiceChannel):
        return
    vc = after.voice.channel
    room = _gr_row(vc.id)
    if room is None or room["name_pinned"]:
        return
    old_g = _gr_detect_member_game(before)
    new_g = _gr_detect_member_game(after)
    if old_g == new_g:
        return
    maj = _gr_majority_game(vc)
    if maj is None:
        return
    new_emoji, new_game = maj
    if new_game == room["game"]:
        return
    if not await _gr_identity_change_allowed(room, new_game):
        return
    ok, _ = _gr_can_rename(vc.id)
    if not ok:
        return  # احترام حد ديسكورد بدون تهنيج
    new_limit = _gr_mode_limit(new_game, room["mode"])
    new_name = _gr_channel_name(new_emoji, new_game, room["mode"])
    edits = {"name": new_name}
    if room["mode"] == "squad" and new_limit != room["limit_n"]:
        edits["user_limit"] = new_limit or None
    try:
        await vc.edit(**edits, reason="تحديث تلقائي لاسم اللعبة")
        _gr_record_rename(vc.id)
    except Exception:
        return
    room["emoji"] = new_emoji
    room["game"] = new_game
    if room["mode"] == "squad":
        room["limit_n"] = new_limit
    room["status_text"] = _gr_default_status(new_game, room["mode"], room["limit_n"])
    _gr_save(room)
    await _gr_apply_status(vc, room["status_text"])
    await _gr_refresh_panel(room, vc)
    await _gr_refresh_lfg(room, vc)


async def game_owner_left_guild(member: discord.Member):
    """لو صاحب روم لعبة خرج من السيرفر — ننقل الملكية لأقدم لاعب أو نبدأ عدّاد الحذف."""
    rows = _db.execute(
        "SELECT channel_id FROM game_rooms WHERE guild_id=? AND owner_id=?",
        (member.guild.id, member.id)).fetchall()
    for (cid,) in rows:
        room = _gr_row(cid)
        if room is None:
            continue
        vc = member.guild.get_channel(cid)
        if not isinstance(vc, discord.VoiceChannel):
            if _AUTO_ROOM_CLEANUP_ENABLED:
                await delete_game_room(room, reason="الروم محذوفة")
            continue
        humans = _gr_humans(vc)
        if humans:
            order = _GR_JOIN_ORDER.get(cid, {})
            new_owner = min(humans, key=lambda m: order.get(m.id, float("inf")))
            room["owner_id"] = new_owner.id
            _gr_save(room)
            try:
                ows = _gr_build_overwrites(
                    member.guild, new_owner.id, room["mode"], room["locked"],
                    room["permitted_ids"], room["blocked_ids"],
                    limit_n=room["limit_n"], vc=vc)
                await vc.edit(overwrites=ows, reason="owner left guild — auto-transfer")
                await vc.send(f"👑 انتقلت ملكية الروم تلقائيًا إلى {new_owner.mention}!")
            except Exception:
                pass
            await _gr_refresh_panel(room, vc)
        else:
            room["empty_since"] = room["empty_since"] or time.time()
            _gr_save(room)


@tasks.loop(seconds=10)
async def game_room_cleanup():
    """تنظيف روومات الألعاب الفاضية بعد مهلة الـ 10 ثوانٍ بالظبط (أو 90ث لو محدش دخلها)."""
    if not _AUTO_ROOM_CLEANUP_ENABLED:
        return
    try:
        now = time.time()
        rows = _db.execute("SELECT channel_id FROM game_rooms").fetchall()
        for (cid,) in rows:
            try:
                room = _gr_row(cid)
                if room is None:
                    continue
                guild = bot.get_guild(room["guild_id"])
                if guild is None:
                    continue
                vc = guild.get_channel(cid)
                if not isinstance(vc, discord.VoiceChannel):
                    await delete_game_room(room, reason="القناة لم تعد موجودة")
                    continue
                humans = _gr_humans(vc)
                if humans:
                    if room["empty_since"] > 0:
                        room["empty_since"] = 0.0
                        _gr_save(room)
                    continue
                if room["joined_ever"]:
                    if room["empty_since"] <= 0:
                        room["empty_since"] = now
                        _gr_save(room)
                    elif now - room["empty_since"] >= C.GAME_ROOM_EMPTY_GRACE:
                        await delete_game_room(
                            room, reason=f"فاضية لمدة {C.GAME_ROOM_EMPTY_GRACE} ثانية")
                else:
                    if now - room["created_at"] >= C.GAME_ROOM_ABANDON_LIFE:
                        await delete_game_room(room, reason="محدش دخلها خلال 90 ثانية")
            except Exception as ex:
                print(f"[game-room-cleanup] {cid}: {ex}")
    except Exception as ex:
        print(f"[game-room-cleanup] {ex}")


@game_room_cleanup.before_loop
async def _before_game_room_cleanup():
    await bot.wait_until_ready()


async def game_rooms_reconcile(guild: discord.Guild):
    """استعادة حالة روومات الألعاب بعد إعادة تشغيل البوت (نقل الملكية + تنظيف الفاضية)."""
    now = time.time()
    rows = _db.execute(
        "SELECT channel_id FROM game_rooms WHERE guild_id=?",
        (guild.id,)).fetchall()
    for (cid,) in rows:
        try:
            room = _gr_row(cid)
            if room is None:
                continue
            vc = guild.get_channel(cid)
            if not isinstance(vc, discord.VoiceChannel):
                if _AUTO_ROOM_CLEANUP_ENABLED:
                    await delete_game_room(room, reason="تنظيف بعد إعادة التشغيل")
                continue
            humans = _gr_humans(vc)
            if humans:
                for m in humans:
                    _GR_JOIN_ORDER.setdefault(cid, {}).setdefault(m.id, now)
                room["empty_since"] = 0.0
                room["joined_ever"] = True
                # لو صاحب الروم خرج أثناء الريستارت: نقل الملكية تلقائيًا لأحد الموجودين
                if room["owner_id"] not in {m.id for m in humans}:
                    new_owner = humans[0]
                    room["owner_id"] = new_owner.id
                    try:
                        ows = _gr_build_overwrites(
                            guild, new_owner.id, room["mode"], room["locked"],
                            room["permitted_ids"], room["blocked_ids"],
                            limit_n=room["limit_n"], vc=vc)
                        await vc.edit(overwrites=ows, reason="استعادة ملكية الروم بعد إعادة التشغيل")
                    except Exception:
                        pass
                    try:
                        await vc.send(
                            f"👑 بعد إعادة تشغيل البوت، انتقلت ملكية الروم تلقائيًا إلى {new_owner.mention}!",
                            allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False))
                    except Exception:
                        pass
                _gr_save(room)
                await _gr_refresh_panel(room, vc)
                await _gr_refresh_lfg(room, vc)
            elif room["joined_ever"]:
                if room["empty_since"] <= 0:
                    room["empty_since"] = now
                    _gr_save(room)
                elif _AUTO_ROOM_CLEANUP_ENABLED and now - room["empty_since"] >= C.GAME_ROOM_EMPTY_GRACE:
                    await delete_game_room(room, reason="اتلقت فاضية بعد إعادة التشغيل")
            elif _AUTO_ROOM_CLEANUP_ENABLED and now - room["created_at"] >= C.GAME_ROOM_ABANDON_LIFE:
                await delete_game_room(room, reason="اتلقت فاضية بعد إعادة التشغيل")
        except Exception as ex:
            print(f"[game-rooms-reconcile] {cid}: {ex}")


_GR_BTN_CD: dict[tuple[int, int], float] = {}


def _gr_btn_cooldown(guild_id: int, user_id: int, sec: float = 3.0) -> float:
    """كولداون خفيف لمنع سبام أزرار إنشاء الروومات وإجهاد البوت."""
    now = time.time()
    key = (guild_id, user_id)
    last = _GR_BTN_CD.get(key, 0.0)
    if now - last < sec:
        return round(sec - (now - last), 1)
    _GR_BTN_CD[key] = now
    return 0.0


# ── واجهات روومات الألعاب الذكية (روم عام لكل الألعاب + سحب تلقائي للعبة المفتوحة) ──
class GameHubPanelView(_SafeView):
    """لوحة مدخل ساحة الألعاب في 🎮・play-ابدأ-اللعب (3 أزرار نظيفة بدون قائمة ألعاب ثابتة)."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🎮 إنشاء/دخول روم اللعبة | Create / Join",
                       style=discord.ButtonStyle.success, custom_id="ghub_create")
    async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        wait = _gr_btn_cooldown(interaction.guild.id, interaction.user.id, 3.0)
        if wait > 0:
            return await interaction.response.send_message(
                f"⏳ انتظر {wait}ث قبل الضغط مرة أخرى.", ephemeral=True)
        det = _gr_detect_member_game(interaction.user)
        det_line = (
            f"\n🤖 **تم اكتشاف لعبتك المفتوحة:** {det[0]} **{det[1]}** — هنستخدم الروم المشتركة أو ننشئها لو مش موجودة."
            if det else
            "\n💡 الروم بيتفتح عام (`🎮 Gamer`)، وأول ما تفتح أي لعبة على ديسكورد البوت هيسحب اسمها تلقائيًا!"
        )
        e = C.bidi_fix_embed(discord.Embed(
            title="🎮 إنشاء أو دخول روم اللعبة | Create or Join",
            description=(
                "**اختار الوضع المطلوب لو هتتعمل روم جديدة:**\n"
                "◈ 🌐 `General` (مفتوح) • ⚔️ `Squad` (4) • 🔺 `Trio` (3) • ✌️ `Duo` (2) • 🧍 `Solo` (1)"
                "\n♻️ هنستخدم الروم الموجودة لنفس اللعبة؛ لو ممتلئة مش هنعمل نسخة تانية."
                + det_line),
            color=0x5865F2))
        await interaction.response.send_message(
            embed=e, view=GameCreateWizardView(), ephemeral=True)

    @discord.ui.button(label="⚡ اسحب لعبتي تلقائيًا | Auto-Detect Game",
                       style=discord.ButtonStyle.primary, custom_id="ghub_autodetect")
    async def autodetect_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        wait = _gr_btn_cooldown(interaction.guild.id, interaction.user.id, 4.0)
        if wait > 0:
            return await interaction.response.send_message(
                f"⏳ انتظر {wait}ث قبل المحاولة مرة أخرى.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        member = interaction.guild.get_member(interaction.user.id) or interaction.user
        det = _gr_detect_member_game(member)
        if det:
            em, gn = det
            mode = "squad" if gn in C.SMART_GAME_SQUADS else "general"
            room, err = await create_game_room(
                interaction.guild, member, gn, em, mode, auto_move=True)
            if err:
                return await interaction.followup.send(err, ephemeral=True)
            vc = interaction.guild.get_channel(room["channel_id"])
            if room.get("reused"):
                if room.get("join_blocked"):
                    return await interaction.followup.send(
                        C.bidi_fix(
                            f"🔒 لقيت الروم المشتركة للعبة **{room['game']}** لكنها مقفولة: "
                            f"{vc.mention if vc else ''}\n"
                            f"استخدم زر **Knock / استئذان للدخول** من `{C.CH_GAME_PLAY}`."),
                        ephemeral=True)
                if room.get("move_failed"):
                    return await interaction.followup.send(
                        C.bidi_fix(
                            f"♻️ الروم المشتركة موجودة: {vc.mention if vc else ''}\n"
                            "تعذر نقلك تلقائيًا؛ اضغط الروم للانضمام يدويًا."),
                        ephemeral=True)
                return await interaction.followup.send(
                    C.bidi_fix(
                        f"♻️ استخدمنا الروم المشتركة الموجودة للعبة **{room['emoji']} {room['game']}**: "
                        f"{vc.mention if vc else ''}\n"
                        "لو مش كنت داخل فويس، اضغط الروم للانضمام. مفيش نسخة تانية اتعملت."),
                    ephemeral=True)
            return await interaction.followup.send(
                C.bidi_fix(
                    f"✅ **اتعملت الروم المشتركة للعبتك المفتوحة!**\n"
                    f"🎮 الروم جاهزة باسم **{em} {gn}**: {vc.mention if vc else ''}"),
                ephemeral=True)
        # لو العضو لسه ما فتحش لعبة على ديسكورد → ننشئ له روم عام Gamer ويتحدّث أول ما يفتحها
        room, err = await create_game_room(
            interaction.guild, member, "Gamer", "🎮", "general", auto_move=True)
        if err:
            return await interaction.followup.send(err, ephemeral=True)
        vc = interaction.guild.get_channel(room["channel_id"])
        if room.get("reused"):
            if room.get("join_blocked"):
                return await interaction.followup.send(
                    f"🔒 الروم العامة المشتركة موجودة لكنها مقفولة: {vc.mention if vc else ''} — "
                    f"اطلب الإذن من `{C.CH_GAME_PLAY}`.", ephemeral=True)
            return await interaction.followup.send(
                f"♻️ الروم العامة المشتركة موجودة بالفعل: {vc.mention if vc else ''} — "
                "لو مش داخل فويس، اضغط الروم للانضمام.", ephemeral=True)
        await interaction.followup.send(
            C.bidi_fix(
                f"🎮 لم نجد لعبة مفتوحة حاليًا في حالة ديسكورد (`Activity Status`) — فتحنالك روم عام **🎮 Gamer**: {vc.mention if vc else ''}\n"
                "💡 أول ما تفتح أي لعبة على جهازك (مع تفعيل **Display current activity** في إعدادات ديسكورد)، "
                "البوت هيسحب اسمها تلقائيًا أو اضغط **⚡ اسحب اسم لعبتي الآن** داخل قائمة أدوات الروم!"),
            ephemeral=True)

    @discord.ui.button(label="🔔 استئذان للدخول | Knock",
                       style=discord.ButtonStyle.secondary, custom_id="ghub_knock")
    async def knock_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        rows = _db.execute(
            "SELECT channel_id FROM game_rooms WHERE guild_id=?",
            (interaction.guild.id,)).fetchall()
        opts = []
        for (cid,) in rows:
            room = _gr_row(cid)
            if not room:
                continue
            vc = interaction.guild.get_channel(cid)
            if not isinstance(vc, discord.VoiceChannel):
                continue
            if room["owner_id"] == interaction.user.id:
                continue
            humans = _gr_humans(vc)
            if any(m.id == interaction.user.id for m in humans):
                continue
            # نعرض الروومات المقفولة أو Solo أو الممتلئة (ما عدا اللي معاه إذن دخول بالفعل لو فيها مكان)
            is_full = room["limit_n"] > 0 and len(humans) >= room["limit_n"]
            if interaction.user.id in room["permitted_ids"] and not is_full:
                continue
            is_closed = room["locked"] or room["mode"] == "solo" or is_full
            if is_closed:
                m_icon, m_en, _, _, _ = _gr_mode_meta(room["mode"])
                opts.append(discord.SelectOption(
                    label=f"{room['game']} ({m_en})"[:100],
                    value=str(cid),
                    emoji=room["emoji"] if len(room["emoji"]) <= 2 else "🎮",
                    description=f"عدد اللاعبين: {len(humans)}/{room['limit_n'] or '∞'}"))
        if not opts:
            return await interaction.response.send_message(
                "🔓 مفيش روومات مقفولة حاليًا — كل الروومات الموجودة مفتوحة تقدر تدخلها مباشرة!",
                ephemeral=True)
        await interaction.response.send_message(
            "🔔 اختار الروم اللي عايز تستأذن تدخلها:",
            view=GameKnockPickView(opts[:25]), ephemeral=True)


class GameCreateWizardView(_SafeView):
    """اختيار الوضع فقط (General / Squad / Trio / Duo / Solo) لروم جيمرز عام بدون قائمة ألعاب ثابتة."""
    def __init__(self):
        super().__init__(timeout=120)

    async def _spawn(self, interaction: discord.Interaction, mode: str):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        member = interaction.guild.get_member(interaction.user.id) or interaction.user
        # لو فاتح لعبة على ديسكورد بالفعل نسحب اسمها تلقائيًا، وإلا ننشئ روم عام Gamer
        det = _gr_detect_member_game(member)
        if det:
            g_em, g_name = det
        else:
            g_em, g_name = "🎮", "Gamer"
        room, err = await create_game_room(
            interaction.guild, member, g_name, g_em, mode, auto_move=True)
        if err:
            self.stop()
            return await interaction.followup.send(err, ephemeral=True)
        vc = interaction.guild.get_channel(room["channel_id"])
        if room.get("reused"):
            self.stop()
            if room.get("join_blocked"):
                return await interaction.followup.send(
                    C.bidi_fix(
                        f"🔒 الروم المشتركة للعبة **{room['game']}** موجودة لكنها مقفولة: "
                        f"{vc.mention if vc else ''}\n"
                        f"اطلب الإذن من زر Knock في `{C.CH_GAME_PLAY}`."),
                    ephemeral=True)
            if room.get("move_failed"):
                return await interaction.followup.send(
                    C.bidi_fix(
                        f"♻️ الروم المشتركة موجودة: {vc.mention if vc else ''}\n"
                        "تعذر نقلك تلقائيًا؛ اضغط الروم للانضمام يدويًا."),
                    ephemeral=True)
            m_icon, m_en, _, _, _ = _gr_mode_meta(room["mode"])
            humans = _gr_humans(vc)
            cap = room["limit_n"] or "∞"
            return await interaction.followup.send(
                C.bidi_fix(
                    f"♻️ استخدمنا الروم المشتركة الموجودة للعبة **{room['emoji']} {room['game']}**: "
                    f"{vc.mention if vc else ''}\n"
                    f"الوضع: {m_icon} {m_en} • اللاعبون: `{len(humans)}/{cap}`\n"
                    "لو مش كنت داخل فويس، اضغط الروم للانضمام."),
                ephemeral=True)
        m_icon, m_en, _, _, _ = _gr_mode_meta(room["mode"])
        auto_note = (
            "⚡ تم سحب اسم لعبتك المفتوحة تلقائيًا!"
            if det else
            "🤖 أول ما تفتح أي لعبة على ديسكورد هيتحدّث اسم الروم تلقائيًا!"
        )
        await interaction.followup.send(
            C.bidi_fix(
                f"✅ اتعملت روم **{room['emoji']} {room['game']} ({m_icon} {m_en})**: "
                f"{vc.mention if vc else ''}\n"
                f"{auto_note}\n"
                "💬 لوحة التحكم جوّه شات الفويس المدمج!"),
            ephemeral=True)
        self.stop()

    @discord.ui.button(label="🌐 General", style=discord.ButtonStyle.secondary,
                       custom_id="grw_mode_general", row=0)
    async def m_general(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._spawn(interaction, "general")

    @discord.ui.button(label="⚔️ Squad (4)", style=discord.ButtonStyle.success,
                       custom_id="grw_mode_squad", row=0)
    async def m_squad(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._spawn(interaction, "squad")

    @discord.ui.button(label="🔺 Trio (3)", style=discord.ButtonStyle.primary,
                       custom_id="grw_mode_trio", row=0)
    async def m_trio(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._spawn(interaction, "trio")

    @discord.ui.button(label="✌️ Duo (2)", style=discord.ButtonStyle.primary,
                       custom_id="grw_mode_duo", row=0)
    async def m_duo(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._spawn(interaction, "duo")

    @discord.ui.button(label="🧍 Solo (1)", style=discord.ButtonStyle.danger,
                       custom_id="grw_mode_solo", row=0)
    async def m_solo(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._spawn(interaction, "solo")


class GameKnockPickView(_SafeView):
    """اختيار روم لإرسال طلب استئذان (مع كولداون ضد السبام)."""
    def __init__(self, options: list):
        super().__init__(timeout=60)
        sel = discord.ui.Select(
            placeholder="🔔 اختار الروم للاستئذان",
            options=options, custom_id="grk_pick")
        sel.callback = self._pick
        self.add_item(sel)

    async def _pick(self, interaction: discord.Interaction):
        cid = int((interaction.data or {}).get("values", ["0"])[0])
        room = _gr_row(cid)
        if room is None or interaction.guild is None:
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        uid = interaction.user.id
        if uid in room["blocked_ids"]:
            return await interaction.response.send_message(
                "🚫 غير مسموح لك بطلب دخول الروم دي.", ephemeral=True)
        now = time.time()
        cd_key = (uid, cid)
        last = _GR_KNOCK_CD.get(cd_key, 0)
        if now - last < C.GAME_ROOM_KNOCK_COOLDOWN:
            wait = int(C.GAME_ROOM_KNOCK_COOLDOWN - (now - last)) + 1
            return await interaction.response.send_message(
                f"⏳ استنى {wait} ثانية قبل ما تطلب دخول الروم دي تاني.", ephemeral=True)
        vc = interaction.guild.get_channel(cid)
        if not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        _GR_KNOCK_CD[cd_key] = now
        await interaction.response.defer(ephemeral=True)
        e = discord.Embed(
            title="🔔 طلب استئذان للدخول | Knock Request",
            description=(
                f"{interaction.user.mention} يطلب إذن دخول الروم.\n"
                f"المالك <@{room['owner_id']}>: اضغط **✅ قبول** للسماح له بالدخول فورًا."),
            color=0xF1C40F, timestamp=discord.utils.utcnow())
        e.set_footer(text=f"knock:{uid}")
        try:
            await vc.send(
                content=f"<@{room['owner_id']}>",
                embed=e, view=GameKnockApproveView())
            await interaction.followup.send(
                f"🔔 تم إرسال طلب الاستئذان إلى صاحب الروم {vc.mention}!",
                ephemeral=True)
        except Exception as ex:
            await interaction.followup.send(f"❌ مقدرتش أبعت الطلب: {ex}", ephemeral=True)
        self.stop()


class GameKnockApproveView(_SafeView):
    """أزرار قبول/رفض طلب الاستئذان داخل شات الروم (تعمل حتى بعد restart)."""
    def __init__(self):
        super().__init__(timeout=None)

    def _requester_id(self, interaction: discord.Interaction) -> int:
        try:
            ft = interaction.message.embeds[0].footer.text or ""
            m = re.search(r"knock:(\d+)", ft)
            return int(m.group(1)) if m else 0
        except Exception:
            return 0

    async def _handle(self, interaction: discord.Interaction, approve: bool):
        vc = interaction.channel
        if not isinstance(vc, discord.VoiceChannel) or interaction.guild is None:
            return await interaction.response.send_message("❌ الروم غير صالحة.", ephemeral=True)
        room = _gr_row(vc.id)
        if room is None:
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
        req_id = self._requester_id(interaction)
        if not req_id:
            return await interaction.response.send_message("❌ مقدرتش أحدّد صاحب الطلب.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        req_member = interaction.guild.get_member(req_id)
        if approve:
            if req_id not in room["permitted_ids"]:
                room["permitted_ids"].append(req_id)
            if req_id in room["blocked_ids"]:
                room["blocked_ids"].remove(req_id)
            # لو الروم Solo أو ممتلئة: نرفع user_limit تلقائيًا +1 عشان المقبول يقدر يدخل بدون خطأ Channel is full
            humans_now = _gr_humans(vc)
            expanded_note = ""
            if room["limit_n"] > 0 and len(humans_now) >= room["limit_n"]:
                room["limit_n"] = min(room["limit_n"] + 1, 99)
                expanded_note = f" (تم توسيع السعة تلقائيًا إلى `{room['limit_n']}`)"
            _gr_save(room)
            try:
                ows = _gr_build_overwrites(
                    interaction.guild, room["owner_id"], room["mode"], room["locked"],
                    room["permitted_ids"], room["blocked_ids"],
                    limit_n=room["limit_n"], vc=vc)
                await vc.edit(user_limit=room["limit_n"], overwrites=ows, reason="knock approved")
            except Exception:
                pass
            await _gr_refresh_panel(room, vc)
            await _gr_refresh_lfg(room, vc)
            moved_note = ""
            if req_member and req_member.voice and req_member.voice.channel is not None:
                try:
                    await req_member.move_to(vc, reason="knock approved — moved in")
                    moved_note = " وتم نقله للروم!"
                except Exception:
                    pass
            try:
                await interaction.message.edit(
                    content=f"✅ تم قبول <@{req_id}> بواسطة {interaction.user.mention}{moved_note}{expanded_note}",
                    view=None)
            except Exception:
                pass
            await interaction.followup.send(
                f"✅ تم السماح لـ <@{req_id}> بالدخول{expanded_note}.", ephemeral=True)
        else:
            try:
                await interaction.message.edit(
                    content=f"❌ تم رفض طلب <@{req_id}> بواسطة {interaction.user.mention}.",
                    view=None)
            except Exception:
                pass
            await interaction.followup.send("❌ تم رفض الطلب.", ephemeral=True)

    @discord.ui.button(label="✅ قبول وإدخال | Accept",
                       style=discord.ButtonStyle.success, custom_id="grk_accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle(interaction, True)

    @discord.ui.button(label="❌ رفض | Deny",
                       style=discord.ButtonStyle.danger, custom_id="grk_deny")
    async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle(interaction, False)


class GameRoomPanelView(_SafeView):
    """لوحة تحكم الروم الصوتي المدمجة — صفين فقط (4 أزرار أساسية + قائمة منسدلة لباقي الأدوات)."""
    def __init__(self):
        super().__init__(timeout=None)

    async def _check_owner(self, interaction: discord.Interaction):
        vc = interaction.channel
        if not isinstance(vc, discord.VoiceChannel) or interaction.guild is None:
            await interaction.response.send_message("❌ الروم غير صالحة.", ephemeral=True)
            return None, None
        room = _gr_row(vc.id)
        if room is None:
            await interaction.response.send_message("❌ الروم دي مش مسجّلة.", ephemeral=True)
            return None, None
        if interaction.user.id != room["owner_id"] and staff_level(interaction.user) < 3:
            await interaction.response.send_message(
                f"❌ التحكم لصاحب الروم أو الإدارة فقط.\n"
                f"🔔 لو عايز تستأذن للدخول، اضغط **«🔔 استئذان للدخول | Knock»** في `{C.CH_GAME_PLAY}`.",
                ephemeral=True)
            return None, None
        return vc, room

    @discord.ui.button(label="🔒 قفل/فتح", style=discord.ButtonStyle.secondary,
                       custom_id="grp_lock", row=0)
    async def lock_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc, room = await self._check_owner(interaction)
        if room is None:
            return
        await interaction.response.defer(ephemeral=True)
        room["locked"] = not room["locked"]
        if not room["locked"] and room["mode"] == "solo":
            room["mode"] = "duo"
            room["limit_n"] = 2
        _gr_save(room)
        ows = _gr_build_overwrites(
            interaction.guild, room["owner_id"], room["mode"], room["locked"],
            room["permitted_ids"], room["blocked_ids"],
            limit_n=room["limit_n"], vc=vc)
        try:
            await vc.edit(overwrites=ows, user_limit=room["limit_n"] or None,
                          reason="game room lock toggle")
        except Exception:
            pass
        await _gr_refresh_panel(room, vc)
        await interaction.followup.send(
            "🔒 اتقفلت الروم — الدخول بالاستئذان (Knock) أو السماح (Permit) فقط."
            if room["locked"] else "🔓 اتفتحت الروم للجميع.", ephemeral=True)

    @discord.ui.button(label="🔄 الوضع", style=discord.ButtonStyle.primary,
                       custom_id="grp_mode", row=0)
    async def mode_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc, room = await self._check_owner(interaction)
        if room is None:
            return
        await interaction.response.send_message(
            f"🔄 اختار الوضع الجديد لروم **{room['emoji']} {room['game']}** (تبديل لحظي):",
            view=GameModeSwitchView(vc.id), ephemeral=True)

    @discord.ui.button(label="📣 نادي لاعبين", style=discord.ButtonStyle.success,
                       custom_id="grp_call", row=0)
    async def call_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc, room = await self._check_owner(interaction)
        if room is None:
            return
        guild = interaction.guild
        humans = _gr_humans(vc)
        cap = room["limit_n"]
        if room["locked"] or room["mode"] == "solo":
            return await interaction.response.send_message(
                "❌ الروم مقفولة أو Solo — افتحها الأول عشان تنادي لاعبين.", ephemeral=True)
        if cap > 0 and len(humans) >= cap:
            return await interaction.response.send_message(
                f"✅ السكواد مكتمل بالفعل (`{len(humans)}/{cap}`)!", ephemeral=True)
        now = time.time()
        cd_key = (guild.id, interaction.user.id)
        last = _GR_CALL_CD.get(cd_key, 0.0)
        if now - last < C.GAME_ROOM_CALL_COOLDOWN and staff_level(interaction.user) < 3:
            remain = int(C.GAME_ROOM_CALL_COOLDOWN - (now - last)) + 1
            mins, secs = divmod(remain, 60)
            wait_txt = f"{mins} دقيقة و {secs} ثانية" if mins else f"{secs} ثانية"
            return await interaction.response.send_message(
                f"⏳ كولداون نداء السكواد شغّال (كل {C.GAME_ROOM_CALL_COOLDOWN // 60} دقائق) — "
                f"جرّب تاني بعد **{wait_txt}**.", ephemeral=True)

        target_ch = find_text_channel(guild, C.GAM_CHAT)
        if target_ch is None:
            return await interaction.response.send_message(
                f"❌ روم {C.GAM_CHAT} مش موجود — شغّل `/setup`.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)

        # سياسة «صفر إزعاج»: ممنوع منشن رتبة 🎮 جيمر العامة ولا @everyone؛ فقط رتبة لعبة مخصّصة إن وُجدت
        game_role = get_role(guild, C.game_role_name(room["emoji"], room["game"]))
        if game_role and C.normalize_discord_name(game_role.name) == C.normalize_discord_name(C.GAMER_ROLE):
            game_role = None
        allowed = discord.AllowedMentions(
            everyone=False, users=False,
            roles=[game_role] if game_role else False)

        # حذف الكارت القديم لو موجود عشان ما تتكدسش الإعلانات لنفس الروم
        if room["lfg_msg_id"] and room["lfg_channel_id"]:
            old_ch = guild.get_channel(room["lfg_channel_id"])
            if isinstance(old_ch, discord.TextChannel):
                try:
                    old_m = await old_ch.fetch_message(room["lfg_msg_id"])
                    await old_m.delete()
                except Exception:
                    pass

        m_icon, m_en, _, _, _ = _gr_mode_meta(room["mode"])
        need = max(cap - len(humans), 0) if cap else 0
        need_txt = f"محتاجين **+{need}**" if cap else "مفتوح للجميع"
        names = "، ".join(m.display_name for m in humans[:10]) or interaction.user.display_name
        e = discord.Embed(
            title=f"📣 {room['emoji']} {C.beautify_en(room['game'])} ｜ {m_en} — {need_txt}"[:256],
            description=(
                f"👑 **القائد:** <@{room['owner_id']}>\n"
                f"🔊 **ادخل مباشرة:** {vc.mention} (`{len(humans)}/{cap or '∞'}`)\n"
                f"👥 **داخل الروم:** {names}\n"
                + (f"💬 **الحالة:** `{room['status_text']}`\n" if room["status_text"] else "")
                + "-# ✦ يتحدّث تلقائيًا ويُحذف فور إغلاق الروم • Auto-Updates & Auto-Cleans"),
            color=0x2ECC71, timestamp=discord.utils.utcnow())
        try:
            sent = await target_ch.send(
                content=game_role.mention if game_role else None,
                embed=e, allowed_mentions=allowed)
        except Exception as ex:
            return await interaction.followup.send(f"❌ مقدرتش أنشر النداء: {ex}", ephemeral=True)

        room["lfg_msg_id"] = sent.id
        room["lfg_channel_id"] = target_ch.id
        _gr_save(room)
        _GR_CALL_CD[cd_key] = now
        await interaction.followup.send(
            f"📣 تم نشر نداء السكواد في {target_ch.mention}! "
            f"(سيتحدّث تلقائيًا ويُحذف فور إغلاق الروم — النداء التالي بعد {C.GAME_ROOM_CALL_COOLDOWN // 60} دقائق).",
            ephemeral=True)

    @discord.ui.button(label="🗑️ إغلاق", style=discord.ButtonStyle.danger,
                       custom_id="grp_delete", row=0)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc, room = await self._check_owner(interaction)
        if room is None:
            return
        await interaction.response.defer(ephemeral=True)
        deleted = await delete_game_room(
            room, reason=f"إغلاق يدوي بواسطة {interaction.user.display_name}")
        if not deleted:
            await interaction.followup.send(
                "⚠️ الإغلاق غير مكتمل أو غير مؤكد؛ راجع الإدارة | Review required.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.select(
        placeholder="⚙️ أدوات إضافية (سحب اللعبة / الاسم / الحالة / السماح / البلوك / الأنشطة)",
        custom_id="grp_more", row=1,
        options=[
            discord.SelectOption(label="اسحب اسم لعبتي الآن | Auto-Detect Game", value="detect_game", emoji="⚡"),
            discord.SelectOption(label="تغيير اسم الروم | Rename", value="rename", emoji="✏️"),
            discord.SelectOption(label="تثبيت/إلغاء تثبيت الاسم التلقائي | Pin Name", value="pin_name", emoji="📌"),
            discord.SelectOption(label="تغيير حالة الفويس | Voice Status", value="status", emoji="💬"),
            discord.SelectOption(label="السماح لعضو بالدخول | Permit", value="permit", emoji="✅"),
            discord.SelectOption(label="حظر عضو من الروم | Block", value="block", emoji="🚫"),
            discord.SelectOption(label="تسليم الملكية | Transfer Owner", value="transfer", emoji="👑"),
            discord.SelectOption(label="إطلاق نشاط جماعي | Voice Activity", value="activity", emoji="🎬"),
            discord.SelectOption(label="تحدي السكواد العشوائي | Squad Wildcard", value="wildcard", emoji="🎲"),
            discord.SelectOption(label="لعبة مين الجاسوس | Who's the Spy", value="spy", emoji="🕵️"),
        ])
    async def more_menu(self, interaction: discord.Interaction, select: discord.ui.Select):
        vc, room = await self._check_owner(interaction)
        if room is None:
            return
        choice = select.values[0]
        if choice == "detect_game":
            ok, wait = _gr_can_rename(vc.id)
            if not ok:
                return await interaction.response.send_message(
                    f"⏳ ديسكورد يسمح بتغيير اسم الروم مرتين فقط كل 10 دقائق — جرّب بعد {wait} ثانية.",
                    ephemeral=True)
            member = interaction.guild.get_member(interaction.user.id) or interaction.user
            det = _gr_detect_member_game(member) or _gr_majority_game(vc)
            if not det:
                return await interaction.response.send_message(
                    C.bidi_fix(
                        "ℹ️ لم يتم رصد أي لعبة مفتوحة حاليًا لديك أو لدى اللاعبين في الروم.\n"
                        "💡 تأكد من تفعيل `Display current activity` في إعدادات ديسكورد ثم افتح اللعبة واضغط تاني!"),
                    ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            em, gn = det
            if not await _gr_identity_change_allowed(room, gn):
                return await interaction.followup.send(
                    "⚠️ تغيير هوية اللعبة يحتاج مراجعة؛ لم نعدّل الروم | Identity change requires review.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            room["emoji"] = em
            room["game"] = gn
            room["name_pinned"] = False
            new_name = _gr_channel_name(em, gn, room["mode"])
            try:
                await vc.edit(name=new_name, reason="auto-detect game rename")
                _gr_record_rename(vc.id)
            except Exception as ex:
                return await interaction.followup.send(f"❌ تعذر تحديث اسم الروم: {ex}", ephemeral=True)
            room["status_text"] = _gr_default_status(gn, room["mode"], room["limit_n"])
            _gr_save(room)
            await _gr_apply_status(vc, room["status_text"])
            await _gr_refresh_panel(room, vc)
            return await interaction.followup.send(
                C.bidi_fix(f"⚡ تم سحب اللعبة المفتوحة وتحديث اسم الروم إلى **{em} {gn}** بنجاح!"),
                ephemeral=True)
        if choice == "rename":
            ok, wait = _gr_can_rename(vc.id)
            if not ok:
                return await interaction.response.send_message(
                    f"⏳ ديسكورد يسمح بتغيير اسم الروم مرتين فقط كل 10 دقائق — جرّب بعد {wait} ثانية.",
                    ephemeral=True)
            return await interaction.response.send_modal(GameRenameModal(vc.id))
        if choice == "pin_name":
            await interaction.response.defer(ephemeral=True)
            room["name_pinned"] = not room["name_pinned"]
            _gr_save(room)
            await _gr_refresh_panel(room, vc)
            return await interaction.followup.send(
                "📌 تم **تثبيت اسم الروم** — لن يتغير تلقائيًا عند تغيير اللعبة."
                if room["name_pinned"] else
                "🤖 تم **تفعيل الاسم التلقائي** — سيتحدّث تلقائيًا حسب لعبة الأغلبية.",
                ephemeral=True)
        if choice == "status":
            return await interaction.response.send_message(
                "💬 اختار حالة سريعة للفويس أو اكتب حالة مخصصة:",
                view=GameStatusView(vc.id), ephemeral=True)
        if choice == "permit":
            return await interaction.response.send_message(
                "✅ اختار العضو المسموح له بدخول الروم (حتى وهي مقفولة):",
                view=GamePermitSelectView(vc.id), ephemeral=True)
        if choice == "block":
            return await interaction.response.send_message(
                "🚫 اختار العضو المراد حظره وفصله من الروم (الإدارة محمية):",
                view=GameBlockSelectView(vc.id), ephemeral=True)
        if choice == "transfer":
            return await interaction.response.send_message(
                "👑 اختار المالك الجديد للروم:",
                view=GameTransferSelectView(vc.id), ephemeral=True)
        if choice == "activity":
            return await interaction.response.send_message(
                "🎬 اختار نشاط جماعي يشتغل فورًا داخل الفويس:",
                view=GameActivitySelectView(vc.id), ephemeral=True)
        if choice == "wildcard":
            return await F.launch_squad_wildcard(interaction)
        if choice == "spy":
            return await F.launch_spy_game(interaction, vc)


class GameModeSwitchView(_SafeView):
    """تبديل الوضع لحظيًا داخل الروم (Solo ↔ Duo ↔ Trio ↔ Squad ↔ General)."""
    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = channel_id

    async def _switch(self, interaction: discord.Interaction, new_mode: str):
        room = _gr_row(self.channel_id)
        guild = interaction.guild
        if room is None or guild is None:
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
        vc = guild.get_channel(self.channel_id)
        if not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        new_limit = _gr_mode_limit(room["game"], new_mode)
        new_locked = C.GAME_ROOM_MODES[new_mode][4]
        room["mode"] = new_mode
        room["limit_n"] = new_limit
        room["locked"] = new_locked
        room["status_text"] = _gr_default_status(room["game"], new_mode, new_limit)
        _gr_save(room)
        _gr_save_preset(guild.id, room["owner_id"], room["game"], room["emoji"],
                        new_mode, room["status_text"])
        ows = _gr_build_overwrites(
            guild, room["owner_id"], new_mode, new_locked,
            room["permitted_ids"], room["blocked_ids"],
            limit_n=new_limit, vc=vc)
        edits = {"overwrites": ows, "user_limit": new_limit or None}
        if not room["name_pinned"]:
            ok, _ = _gr_can_rename(vc.id)
            if ok:
                edits["name"] = _gr_channel_name(room["emoji"], room["game"], new_mode)
        try:
            await vc.edit(**edits, reason=f"mode switch → {new_mode}")
            if "name" in edits:
                _gr_record_rename(vc.id)
        except Exception:
            pass
        await _gr_apply_status(vc, room["status_text"])
        await _gr_refresh_panel(room, vc)
        await _gr_refresh_lfg(room, vc)
        m_icon, m_en, m_ar, _, _ = _gr_mode_meta(new_mode)
        await interaction.followup.send(
            f"✅ تحولت الروم فورًا إلى **{m_icon} {m_en}** ({m_ar})!", ephemeral=True)
        self.stop()

    @discord.ui.button(label="🌐 General", style=discord.ButtonStyle.secondary, custom_id="grm_general")
    async def sw_gen(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch(interaction, "general")

    @discord.ui.button(label="⚔️ Squad", style=discord.ButtonStyle.success, custom_id="grm_squad")
    async def sw_sq(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch(interaction, "squad")

    @discord.ui.button(label="🔺 Trio (3)", style=discord.ButtonStyle.primary, custom_id="grm_trio")
    async def sw_trio(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch(interaction, "trio")

    @discord.ui.button(label="✌️ Duo (2)", style=discord.ButtonStyle.primary, custom_id="grm_duo")
    async def sw_duo(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch(interaction, "duo")

    @discord.ui.button(label="🧍 Solo (1)", style=discord.ButtonStyle.danger, custom_id="grm_solo")
    async def sw_solo(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch(interaction, "solo")


class GameRenameModal(_SafeModal, title="✏️ تغيير اسم الروم | Rename Room"):
    new_name = discord.ui.Label(text="الاسم الجديد | New name", component=discord.ui.TextInput(max_length=40))

    def __init__(self, channel_id: int):
        super().__init__()
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction):
        room = _gr_row(self.channel_id)
        if room is None or interaction.guild is None:
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
        val = str(self.new_name.component.value).strip()
        if not val:
            return await interaction.response.send_message("❌ الاسم فاضي.", ephemeral=True)
        if staff_level(interaction.user) < 3 and (
                profanity_hit(val) is not None or _has_blocked_link(val)):
            return await interaction.response.send_message("❌ الاسم ده غير مسموح به.", ephemeral=True)
        ok, wait = _gr_can_rename(self.channel_id)
        if not ok:
            return await interaction.response.send_message(
                f"⏳ استنى {wait} ثانية قبل تغيير الاسم تاني (حد ديسكورد: مرتين كل 10 دقايق).",
                ephemeral=True)
        vc = interaction.guild.get_channel(self.channel_id)
        if not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            await vc.edit(name=val[:100], reason="rename game room")
            _gr_record_rename(vc.id)
        except Exception as ex:
            return await interaction.followup.send(f"❌ {ex}", ephemeral=True)
        room["name_pinned"] = True  # التسمية اليدوية تثبّت الاسم تلقائيًا
        _gr_save(room)
        await _gr_refresh_panel(room, vc)
        await interaction.followup.send(
            f"✅ تم تغيير الاسم إلى `{val}` (وتم تثبيت الاسم تلقائيًا).", ephemeral=True)


class GameStatusModal(_SafeModal, title="💬 حالة الفويس الحيّة | Voice Status"):
    status_f = discord.ui.Label(text="الحالة (تظهر تحت اسم الروم)", component=discord.ui.TextInput(
         max_length=80,
        placeholder="مثال: 🎯 Ranked • محتاجين +2 مايك"))

    def __init__(self, channel_id: int):
        super().__init__()
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction):
        room = _gr_row(self.channel_id)
        if room is None or interaction.guild is None:
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
        val = str(self.status_f.component.value).strip()
        if staff_level(interaction.user) < 3 and (
                profanity_hit(val) is not None or _has_blocked_link(val)):
            return await interaction.response.send_message("❌ النص ده غير مسموح به.", ephemeral=True)
        vc = interaction.guild.get_channel(self.channel_id)
        if not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        room["status_text"] = val
        _gr_save(room)
        await _gr_apply_status(vc, val)
        await _gr_refresh_panel(room, vc)
        await _gr_refresh_lfg(room, vc)
        await interaction.followup.send(f"💬 اتحدّثت حالة الفويس: `{val}`", ephemeral=True)


class GameStatusView(_SafeView):
    """اختيار حالة فويس جاهزة أو كتابة حالة مخصصة."""
    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = channel_id
        opts = [discord.SelectOption(label=txt[:100], value=f"{em} {txt}", emoji=em)
                for em, txt in C.GAME_ROOM_STATUS_PRESETS]
        sel = discord.ui.Select(
            placeholder="💬 اختار حالة جاهزة", options=opts,
            custom_id="grs_preset", row=0)
        sel.callback = self._pick
        self.add_item(sel)

    async def _pick(self, interaction: discord.Interaction):
        val = (interaction.data or {}).get("values", [""])[0]
        room = _gr_row(self.channel_id)
        if room is None or interaction.guild is None:
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
        vc = interaction.guild.get_channel(self.channel_id)
        if not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        room["status_text"] = val
        _gr_save(room)
        await _gr_apply_status(vc, val)
        await _gr_refresh_panel(room, vc)
        await _gr_refresh_lfg(room, vc)
        await interaction.followup.send(f"💬 حالة الفويس: `{val}`", ephemeral=True)
        self.stop()

    @discord.ui.button(label="✏️ كتابة حالة مخصصة", style=discord.ButtonStyle.primary,
                       custom_id="grs_custom", row=1)
    async def custom_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(GameStatusModal(self.channel_id))

    @discord.ui.button(label="🧹 مسح الحالة", style=discord.ButtonStyle.secondary,
                       custom_id="grs_clear", row=1)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        room = _gr_row(self.channel_id)
        if room is None or interaction.guild is None:
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        vc = interaction.guild.get_channel(self.channel_id)
        if not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        room["status_text"] = ""
        _gr_save(room)
        await _gr_apply_status(vc, "")
        await _gr_refresh_panel(room, vc)
        await interaction.followup.send("🧹 تم مسح حالة الفويس.", ephemeral=True)
        self.stop()


class GamePermitSelectView(_SafeView):
    """✅ السماح لعضو بالدخول حتى والروم مقفولة أو Solo."""
    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = channel_id
        usel = discord.ui.UserSelect(
            placeholder="✅ اختار العضو المسموح له",
            custom_id="grp_permit_user")
        usel.callback = self._pick
        self.add_item(usel)

    async def _pick(self, interaction: discord.Interaction):
        room = _gr_row(self.channel_id)
        guild = interaction.guild
        if room is None or guild is None:
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
        uid = int((interaction.data or {}).get("values", ["0"])[0])
        target = guild.get_member(uid)
        if target is None or target.bot:
            return await interaction.response.send_message("❌ اختار عضو حقيقي.", ephemeral=True)
        vc = guild.get_channel(self.channel_id)
        if not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        if uid not in room["permitted_ids"]:
            room["permitted_ids"].append(uid)
        if uid in room["blocked_ids"]:
            room["blocked_ids"].remove(uid)
        _gr_save(room)
        try:
            ows = _gr_build_overwrites(
                guild, room["owner_id"], room["mode"], room["locked"],
                room["permitted_ids"], room["blocked_ids"],
                limit_n=room["limit_n"], vc=vc)
            await vc.edit(overwrites=ows, reason="permit member in game room")
        except Exception:
            pass
        await interaction.followup.send(
            f"✅ تم السماح لـ {target.mention} بدخول الروم في أي وقت.", ephemeral=True)
        self.stop()


class GameBlockSelectView(_SafeView):
    """🚫 حظر عضو وفصله من الروم — مع حماية كاملة للإدارة."""
    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = channel_id
        usel = discord.ui.UserSelect(
            placeholder="🚫 اختار العضو المراد حظره",
            custom_id="grp_block_user")
        usel.callback = self._pick
        self.add_item(usel)

    async def _pick(self, interaction: discord.Interaction):
        room = _gr_row(self.channel_id)
        guild = interaction.guild
        if room is None or guild is None:
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
        uid = int((interaction.data or {}).get("values", ["0"])[0])
        if uid == room["owner_id"]:
            return await interaction.response.send_message("❌ مينفعش تحظر نفسك!", ephemeral=True)
        target = guild.get_member(uid)
        if target is None or target.bot:
            return await interaction.response.send_message("❌ اختار عضو حقيقي.", ephemeral=True)
        # حماية رتب الإدارة من البلوك والفصل
        if _is_exempt(guild, target) or staff_level(target) >= 2:
            return await interaction.response.send_message(
                "❌ ممنوع حظر أو فصل أحد أعضاء الإدارة.", ephemeral=True)
        vc = guild.get_channel(self.channel_id)
        if not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        if uid not in room["blocked_ids"]:
            room["blocked_ids"].append(uid)
        if uid in room["permitted_ids"]:
            room["permitted_ids"].remove(uid)
        _gr_save(room)
        if target.voice and target.voice.channel and target.voice.channel.id == vc.id:
            try:
                await target.move_to(None, reason="blocked from game room")
            except Exception:
                pass
        try:
            ows = _gr_build_overwrites(
                guild, room["owner_id"], room["mode"], room["locked"],
                room["permitted_ids"], room["blocked_ids"],
                limit_n=room["limit_n"], vc=vc)
            await vc.edit(overwrites=ows, reason="block member in game room")
        except Exception:
            pass
        await interaction.followup.send(
            f"🚫 تم حظر {target.display_name} وفصله من الروم.", ephemeral=True)
        self.stop()


class GameTransferSelectView(_SafeView):
    """👑 تسليم ملكية روم اللعبة يدويًا لعضو آخر."""
    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = channel_id
        usel = discord.ui.UserSelect(
            placeholder="👑 اختار المالك الجديد",
            custom_id="grp_transfer_user")
        usel.callback = self._pick
        self.add_item(usel)

    async def _pick(self, interaction: discord.Interaction):
        room = _gr_row(self.channel_id)
        guild = interaction.guild
        if room is None or guild is None:
            return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
        if interaction.user.id != room["owner_id"] and staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ لصاحب الروم فقط.", ephemeral=True)
        uid = int((interaction.data or {}).get("values", ["0"])[0])
        target = guild.get_member(uid)
        if target is None or target.bot:
            return await interaction.response.send_message("❌ اختار عضو حقيقي.", ephemeral=True)
        if uid == room["owner_id"]:
            return await interaction.response.send_message("👑 ده المالك أصلًا.", ephemeral=True)
        vc = guild.get_channel(self.channel_id)
        if not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        room["owner_id"] = uid
        if uid in room["blocked_ids"]:
            room["blocked_ids"].remove(uid)
        _gr_save(room)
        try:
            ows = _gr_build_overwrites(
                guild, uid, room["mode"], room["locked"],
                room["permitted_ids"], room["blocked_ids"],
                limit_n=room["limit_n"], vc=vc)
            await vc.edit(overwrites=ows, reason="transfer game room ownership")
        except Exception:
            pass
        await _gr_refresh_panel(room, vc)
        await _gr_refresh_lfg(room, vc)
        await interaction.followup.send(
            f"👑 تم تسليم ملكية الروم إلى {target.mention}!", ephemeral=True)
        self.stop()


class GameActivitySelectView(_SafeView):
    """🎬 إطلاق نشاط جماعي داخل الفويس (YouTube / Gartic / Chess / Sketch / Putt / Letter)."""
    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = channel_id
        opts = [discord.SelectOption(label=name, value=key, emoji=em)
                for key, em, name, _ in C.VOICE_ACTIVITIES]
        sel = discord.ui.Select(
            placeholder="🎬 اختار النشاط الجماعي",
            options=opts, custom_id="grp_activity_pick")
        sel.callback = self._pick
        self.add_item(sel)

    async def _pick(self, interaction: discord.Interaction):
        key = (interaction.data or {}).get("values", [""])[0]
        item = next((x for x in C.VOICE_ACTIVITIES if x[0] == key), None)
        if item is None or interaction.guild is None:
            return await interaction.response.send_message("❌ نشاط غير معروف.", ephemeral=True)
        vc = interaction.guild.get_channel(self.channel_id)
        if not isinstance(vc, discord.VoiceChannel):
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        _, em, name, app_id = item
        try:
            inv = await vc.create_invite(
                max_age=3600,
                target_type=discord.InviteTarget.embedded_application,
                target_application_id=app_id,
                reason=f"voice activity: {name}")
            await vc.send(C.bidi_fix(
                f"{em} **{interaction.user.display_name}** بدأ نشاط **{name}**!\n"
                f"⏳ صلاحية رابط الجلسة: **ساعة واحدة** (`1 Hour`)\n"
                f"👉 اضغط هنا للانضمام معًا:\n"
                f"\u200e{inv.url}"
            ))
            await interaction.followup.send(f"✅ تم إطلاق **{em} {name}** في شات الروم!", ephemeral=True)
        except Exception as ex:
            await interaction.followup.send(
                f"❌ مقدرتش أطلق النشاط (اتأكد من صلاحية Create Invite للبوت): {ex}",
                ephemeral=True)
        self.stop()


@bot.tree.command(name="gameroom",
                  description="🎮 لوحة تحكم روم اللعبة الصوتي النشط | Your active game room")
@app_commands.guild_only()
async def gameroom_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    row = _db.execute(
        "SELECT channel_id FROM game_rooms WHERE guild_id=? AND owner_id=?",
        (interaction.guild_id, interaction.user.id)).fetchone()
    if row is None and interaction.user.voice and interaction.user.voice.channel:
        r2 = _gr_row(interaction.user.voice.channel.id)
        if r2 and r2["owner_id"] == interaction.user.id:
            row = (r2["channel_id"],)
    if row is None:
        return await interaction.response.send_message(
            f"❌ معندكش روم لعبة نشطة — اعمل واحدة من `{C.CH_GAME_PLAY}` أو ادخل `{C.CH_GAME_JOIN}`.",
            ephemeral=True)
    room = _gr_row(row[0])
    vc = interaction.guild.get_channel(row[0])
    if room is None or not isinstance(vc, discord.VoiceChannel):
        return await interaction.response.send_message("❌ الروم اتقفلت.", ephemeral=True)
    await interaction.response.send_message(
        content=f"📍 رومك النشطة: {vc.mention} (افتح شات الفويس للتحكم السريع)",
        embed=_gr_panel_embed(room, vc), ephemeral=True)


# ══════════════════════ التذاكر ══════════════════════
async def _create_ticket(
    interaction,
    kind_key,
    kind_label,
    intro: str = "",
    application_data: dict | None = None,
):
    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member):
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    cat = discord.utils.get(guild.categories, name=C.CAT_SHOP)
    if cat is None and hasattr(C, "CAT_TICKETS"):
        cat = discord.utils.get(guild.categories, name=C.CAT_TICKETS)
    if cat is None:
        return await interaction.response.send_message(
            "⚠️ متجهزش — شغّل `/setup`", ephemeral=True)
    inflight_key = ("ticket", guild.id, member.id)
    if inflight_key in _USER_CREATE_INFLIGHT:
        return await interaction.response.send_message(
            "⏳ جاري فتح تذكرتك بالفعل — انتظر ثانية.", ephemeral=True)
    _USER_CREATE_INFLIGHT.add(inflight_key)
    try:
        # تذكرة مفتوحة بالفعل؟
        for ch in cat.text_channels:
            if ch.topic and ch.topic.startswith("ticket|") and \
                    ch.topic.split("|")[1] == str(member.id):
                return await interaction.response.send_message(
                    f"📍 عندك تذكرة مفتوحة بالفعل: {ch.mention}", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        overwrites = {
            guild.default_role: ov(view_channel=False, **_ZERO_NOISE_MEMBER_LOCK),
            guild.me: ov(view_channel=True, send_messages=True, manage_channels=True),
            member: ov(view_channel=True, send_messages=True,
                       read_message_history=True, attach_files=True,
                       embed_links=True, **_ZERO_NOISE_MEMBER_LOCK),
            **staff_ows(guild, manage=True, support_manage=True),
        }
        prefix = {"support": "دعم", "streamer": "ستريمر", "princess": "أميرات",
                  "appeal": "استئناف"}[kind_key]
        try:
            ch = await cat.create_text_channel(
                f"{prefix}-{member.display_name}"[:100],
                overwrites=overwrites,
                topic=f"ticket|{member.id}|{kind_key}",
                reason=f"تذكرة {kind_key}")
        except Exception as e:
            return await interaction.followup.send(f"❌ {e}", ephemeral=True)
        if application_data is not None:
            if kind_key != "streamer":
                try:
                    await ch.delete(reason="رفض بيانات طلب ستريمر على نوع تذكرة غير مطابق")
                except Exception:
                    log.exception("تعذّر حذف تذكرة بنوع بيانات غير مطابق: %s", ch.id)
                return await interaction.followup.send(
                    "❌ نوع التذكرة لا يطابق بيانات طلب صانع المحتوى.", ephemeral=True
                )
            try:
                _save_streamer_application(
                    guild.id, member.id, ch.id, application_data,
                )
            except Exception as e:
                log.exception("تعذّر حفظ طلب الستريمر للتذكرة %s", ch.id)
                try:
                    await ch.delete(reason="تعذّر حفظ سجل طلب صانع المحتوى")
                except Exception:
                    log.exception("تعذّر حذف تذكرة بلا سجل طلب: %s", ch.id)
                return await interaction.followup.send(
                    f"❌ ماقدرتش أحفظ طلبك بأمان؛ حاول تاني أو تواصل مع الإدارة. ({e})",
                    ephemeral=True,
                )
        intro_map = {
            "support": "اكتب مشكلتك بالتفصيل — فريق الدعم معاك قريبًا.\nDescribe your issue — support will reply soon.",
            "streamer": "الإدارة هتراجع طلبك من أزرار القبول أو الرفض.\nStaff: review the application, then approve or reject it.",
            "princess": "ابعتي رسالة قصيرة عن نفسك — والفريق هيراجع طلبك.\nSay a bit about yourself — staff will review.",
            "appeal": "فريق الإدارة هيراجع حالك بإنصاف — اكتب بصراحة والقرار هيوصلك هنا.\nStaff will review your case fairly — write honestly, the decision comes here.",
        }
        e = discord.Embed(title=f"{kind_label} | Ticket",
                          description=f"{member.mention}\n\n{intro_map.get(kind_key, '')}"
                                      + (f"\n\n📋 **طلبك:**\n{intro}" if intro else ""),
                          color=0x95A5A6, timestamp=discord.utils.utcnow())
        e.set_footer(text=f"ticket:{kind_key} • اضغط 🔒 للإغلاق + حفظ transcript")
        view = StreamerTicketCloseView() if kind_key == "streamer" else TicketCloseView()
        await ch.send(embed=e, view=view)
        await interaction.followup.send(f"✅ تذكرتك جاهزة: {ch.mention}",
                                        ephemeral=True)
    finally:
        _USER_CREATE_INFLIGHT.discard(inflight_key)
# ══════════════════════ الخبرة (شات + فويس) ══════════════════════
XP_COOLDOWN = {}   # (guild, user) -> ts
VOICE_XP = {}      # (guild, user) -> ts
CHAT_XP_COOLDOWN = C.CHAT_XP_COOLDOWN


def db_add_xp(guild_id, user_id, amount) -> tuple:
    """يضيف/يخصم خبرة إجمالية (ويسجّل الإضافات الموجبة في الشهري والأسبوعي) ويرجع (old, new)."""
    row = _db.execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?",
                      (guild_id, user_id)).fetchone()
    old = row[0] if row else 0
    new = max(0, old + amount)
    _db.execute("INSERT INTO xp (guild_id, user_id, xp) VALUES (?,?,?) "
                "ON CONFLICT(guild_id, user_id) DO UPDATE SET xp=excluded.xp",
                (guild_id, user_id, new))
    if amount > 0:
        now_c = C.now_cairo()
        month = now_c.strftime("%Y-%m")
        week = now_c.strftime("%G-W%V")
        _db.execute("INSERT INTO xp_month (guild_id, user_id, month, xp) VALUES (?,?,?,?) "
                    "ON CONFLICT(guild_id, user_id, month) "
                    "DO UPDATE SET xp = xp_month.xp + excluded.xp",
                    (guild_id, user_id, month, amount))
        _db.execute("INSERT INTO xp_week (guild_id, user_id, week, xp) VALUES (?,?,?,?) "
                    "ON CONFLICT(guild_id, user_id, week) "
                    "DO UPDATE SET xp = xp_week.xp + excluded.xp",
                    (guild_id, user_id, week, amount))
    _db.commit()
    return old, new


async def award_xp_async(guild: discord.Guild, member: discord.Member, amount: int) -> tuple[int, int]:
    """مسار موحّد لمنح الخبرة: يحدّث XP + الشهري/الأسبوعي + يمنح رتب المستوى التلقائية عند الترقية."""
    old, new = db_add_xp(guild.id, member.id, amount)
    if amount > 0 and level_of(new) > level_of(old):
        try:
            await grant_level_roles(member, level_of(new))
        except Exception:
            pass
    return old, new


def _compute_progression_rank(member: discord.Member, cur_level: int) -> tuple[str, int, int]:
    """يحسب أعلى رتبة مستحقة في سلّم الترقي بناءً على المستوى + الاستمرارية (أيام التواجد أو ستريك /daily).
    يرجع: (اسم الرتبة المستحقة، عدد أيام التواجد بالسيرفر، ستريك /daily)."""
    days_in = 0
    if getattr(member, "joined_at", None) is not None:
        try:
            days_in = max(0, (discord.utils.utcnow() - member.joined_at).days)
        except Exception:
            days_in = 0
    streak_n = 0
    try:
        st = _db.execute(
            "SELECT streak FROM daily_streak WHERE guild_id=? AND user_id=?",
            (member.guild.id, member.id)).fetchone()
        if st:
            streak_n = int(st[0] or 0)
    except Exception:
        pass
    chosen = C.GAMER_ROLE
    for req_lvl, fast_lvl, min_days, min_streak, role_name in C.LEVEL_PROGRESSION:
        qualifies_normal = (cur_level >= req_lvl)
        qualifies_consistent = (
            cur_level >= fast_lvl
            and (min_days > 0 or min_streak > 0)
            and (days_in >= min_days or streak_n >= min_streak)
        )
        if qualifies_normal or qualifies_consistent:
            chosen = role_name
    return chosen, days_in, streak_n


async def grant_level_roles(member: discord.Member, new_level: int) -> list[str]:
    """سلّم الترقي التلقائي الذكي بالمستويات + الاستمرارية:
    🎮 Gamer (البداية عند التفعيل) ← ⚡ Active (L5 أو L3+استمرارية) ← 🔥 Veteran (L10 أو L8+استمرارية)
    ← 🦁 Brotherhood (L18 أو L15+استمرارية) ← 👑 Legend (L30 أو L25+استمرارية).
    يمنح أعلى رتبة مستحقة ويزيل رتب السلّم الأقل للحفاظ على نظافة الرتب وإبراز اللون الأعلى."""
    if member.bot or member.guild is None:
        return []
    target_name, _days_in, _streak_n = _compute_progression_rank(member, new_level)
    target_role = get_role(member.guild, target_name)
    if target_role is None:
        return []
    me_top = member.guild.me.top_role if member.guild.me else None
    if me_top and target_role >= me_top:
        return []
    granted = []
    if target_role not in member.roles:
        try:
            await member.add_roles(target_role, reason=f"سلّم الترقي التلقائي — مستوى {new_level}")
            granted.append(target_name)
        except Exception:
            pass
    # إزالة رتب السلّم الأقل فقط (كل رتبة أعلى تحمل صلاحيات المراحل السابقة كاملة!)
    lower_to_remove = []
    for rname in C.PROGRESSION_ROLE_NAMES:
        if rname == target_name:
            continue
        rr = get_role(member.guild, rname)
        if rr and rr in member.roles and (not me_top or rr < me_top):
            lower_to_remove.append(rr)
    if lower_to_remove:
        try:
            await member.remove_roles(*lower_to_remove, reason=f"ترقية سلّم المستوى إلى {target_name}")
        except Exception:
            pass
    return granted


def _levelup_target(guild, fallback):
    """روم الترقيات لو موجود — وإلا الروم الحالي."""
    ch = discord.utils.get(getattr(guild, "text_channels", []) or [],
                           name=C.CH_LEVELUP)
    return ch if isinstance(ch, discord.TextChannel) else fallback


async def give_chat_xp(message: discord.Message, member: discord.Member):
    now = time.time()
    key = (message.guild.id, member.id)
    last = XP_COOLDOWN.get(key, 0)
    if now - last < CHAT_XP_COOLDOWN:
        return
    XP_COOLDOWN[key] = now
    amount = random.randint(C.XP_MIN, C.XP_MAX)
    old, new = db_add_xp(message.guild.id, member.id, amount)
    old_lvl, new_lvl = level_of(old), level_of(new)
    if new_lvl > old_lvl:
        target = _levelup_target(message.guild, message.channel)
        try:
            await target.send(
                f"🎉 **{member.mention} وصل للمستوى {new_lvl}!**\n"
                "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
                f"شوية كمان والمستوى **{new_lvl + 1}** في انتظارك — كمّل ⚡")
        except Exception:
            pass
        granted = await grant_level_roles(member, new_lvl)
        if granted:
            try:
                await target.send(f"🎁 واخد رتبة **{granted[0]}**!", delete_after=15)
            except Exception:
                pass


@tasks.loop(seconds=C.VOICE_XP_INTERVAL)
async def voice_xp_task():
    """نقاط الفويس: شخصين فأكثر + بدون Deaf + بدون AFK → خبرة كل دقيقة."""
    try:
        now = time.time()
        for guild in list(bot.guilds):
            try:
                for vc in list(guild.voice_channels):
                    if vc.name in (C.CH_AFK, C.CH_TEMP_VOICE) or vc == guild.afk_channel:
                        continue
                    eligible = []
                    for m in vc.members:
                        if m.bot:
                            continue
                        st = m.voice
                        if st is None or st.deaf or st.self_deaf or st.afk:
                            continue
                        eligible.append(m)
                    if len(eligible) < 2:
                        continue
                    try:
                        F.record_voice_pairs(guild.id, [m.id for m in eligible])
                    except Exception:
                        pass
                    for m in eligible:
                        key = (guild.id, m.id)
                        if now - VOICE_XP.get(key, 0) < C.VOICE_XP_INTERVAL:
                            continue
                        VOICE_XP[key] = now
                        amount = random.randint(C.XP_MIN, C.XP_MAX)
                        old, new = db_add_xp(guild.id, m.id, amount)
                        if level_of(new) > level_of(old):
                            try:
                                await grant_level_roles(m, level_of(new))
                            except Exception:
                                pass
            except Exception as ex:
                print(f"[voice-xp] {guild.id}: {ex}")
    except Exception as ex:
        print(f"[voice-xp] {ex}")


@voice_xp_task.before_loop
async def _before_vxp():
    await bot.wait_until_ready()


# ══════════════════════ أنظمة التنشيط ══════════════════════
# كسر الجليد • مكافأة يومية • LFG تفاعلي • بطولات مصغرة
# تقييم البائعين • بلاغ سري • تصويت يومي — كلها بدون أي شبه قمار


# ── 1) روم كسر الجليد: مكافأة XP مرة واحدة لأول تعريف حقيقي ──
async def handle_intro_xp(message: discord.Message, member: discord.Member):
    """أول رسالة تعريف حقيقية في روم التعارف = +XP مرة واحدة بس."""
    if C.normalize_discord_name(message.channel.name) != C.normalize_discord_name(C.CH_INTRO):
        return
    content = (message.content or "").strip()
    if len(content) < 10:          # تعريف حقيقي مش "hi" أو كلمة واحدة
        return
    row = _db.execute("SELECT 1 FROM intro_done WHERE guild_id=? AND user_id=?",
                      (message.guild.id, member.id)).fetchone()
    if row:
        return
    _db.execute("INSERT OR IGNORE INTO intro_done (guild_id, user_id, created_at) "
                "VALUES (?,?,?)", (message.guild.id, member.id, time.time()))
    _db.commit()
    await award_xp_async(message.guild, member, C.INTRO_XP_BONUS)
    try:
        await message.reply(
            f"🎉 أول تعريف ليك في السيرفر = **+{C.INTRO_XP_BONUS} XP**! نورت البيت\n"
            "───────────────\n"
            f"Your first intro = **+{C.INTRO_XP_BONUS} XP** bonus!")
    except Exception:
        pass


# ── 2) /daily — مكافأة يومية متصاعدة بالاستمرار ──
@bot.tree.command(name="daily",
                  description="مكافأة يومية متصاعدة — كل يوم تشيك والخبرة بتكبر")
async def daily_cmd(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    now = C.now_cairo()
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    two_days_ago = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    next_mid = datetime.combine(now.date() + timedelta(days=1),
                                datetime.min.time(),
                                tzinfo=C.BOT_TZ)
    row = _db.execute("SELECT last_claim, streak, total FROM daily_streak "
                      "WHERE guild_id=? AND user_id=?",
                      (interaction.guild.id, interaction.user.id)).fetchone()
    if row and row[0] == today:
        e = discord.Embed(
            title="🎁 المكافأة اليومية — استلمتها النهارده!",
            description=(f"🔥 ستريكك الحالي: **{row[1]} يوم متواصل**\n"
                         f"📅 المكافأة الجاية: {C.discord_ts_full(next_mid)}\n"
                         "كمّل تشيك كل يوم عشان الخبرة تزيد!"),
            color=0xF1C40F)
        return await interaction.response.send_message(embed=e, ephemeral=True)
    shield_used = False
    if row and row[0] == yesterday:
        streak = row[1] + 1
    elif row and row[0] == two_days_ago and row[1] > 0 and F.consume_streak_shield(interaction.guild.id, interaction.user.id):
        streak = row[1] + 1
        shield_used = True
    else:
        streak = 1
    xp = min(C.DAILY_BASE_XP + (streak - 1) * C.DAILY_STEP_XP, C.DAILY_MAX_XP)
    old, new = await award_xp_async(interaction.guild, interaction.user, xp)
    _db.execute(
        "INSERT INTO daily_streak (guild_id, user_id, last_claim, streak, total) "
        "VALUES (?,?,?,?,?) ON CONFLICT(guild_id, user_id) DO UPDATE SET "
        "last_claim=excluded.last_claim, streak=excluded.streak, total=excluded.total",
        (interaction.guild.id, interaction.user.id, today, streak,
         (row[2] if row else 0) + xp))
    _db.commit()
    # فحص ترقية الاستمرارية بعد تحديث الستريك (قد يرقّي العضو فورًا في سلّم Gamer → Legend!)
    promo_line = ""
    try:
        promoted = await grant_level_roles(interaction.user, level_of(new))
        if promoted:
            promo_line = f"\n🎉 **ترقية استمرارية!** حصلت تلقائيًا على رتبة **{promoted[0]}**!"
    except Exception:
        pass
    keep = ("🛡️ **حرس الستريك أنقذ ستريكك تلقائيًا!** استمر!"
            if shield_used else
            (f"استمرت **{streak}** يوم ورا بعض — استمر!" if streak > 1 else "ابدأ ستريك — بكره تاني!"))
    e = discord.Embed(
        title=f"🎁 المكافأة اليومية — يوم {streak} متواصل!",
        description=(
            f"✅ واخد **+{xp} XP**\n"
            f"📈 كل يوم تشيك فيه = +{C.DAILY_STEP_XP} زيادة "
            f"(بحد أقصى {C.DAILY_MAX_XP})\n"
            f"📅 المكافأة الجاية: {C.discord_ts_full(next_mid)}\n"
            f"{keep}{promo_line}\n"
            "───────────────\n"
            f"Daily streak: day **{streak}** — come back tomorrow!"),
        color=0x2ECC71)
    e.set_thumbnail(url=interaction.user.display_avatar.url)
    await interaction.response.send_message(embed=e, ephemeral=True)


# ── 3) تم إلغاء أمر البحث عن فريق (/team / /lfg) — اللعب مباشر عبر روومات الألعاب الذكية ──
# ══════════════════════ لوحة إدارة الرومات الذكية (إنشاء + تعديل + تنسيق محتوى) ══════════════════════
def admin_rooms_panel_embed() -> discord.Embed:
    return discord.Embed(
        title="🛠️ لوحة إدارة الرومات ｜ 𝗦𝘁𝗮𝗳𝗳 𝗥𝗼𝗼𝗺 𝗠𝗮𝗻𝗮𝗴𝗲𝗿",
        description=(
            "### ✦ **تحكّم كامل في رومات السيرفر بضغطة زر**\n"
            "> ➕ **إنشاء روم جديدة:** اختر القسم والنوع واللون، واكتب اسم الروم وتفاصيلها ومحتواها — "
            "والبوت يجمّل الاسم تلقائيًا (أول حرف كبير مضلّع + تنسيقات ديسكورد `###` • `**Bold**` • `>` • `-#`) ويثبّت اللوحة جواها!\n"
            "> ✏️ **تعديل روم / محتوى:** غيّر الاسم أو الوصف، انشر/حدّث رسالة منسّقة ومثبتة، أو اقفل/افتح الكتابة ووضع الصور والفيديو.\n"
            "> 🗑️ **حذف روم:** حذف آمن مع خطوة تأكيد وتسجيل فوري في سجل السيرفر.\n"
            "-# ✦ Staff Level 3+ Only • Auto-Beautifies English Names & Discord Formatting"),
        color=0x5865F2, timestamp=discord.utils.utcnow())


def _parse_color_input(raw: str, default: int = 0x5865F2) -> int:
    s = (raw or "").strip().lower().lstrip("#")
    if s in C.PRESET_COLORS:
        return C.PRESET_COLORS[s][1]
    ar_map = {
        "أحمر": 0xFF0000, "احمر": 0xFF0000,
        "أخضر": 0x53FC18, "اخضر": 0x53FC18,
        "أسود": 0x111111, "اسود": 0x111111,
        "أزرق": 0x1877F2, "ازرق": 0x1877F2,
        "بنفسجي": 0x9146FF, "ذهبي": 0xF1C40F,
    }
    if s in ar_map:
        return ar_map[s]
    if len(s) == 6 and all(ch in "0123456789abcdef" for ch in s):
        try:
            return int(s, 16)
        except Exception:
            pass
    return default


class AdminCreateRoomModal(_SafeModal, title="➕ إنشاء روم جديدة وتنسيق محتواها"):
    room_name = discord.ui.Label(text="اسم الروم | Room Name", component=discord.ui.TextInput(
        placeholder="مثال: 🎮・valorant-فالورانت أو 📰・عروض-الألعاب",
        max_length=90))
    room_topic = discord.ui.Label(text="وصف الروم (Topic) — يظهر أعلى القناة", component=discord.ui.TextInput(
        placeholder="مثال: كل أخبار وتحديثات لعبة فالورانت",
        required=False, max_length=250))
    content_title = discord.ui.Label(text="عنوان اللوحة المثبتة جوه الروم (اختياري)", component=discord.ui.TextInput(
        placeholder="مثال: مرحبًا بك في ساحة فالورانت",
        required=False, max_length=120))
    content_body = discord.ui.Label(text="محتوى وتفاصيل الروم (يُنسّق ويُثبّت تلقائيًا)", component=discord.ui.TextInput(
        placeholder="اكتب كل التفاصيل أو القواعد أو المعلومات — سطر لكل نقطة...",
        style=discord.TextStyle.paragraph, required=False, max_length=2000))

    def __init__(self, category_id: int, room_kind: str, color_key: str):
        super().__init__()
        self.category_id = category_id
        self.room_kind = room_kind
        self.color_key = color_key

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        if staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ للإدارة فقط.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)

        cat = guild.get_channel(self.category_id)
        if not isinstance(cat, discord.CategoryChannel):
            cat = None
        name = C.beautify_channel_name(
            str(self.room_name.component.value), is_voice=(self.room_kind == "voice"))
        topic = C.proper_english_case(str(self.room_topic.component.value or "").strip())[:250]
        c_title = str(self.content_title.component.value or "").strip()
        c_body = str(self.content_body.component.value or "").strip()
        color_int = _parse_color_input(self.color_key, 0x5865F2)
        sows = staff_ows(guild)

        try:
            if self.room_kind == "voice":
                ows = {**verified_ows(guild, send=False), **sows}
                ch = await guild.create_voice_channel(
                    name, category=cat, overwrites=ows,
                    reason=f"AdminRoomManager by {interaction.user}")
            else:
                if self.room_kind == "readonly":
                    ows = {**verified_ows(guild, send=False), **panel_staff_ows(guild)}
                elif self.room_kind == "media":
                    ows = media_ows(guild)
                else:
                    ows = {**verified_ows(guild), **sows}
                ch = await guild.create_text_channel(
                    name, category=cat, topic=topic or None, overwrites=ows,
                    reason=f"AdminRoomManager by {interaction.user}")
                if self.room_kind == "media":
                    def _add_m(d):
                        lst = d.setdefault("media_channels", [])
                        if ch.id not in lst:
                            lst.append(ch.id)
                    cfg_update(guild.id, _add_m)
        except Exception as ex:
            return await interaction.followup.send(f"❌ مقدرتش أعمل الروم: {ex}", ephemeral=True)

        # نشر وتنسيق المحتوى التلقائي المثبت داخل الروم إن وُجد
        posted_note = ""
        if isinstance(ch, discord.TextChannel) and (c_title or c_body):
            emb = C.format_discord_showcase(
                title=c_title or name,
                body=c_body or topic,
                color=color_int,
                subtitle=topic if (topic and c_body) else "",
                footer=f"أُنشئت بواسطة {interaction.user.display_name} • {C.SERVER_NAME_PLAIN}")
            try:
                m = await ch.send(embed=emb)
                try:
                    await m.pin()
                except Exception:
                    pass
                posted_note = "\n✨ تم تنسيق المحتوى بأسلوب ديسكورد وتثبيته داخل الروم!"
            except Exception:
                pass

        await _send_server_log(
            guild, "🛠️ إنشاء روم إدارية | Room Created",
            f"بواسطة {interaction.user.mention}\n"
            f"📌 الروم: {ch.mention} (`{self.room_kind}`)\n"
            f"📂 القسم: `{cat.name if cat else 'بدون قسم'}`", 0x2ECC71)
        await interaction.followup.send(
            f"✅ تم إنشاء الروم {ch.mention} بنجاح!{posted_note}", ephemeral=True)


class AdminRoomWizardView(_SafeView):
    """معالج إنشاء روم إدارية: القسم + النوع + اللون ← ثم فتح نموذج التفاصيل."""
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=180)
        self.category_id = guild.categories[0].id if guild.categories else 0
        self.room_kind = "text"
        self.color_key = "blue"

        cat_opts = [
            discord.SelectOption(label=c.name[:100], value=str(c.id))
            for c in guild.categories[:25]
        ] or [discord.SelectOption(label="بدون قسم", value="0")]
        csel = discord.ui.Select(
            placeholder="1️⃣ اختار القسم (Category)", options=cat_opts,
            custom_id="arm_cat", row=0)
        csel.callback = self._pick_cat
        self.add_item(csel)

        ksel = discord.ui.Select(
            placeholder="2️⃣ اختار نوع الروم وصلاحياتها",
            options=[
                discord.SelectOption(label="💬 شات مفتوح للأعضاء", value="text", emoji="💬"),
                discord.SelectOption(label="📢 للقراءة فقط (أخبار/إعلانات/قواعد)", value="readonly", emoji="📢"),
                discord.SelectOption(label="🖼️ صور وفيديوهات فقط (ميديا)", value="media", emoji="🖼️"),
                discord.SelectOption(label="🔊 روم صوتي (Voice)", value="voice", emoji="🔊"),
            ],
            custom_id="arm_kind", row=1)
        ksel.callback = self._pick_kind
        self.add_item(ksel)

        colsel = discord.ui.Select(
            placeholder="3️⃣ لون لوحة المحتوى (اختياري)",
            options=[
                discord.SelectOption(label=lbl, value=k)
                for k, (lbl, _) in C.PRESET_COLORS.items()
            ],
            custom_id="arm_color", row=2)
        colsel.callback = self._pick_color
        self.add_item(colsel)

    async def _pick_cat(self, interaction: discord.Interaction):
        self.category_id = int((interaction.data or {}).get("values", ["0"])[0])
        await interaction.response.defer()

    async def _pick_kind(self, interaction: discord.Interaction):
        self.room_kind = (interaction.data or {}).get("values", ["text"])[0]
        await interaction.response.defer()

    async def _pick_color(self, interaction: discord.Interaction):
        self.color_key = (interaction.data or {}).get("values", ["blue"])[0]
        await interaction.response.defer()

    @discord.ui.button(label="📝 كتابة الاسم والتفاصيل والمحتوى",
                       style=discord.ButtonStyle.success, custom_id="arm_open_modal", row=3)
    async def open_modal(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(
            AdminCreateRoomModal(self.category_id, self.room_kind, self.color_key))


class AdminEditMetaModal(_SafeModal, title="📝 تعديل اسم ووصف الروم"):
    new_name = discord.ui.Label(text="الاسم الجديد | New Name", component=discord.ui.TextInput(max_length=95))
    new_topic = discord.ui.Label(text="الوصف الجديد (Topic)", component=discord.ui.TextInput(
         required=False, max_length=250))

    def __init__(self, channel: discord.abc.GuildChannel):
        super().__init__()
        self.channel_id = channel.id
        self.new_name.component.default = channel.name[:95]
        if isinstance(channel, discord.TextChannel) and channel.topic:
            self.new_topic.component.default = channel.topic[:250]

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.guild is None or staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ للإدارة فقط.", ephemeral=True)
        ch = interaction.guild.get_channel(self.channel_id)
        if ch is None:
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        is_v = isinstance(ch, discord.VoiceChannel)
        edits = {"name": C.beautify_channel_name(str(self.new_name.component.value), is_voice=is_v)}
        if isinstance(ch, discord.TextChannel):
            edits["topic"] = C.proper_english_case(str(self.new_topic.component.value or "").strip())[:250]
        try:
            await ch.edit(**edits, reason=f"AdminRoomManager edit by {interaction.user}")
            await interaction.followup.send(f"✅ تم تحديث {ch.mention}!", ephemeral=True)
        except Exception as ex:
            await interaction.followup.send(f"❌ {ex}", ephemeral=True)


class AdminPostContentModal(_SafeModal, title="🎨 نشر وتنسيق محتوى احترافي للروم"):
    title_in = discord.ui.Label(text="العنوان الرئيسي | Title", component=discord.ui.TextInput(
         max_length=120))
    subtitle_in = discord.ui.Label(text="سطر تمهيدي مختصر (اختياري)", component=discord.ui.TextInput(
         required=False, max_length=180))
    body_in = discord.ui.Label(text="التفاصيل والمحتوى (سطر لكل نقطة)", component=discord.ui.TextInput(
        style=discord.TextStyle.paragraph, max_length=2500))
    color_in = discord.ui.Label(text="اللون (أحمر/أخضر/أزرق/ذهبي/بنفسجي أو Hex)", component=discord.ui.TextInput(
        default="أزرق", required=False, max_length=20))

    def __init__(self, channel_id: int):
        super().__init__()
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.guild is None or staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ للإدارة فقط.", ephemeral=True)
        ch = interaction.guild.get_channel(self.channel_id)
        if not isinstance(ch, discord.TextChannel):
            return await interaction.response.send_message("❌ اختار قناة نصية.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        col = _parse_color_input(str(self.color_in.component.value or ""), 0x5865F2)
        emb = C.format_discord_showcase(
            title=str(self.title_in.component.value).strip(),
            body=str(self.body_in.component.value).strip(),
            color=col,
            subtitle=str(self.subtitle_in.component.value or "").strip(),
            footer=f"نُشر بواسطة {interaction.user.display_name} • {C.SERVER_NAME_PLAIN}")
        try:
            msg = await ch.send(embed=emb)
            try:
                await msg.pin()
            except Exception:
                pass
            await interaction.followup.send(
                f"✨ تم تنسيق المحتوى ونشره وتثبيته داخل {ch.mention}!", ephemeral=True)
        except Exception as ex:
            await interaction.followup.send(f"❌ {ex}", ephemeral=True)


class AdminEditRoomActionsView(_SafeView):
    """أزرار التحكم السريعة في الروم المختارة للتعديل."""
    def __init__(self, channel_id: int):
        super().__init__(timeout=180)
        self.channel_id = channel_id

    @discord.ui.button(label="📝 الاسم والوصف", style=discord.ButtonStyle.primary,
                       custom_id="arm_act_meta", row=0)
    async def edit_meta(self, interaction: discord.Interaction, button: discord.ui.Button):
        ch = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
        if ch is None:
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.send_modal(AdminEditMetaModal(ch))

    @discord.ui.button(label="🎨 نشر محتوى منسّق ومثبت", style=discord.ButtonStyle.success,
                       custom_id="arm_act_post", row=0)
    async def post_content(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AdminPostContentModal(self.channel_id))

    @discord.ui.button(label="🔒 قفل / فتح الكتابة", style=discord.ButtonStyle.secondary,
                       custom_id="arm_act_lock", row=1)
    async def toggle_lock(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        ch = guild.get_channel(self.channel_id) if guild else None
        if not isinstance(ch, discord.TextChannel):
            return await interaction.response.send_message("❌ للقنوات النصية فقط.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        vr = get_role(guild, C.VERIFIED_ROLE) or guild.default_role
        cur = ch.overwrites_for(vr)
        locked = cur.send_messages is False
        cur.send_messages = True if locked else False
        try:
            await ch.set_permissions(vr, overwrite=cur, reason=f"AdminRoomManager lock by {interaction.user}")
            await interaction.followup.send(
                f"🔓 تم فتح الكتابة في {ch.mention}." if locked else f"🔒 تم قفل الكتابة (قراءة فقط) في {ch.mention}.",
                ephemeral=True)
        except Exception as ex:
            await interaction.followup.send(f"❌ {ex}", ephemeral=True)

    @discord.ui.button(label="🖼️ تبديل وضع صور وفيديو فقط", style=discord.ButtonStyle.secondary,
                       custom_id="arm_act_media", row=1)
    async def toggle_media(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        ch = guild.get_channel(self.channel_id) if guild else None
        if not isinstance(ch, discord.TextChannel):
            return await interaction.response.send_message("❌ للقنوات النصية فقط.", ephemeral=True)
        cfg = get_cfg(guild.id)
        lst = list(cfg.get("media_channels", []))
        if ch.id in lst:
            lst.remove(ch.id)
            state = "❌ تم إلغاء وضع الميديا فقط"
        else:
            lst.append(ch.id)
            state = "🖼️ تم تفعيل وضع الصور والفيديوهات فقط (يمسح النص الفاضي تلقائيًا + يسمح برفع الصور لكل الموثّقين)"
            vr = get_role(guild, C.VERIFIED_ROLE)
            if vr:
                try:
                    cur = ch.overwrites_for(vr)
                    cur.attach_files = True
                    cur.embed_links = True
                    await ch.set_permissions(vr, overwrite=cur,
                                             reason=f"AdminRoomManager media attach_files by {interaction.user}")
                except Exception:
                    pass
        cfg_update(guild.id, lambda d: d.__setitem__("media_channels", lst))
        await interaction.response.send_message(f"{state} في {ch.mention}.", ephemeral=True)


class AdminEditChannelPickView(_SafeView):
    def __init__(self):
        super().__init__(timeout=120)
        csel = discord.ui.ChannelSelect(
            placeholder="✏️ اختار الروم اللي عايز تعدّلها أو تنشر فيها محتوى",
            channel_types=[discord.ChannelType.text, discord.ChannelType.voice],
            custom_id="arm_pick_edit")
        csel.callback = self._pick
        self.add_item(csel)

    async def _pick(self, interaction: discord.Interaction):
        cid = int((interaction.data or {}).get("values", ["0"])[0])
        ch = interaction.guild.get_channel(cid) if interaction.guild else None
        if ch is None:
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        await interaction.response.send_message(
            f"🛠️ اختر الإجراء المطلوب لـ {ch.mention}:",
            view=AdminEditRoomActionsView(ch.id), ephemeral=True)


class AdminDeleteConfirmView(_SafeView):
    def __init__(self, channel_id: int, channel_name: str):
        super().__init__(timeout=60)
        self.channel_id = channel_id
        self.channel_name = channel_name

    @discord.ui.button(label="⚠️ تأكيد الحذف النهائي", style=discord.ButtonStyle.danger,
                       custom_id="arm_del_yes")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        if guild is None or staff_level(interaction.user) < 3:
            return await interaction.response.send_message("❌ للإدارة فقط.", ephemeral=True)
        ch = guild.get_channel(self.channel_id)
        if ch is None:
            return await interaction.response.send_message("❌ الروم محذوفة بالفعل.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            await ch.delete(reason=f"AdminRoomManager delete by {interaction.user}")
            await _send_server_log(
                guild, "🗑️ حذف روم إدارية | Room Deleted",
                f"بواسطة {interaction.user.mention}\nالروم: `#{self.channel_name}`", 0xE74C3C)
            await interaction.followup.send(f"🗑️ تم حذف `#{self.channel_name}` نهائيًا.", ephemeral=True)
        except Exception as ex:
            await interaction.followup.send(f"❌ {ex}", ephemeral=True)
        self.stop()


class AdminDeleteChannelPickView(_SafeView):
    def __init__(self):
        super().__init__(timeout=120)
        csel = discord.ui.ChannelSelect(
            placeholder="🗑️ اختار الروم اللي عايز تحذفها",
            channel_types=[discord.ChannelType.text, discord.ChannelType.voice],
            custom_id="arm_pick_del")
        csel.callback = self._pick
        self.add_item(csel)

    async def _pick(self, interaction: discord.Interaction):
        cid = int((interaction.data or {}).get("values", ["0"])[0])
        ch = interaction.guild.get_channel(cid) if interaction.guild else None
        if ch is None:
            return await interaction.response.send_message("❌ الروم مش موجودة.", ephemeral=True)
        if ch.name in (C.CH_ADMIN_ROOMS, C.CH_PUNISH_LOG, C.CH_SERVER_LOG, C.CH_TRAP):
            return await interaction.response.send_message(
                "🛡️ القناة دي من قنوات الأمان/السجلات الأساسية ومحمية من الحذف.", ephemeral=True)
        await interaction.response.send_message(
            f"⚠️ متأكد إنك عايز تحذف {ch.mention} نهائيًا؟",
            view=AdminDeleteConfirmView(ch.id, ch.name), ephemeral=True)


class AdminRoomManagerView(_SafeView):
    """اللوحة الثابتة في 🛠️・manage-rooms-إدارة-الرومات (للإدارة فقط)."""
    def __init__(self):
        super().__init__(timeout=None)

    def _is_staff(self, interaction: discord.Interaction) -> bool:
        return interaction.guild is not None and isinstance(interaction.user, discord.Member) \
            and staff_level(interaction.user) >= 3

    @discord.ui.button(label="➕ إنشاء روم جديدة | Create Room",
                       style=discord.ButtonStyle.success, custom_id="arm_create", row=0)
    async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._is_staff(interaction):
            return await interaction.response.send_message("❌ للإدارة فقط (مشرف فأعلى).", ephemeral=True)
        await interaction.response.send_message(
            "### 🛠️ **معالج إنشاء روم جديدة**\n"
            "1. اختر القسم.\n"
            "2. اختر نوع الروم.\n"
            "3. اختر اللون، إذا رغبت.\n"
            "4. اضغط الزر الأخضر لكتابة الاسم والتفاصيل والمحتوى:",
            view=AdminRoomWizardView(interaction.guild), ephemeral=True)

    @discord.ui.button(label="✏️ تعديل روم / محتوى | Edit Room",
                       style=discord.ButtonStyle.primary, custom_id="arm_edit", row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._is_staff(interaction):
            return await interaction.response.send_message("❌ للإدارة فقط (مشرف فأعلى).", ephemeral=True)
        await interaction.response.send_message(
            "✏️ اختار الروم اللي عايز تعدّلها أو تنشر فيها محتوى منسّق:",
            view=AdminEditChannelPickView(), ephemeral=True)

    @discord.ui.button(label="🗑️ حذف روم | Delete Room",
                       style=discord.ButtonStyle.danger, custom_id="arm_delete", row=0)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._is_staff(interaction):
            return await interaction.response.send_message("❌ للإدارة فقط (مشرف فأعلى).", ephemeral=True)
        await interaction.response.send_message(
            "🗑️ اختار الروم المراد حذفها:",
            view=AdminDeleteChannelPickView(), ephemeral=True)


@bot.tree.command(name="managerooms",
                  description="🛠️ لوحة الإدارة لإنشاء أو تعديل أو تنسيق رومات السيرفر")
@app_commands.guild_only()
@app_commands.default_permissions(kick_members=True)
@need_level(3)
async def manage_rooms_cmd(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    await interaction.response.send_message(
        embed=admin_rooms_panel_embed(), view=AdminRoomManagerView(), ephemeral=True)


# ── 5) تقييم البائعين بالنجوم (Vouch) ──
class VouchStarsView(_SafeView):
    """اختيار عدد النجوم لتقييم البائع — ephemeral قصير."""
    def __init__(self, service_id: int, seller_id: int):
        super().__init__(timeout=120)
        self.service_id = service_id
        self.seller_id = seller_id

    @discord.ui.select(placeholder="⭐ اختار تقييمك للبائع", custom_id="vouch_stars",
                       options=[discord.SelectOption(label=f"{n} نجوم", value=str(n),
                                                     emoji="⭐", description="★" * n)
                                for n in range(1, 6)])
    async def pick(self, interaction: discord.Interaction,
                   select: discord.ui.Select):
        await interaction.response.defer(ephemeral=True)
        stars = int(select.values[0])
        _db.execute(
            "INSERT INTO vouches (guild_id, service_id, seller_id, buyer_id, stars, "
            "created_at) VALUES (?,?,?,?,?,?) ON CONFLICT(guild_id, service_id, "
            "buyer_id) DO UPDATE SET stars=excluded.stars, "
            "created_at=excluded.created_at",
            (interaction.guild_id, self.service_id, self.seller_id,
             interaction.user.id, stars, time.time()))
        _db.commit()
        await _update_vouch_footer(interaction.guild, self.service_id)
        await interaction.followup.send(
            f"⭐ سجلت تقييمك {stars}/5 — شكراً لحفظ أمان السوق!",
            ephemeral=True)
        self.stop()


async def _update_vouch_footer(guild: discord.Guild, service_id: int):
    """يحدّث كارت الخدمة بمتوسط التقييم — بدون فشل صامت في الظهور."""
    r = _db.execute("SELECT channel_id, message_id FROM services WHERE id=?",
                    (service_id,)).fetchone()
    if not r:
        return
    avg_row = _db.execute("SELECT AVG(stars), COUNT(*) FROM vouches "
                          "WHERE guild_id=? AND service_id=?",
                          (guild.id, service_id)).fetchone()
    avg = avg_row[0] if avg_row and avg_row[0] else 0.0
    n = avg_row[1] if avg_row else 0
    ch = guild.get_channel(r[0])
    if ch is None:
        return
    try:
        m = await ch.fetch_message(r[1])
        e = m.embeds[0] if m.embeds else None
        if e:
            stars_txt = f"⭐ {avg:.1f}/5 من {n} تقييم • " if n else "لسه مفيش تقييمات • "
            e.set_footer(text=stars_txt + "الدفع خارج ديسكورد — خد بالك من النصب")
            await m.edit(embed=e)
    except Exception:
        pass


# ── 6) قائمة الإبلاغ السري (Context Menu) ──
class ReportModal(_SafeModal, title="🚨 إبلاغ سري للإدارة | Report"):
    reason = discord.ui.Label(text="إيه اللي حصل؟ | What happened?", component=discord.ui.TextInput(
                                  style=discord.TextStyle.paragraph, max_length=500))

    def __init__(self, target: discord.Message):
        super().__init__()
        self.target = target

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None:
            return await interaction.response.send_message(
                "للسيرفرات فقط.", ephemeral=True)
        ch = await log_channel(guild, C.CH_PUNISH_LOG)
        if ch is not None:
            e = discord.Embed(
                title="🚨 بلاغ سري — رسالة",
                description=(f"**صاحب الرسالة:** {self.target.author.mention}\n"
                             f"**الروم:** {self.target.channel.mention}\n"
                             f"**النص:** `{(self.target.content or '<بدون نص>')[:300]}`\n"
                             f"**سبب البلاغ:** {self.reason.component.value}\n"
                             f"[اقفز على الرسالة]({self.target.jump_url})"),
                color=0xE74C3C, timestamp=discord.utils.utcnow())
            e.set_footer(text=f"بلاغ من: {interaction.user} | id:{interaction.user.id}")
            try:
                await ch.send(embed=e)
            except Exception:
                pass
        await interaction.response.send_message(
            "🚨 وصل البلاغ للإدارة — هيتعامل معاه بسرية. شكراً لحفظ أمان البيت!",
            ephemeral=True)


@bot.tree.context_menu(name="🚨 إبلاغ الإدارة | Report")
async def report_message(interaction: discord.Interaction, message: discord.Message):
    if interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    if message.author.bot:
        return await interaction.response.send_message(
            "الرسايل التلقائية بتاعة البوت مش محتاجة بلاغ.", ephemeral=True)
    await interaction.response.send_modal(ReportModal(message))


# ══════════════════════ أحداث البوت ══════════════════════
async def _send_server_log(guild, title, desc, color):
    ch = await log_channel(guild, C.CH_SERVER_LOG)
    if ch is None:
        return
    try:
        e = discord.Embed(title=title, description=desc, color=color,
                          timestamp=discord.utils.utcnow())
        await ch.send(embed=e)
    except Exception:
        pass


def _attach_image(e: discord.Embed, name: str):
    p = asset_path(name)
    if p:
        e.set_image(url=f"attachment://{name}.gif")
        return p
    return None


# ══════════════════════ محرك الخطوط الذكي + كارت الخبرة + بطاقة الترحيب ══════════════════════
_FONT_CMAP_CACHE: dict[str, set[int]] = {}

# خريطة الحروف العربية إلى Arabic Presentation Forms-B: (isolated, final, initial, medial)
_AR_FORMS: dict[str, tuple[str, str, str | None, str | None]] = {
    "\u0621": ("\ufe80", "\ufe80", None, None),          # ء
    "\u0622": ("\ufe81", "\ufe82", None, None),          # آ
    "\u0623": ("\ufe83", "\ufe84", None, None),          # أ
    "\u0624": ("\ufe85", "\ufe86", None, None),          # ؤ
    "\u0625": ("\ufe87", "\ufe88", None, None),          # إ
    "\u0626": ("\ufe89", "\ufe8a", "\ufe8b", "\ufe8c"),  # ئ
    "\u0627": ("\ufe8d", "\ufe8e", None, None),          # ا
    "\u0628": ("\ufe8f", "\ufe90", "\ufe91", "\ufe92"),  # ب
    "\u0629": ("\ufe93", "\ufe94", None, None),          # ة
    "\u062a": ("\ufe95", "\ufe96", "\ufe97", "\ufe98"),  # ت
    "\u062b": ("\ufe99", "\ufe9a", "\ufe9b", "\ufe9c"),  # ث
    "\u062c": ("\ufe9d", "\ufe9e", "\ufe9f", "\ufea0"),  # ج
    "\u062d": ("\ufea1", "\ufea2", "\ufea3", "\ufea4"),  # ح
    "\u062e": ("\ufea5", "\ufea6", "\ufea7", "\ufea8"),  # خ
    "\u062f": ("\ufea9", "\ufeaa", None, None),          # د
    "\u0630": ("\ufeab", "\ufeac", None, None),          # ذ
    "\u0631": ("\ufead", "\ufeae", None, None),          # ر
    "\u0632": ("\ufeaf", "\ufeb0", None, None),          # ز
    "\u0633": ("\ufeb1", "\ufeb2", "\ufeb3", "\ufeb4"),  # س
    "\u0634": ("\ufeb5", "\ufeb6", "\ufeb7", "\ufeb8"),  # ش
    "\u0635": ("\ufeb9", "\ufeba", "\ufebb", "\ufebc"),  # ص
    "\u0636": ("\ufebd", "\ufebe", "\ufebf", "\ufec0"),  # ض
    "\u0637": ("\ufec1", "\ufec2", "\ufec3", "\ufec4"),  # ط
    "\u0638": ("\ufec5", "\ufec6", "\ufec7", "\ufec8"),  # ظ
    "\u0639": ("\ufec9", "\ufeca", "\ufecb", "\ufecc"),  # ع
    "\u063a": ("\ufecd", "\ufece", "\ufecf", "\ufed0"),  # غ
    "\u0640": ("\u0640", "\u0640", "\u0640", "\u0640"),  # ـ
    "\u0641": ("\ufed1", "\ufed2", "\ufed3", "\ufed4"),  # ف
    "\u0642": ("\ufed5", "\ufed6", "\ufed7", "\ufed8"),  # ق
    "\u0643": ("\ufed9", "\ufeda", "\ufedb", "\ufedc"),  # ك
    "\u0644": ("\ufedd", "\ufede", "\ufedf", "\ufee0"),  # ل
    "\u0645": ("\ufee1", "\ufee2", "\ufee3", "\ufee4"),  # م
    "\u0646": ("\ufee5", "\ufee6", "\ufee7", "\ufee8"),  # ن
    "\u0647": ("\ufee9", "\ufeea", "\ufeeb", "\ufeec"),  # ه
    "\u0648": ("\ufeed", "\ufeee", None, None),          # و
    "\u0649": ("\ufeef", "\ufef0", None, None),          # ى
    "\u064a": ("\ufef1", "\ufef2", "\ufef3", "\ufef4"),  # ي
    "\u067e": ("\ufb56", "\ufb57", "\ufb58", "\ufb59"),  # پ
    "\u0686": ("\ufb7a", "\ufb7b", "\ufb7c", "\ufb7d"),  # چ
    "\u06a9": ("\ufb8e", "\ufb8f", "\ufb90", "\ufb91"),  # ک
    "\u06af": ("\ufb92", "\ufb93", "\ufb94", "\ufb95"),  # گ
    "\u06cc": ("\ufbfc", "\ufbfd", "\ufbfe", "\ufbff"),  # ی
}
_AR_LAM_ALEF: dict[str, tuple[str, str]] = {
    "\u0622": ("\ufef5", "\ufef6"),  # لآ
    "\u0623": ("\ufef7", "\ufef8"),  # لأ
    "\u0625": ("\ufef9", "\ufefa"),  # لإ
    "\u0627": ("\ufefb", "\ufefc"),  # لا
}
_EMOJI_GLYPH_MAP: dict[str, str] = {
    "👑": "♛", "🔥": "✦", "⚡": "⚡", "⭐": "★", "🌟": "★", "✨": "✦",
    "❤️": "♥", "❤": "♥", "🖤": "♥", "💙": "♥", "💚": "♥", "💛": "♥", "💜": "♥",
    "💎": "◆", "🛡": "❖", "⚔": "⚔", "☠": "☠", "💀": "☠", "♠": "♠",
    "♣": "♣", "♦": "♦", "●": "•", "▪": "•", "▫": "•",
}


def _read_ttf_cmap(path: str) -> set[int]:
    """قارئ Pure-Python خفيف لجدول cmap في خطوط TrueType (يدعم BMP + Full Unicode 1D400+)."""
    if path in _FONT_CMAP_CACHE:
        return _FONT_CMAP_CACHE[path]
    import struct
    cps: set[int] = set()
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        num_tables = struct.unpack_from(">H", data, 4)[0]
        cmap_off = None
        for i in range(num_tables):
            off = 12 + i * 16
            if data[off:off + 4] == b"cmap":
                cmap_off = struct.unpack_from(">I", data, off + 8)[0]
                break
        if cmap_off is not None:
            nsub = struct.unpack_from(">H", data, cmap_off + 2)[0]
            for i in range(nsub):
                rec = cmap_off + 4 + i * 8
                sub_off = cmap_off + struct.unpack_from(">I", data, rec + 4)[0]
                fmt = struct.unpack_from(">H", data, sub_off)[0]
                if fmt == 4:
                    seg_count = struct.unpack_from(">H", data, sub_off + 6)[0] // 2
                    end_off = sub_off + 14
                    start_off = end_off + 2 * seg_count + 2
                    for s in range(seg_count):
                        ec = struct.unpack_from(">H", data, end_off + 2 * s)[0]
                        sc = struct.unpack_from(">H", data, start_off + 2 * s)[0]
                        if sc == 0xFFFF and ec == 0xFFFF:
                            break
                        cps.update(range(sc, ec + 1))
                elif fmt == 12:
                    ng = struct.unpack_from(">I", data, sub_off + 12)[0]
                    goff = sub_off + 16
                    for g in range(ng):
                        sc, ec, _ = struct.unpack_from(">III", data, goff + g * 12)
                        cps.update(range(sc, ec + 1))
    except Exception:
        pass
    _FONT_CMAP_CACHE[path] = cps
    return cps


def _has_arabic(text: str) -> bool:
    return any("\u0600" <= c <= "\u06ff" or "\u0750" <= c <= "\u077f" for c in text)


def _reshape_arabic_word(word: str) -> str:
    """يربط حروف كلمة عربية بـ Arabic Presentation Forms-B (مع لام-ألف) بدون مكتبات خارجية."""
    # تجاهل التشكيل عند الربط
    cleaned = [c for c in word if not ("\u064b" <= c <= "\u065f" or c == "\u0670")]
    out: list[str] = []
    n = len(cleaned)
    i = 0
    while i < n:
        ch = cleaned[i]
        # لام + ألف (لا / لأ / لإ / لآ)
        if ch == "\u0644" and i + 1 < n and cleaned[i + 1] in _AR_LAM_ALEF:
            prev_ch = cleaned[i - 1] if i > 0 else None
            prev_conn = bool(prev_ch and prev_ch in _AR_FORMS and _AR_FORMS[prev_ch][2] is not None)
            iso_la, fin_la = _AR_LAM_ALEF[cleaned[i + 1]]
            out.append(fin_la if prev_conn else iso_la)
            i += 2
            continue
        form = _AR_FORMS.get(ch)
        if form is None:
            out.append(ch)
            i += 1
            continue
        prev_ch = cleaned[i - 1] if i > 0 else None
        next_ch = cleaned[i + 1] if i + 1 < n else None
        prev_conn = bool(prev_ch and prev_ch in _AR_FORMS and _AR_FORMS[prev_ch][2] is not None)
        next_conn = bool(next_ch and next_ch in _AR_FORMS)
        iso, fin, ini, med = form
        if prev_conn and next_conn and med is not None:
            out.append(med)
        elif prev_conn and fin is not None:
            out.append(fin)
        elif next_conn and ini is not None:
            out.append(ini)
        else:
            out.append(iso)
        i += 1
    return "".join(out)


def _visual_bidi_arabic(text: str) -> str:
    """يحول نصًا يحتوي على عربي (أو خليط عربي + إنجليزي/أرقام) للترتيب البصري الصحيح في Pillow."""
    if not _has_arabic(text):
        return text
    # تقسيم إلى مقاطع: عربي (RTL) / غير عربي (LTR) / مسافات
    tokens: list[tuple[str, str]] = []
    cur_kind = ""
    cur_buf: list[str] = []
    for ch in text:
        if "\u0600" <= ch <= "\u06ff" or "\u0750" <= ch <= "\u077f":
            k = "ar"
        elif ch.isspace():
            k = "sp"
        else:
            k = "ltr"
        if k != cur_kind and cur_buf:
            tokens.append((cur_kind, "".join(cur_buf)))
            cur_buf = []
        cur_kind = k
        cur_buf.append(ch)
    if cur_buf:
        tokens.append((cur_kind, "".join(cur_buf)))

    # تشكيل وعكس كل مقطع عربي على حدة
    shaped: list[tuple[str, str]] = []
    for k, seg in tokens:
        if k == "ar":
            shaped.append((k, _reshape_arabic_word(seg)[::-1]))
        else:
            shaped.append((k, seg))

    # دمج المقاطع العربية المتجاورة (بينها مسافة فقط) في كتلة RTL واحدة مع عكس ترتيب كلماتها
    merged: list[tuple[str, str]] = []
    i = 0
    while i < len(shaped):
        if shaped[i][0] == "ar":
            grp = [shaped[i][1]]
            j = i + 1
            while j + 1 < len(shaped) and shaped[j][0] == "sp" and shaped[j + 1][0] == "ar":
                grp.append(shaped[j][1])
                grp.append(shaped[j + 1][1])
                j += 2
            merged.append(("ar", "".join(reversed(grp))))
            i = j
        else:
            merged.append(shaped[i])
            i += 1

    # إذا بدأ النص بعربي، نعكس ترتيب الكتل الرئيسية ليبقى الترتيب الطبيعي من اليمين لليسار
    first_strong = next((k for k, _ in merged if k in ("ar", "ltr")), "ltr")
    if first_strong == "ar":
        merged.reverse()
    return "".join(seg for _, seg in merged)


def _font_paths_ordered(bold: bool = True) -> tuple[str | None, str | None]:
    """يرجع (مسار الخط الأساسي الداعم للعربي واللاتيني، مسار الخط المزخرف FancyMath)."""
    fonts_dir = os.path.join(C.ASSETS_DIR, "fonts")
    primary_candidates = [
        os.path.join(fonts_dir, "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"),
        os.path.join(fonts_dir, "DejaVuSans-Bold.ttf"),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        os.path.join(fonts_dir, "Tajawal-Bold.ttf" if bold else "Tajawal-Regular.ttf"),
    ]
    primary = next((p for p in primary_candidates if os.path.isfile(p)), None)
    fancy_p = os.path.join(fonts_dir, "FancyMath.ttf")
    fancy = fancy_p if os.path.isfile(fancy_p) else None
    return primary, fancy


def _rank_font(size: int, bold: bool = False):
    """خط DejaVuSans-Bold/Tajawal — مع رجوع آمن."""
    from PIL import ImageFont
    primary, _ = _font_paths_ordered(bold=bold)
    if primary:
        try:
            return ImageFont.truetype(primary, size)
        except Exception:
            pass
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", size)
    except Exception:
        return ImageFont.load_default()


def _build_font_runs(raw_text: str, primary_cmap: set[int], fancy_cmap: set[int],
                     fallback_text: str = "New Brother") -> list[tuple[int, str]]:
    """يُحوّل أي اسم Discord (عربي / إنجليزي / مزخرف Unicode / رموز) لمقاطع قابلة للرسم بصفر مربعات."""
    import unicodedata
    txt = _visual_bidi_arabic((raw_text or "").strip())
    runs: list[tuple[int, str]] = []

    def _push(fidx: int, glyph: str):
        if runs and runs[-1][0] == fidx:
            runs[-1] = (fidx, runs[-1][1] + glyph)
        else:
            runs.append((fidx, glyph))

    for raw_ch in txt:
        cp = ord(raw_ch)
        cat = unicodedata.category(raw_ch)
        if cat in ("Cf", "Cc", "Cs") or cp in (0xFE0E, 0xFE0F, 0x200D):
            continue
        mapped = _EMOJI_GLYPH_MAP.get(raw_ch)
        glyph = mapped if mapped is not None else raw_ch
        cp = ord(glyph)
        if cp in primary_cmap:
            _push(0, glyph)
        elif cp in fancy_cmap:
            _push(1, glyph)
        else:
            norm = unicodedata.normalize("NFKC", glyph)
            for nc in norm:
                ncp = ord(nc)
                if ncp in primary_cmap:
                    _push(0, nc)
                elif ncp in fancy_cmap:
                    _push(1, nc)
    cleaned = "".join(seg for _, seg in runs).strip()
    has_readable = any(ch.isalnum() for ch in cleaned)
    if not cleaned or (not has_readable and fallback_text and fallback_text not in ("New Brother", "Brother")):
        fb = (fallback_text or "New Brother").strip()
        if fb and fb != (raw_text or "").strip():
            return _build_font_runs(fb, primary_cmap, fancy_cmap, fallback_text="New Brother")
        if not cleaned:
            return [(0, "New Brother")]
    return runs


def _draw_smart_text(draw, text: str, x: int, y: int, max_w: int,
                     base_size: int, min_size: int = 18,
                     fill=(255, 255, 255, 255), anchor: str = "mm",
                     shadow: bool = True, bold: bool = True,
                     fallback_text: str = "New Brother"):
    """يرسم أي اسم Discord بدعم كامل للعربي والخطوط المزخرفة مع تصغير تلقائي ليناسب المساحة."""
    from PIL import ImageFont
    primary_p, fancy_p = _font_paths_ordered(bold=bold)
    p_cmap = _read_ttf_cmap(primary_p) if primary_p else set()
    f_cmap = _read_ttf_cmap(fancy_p) if fancy_p else set()
    runs = _build_font_runs(text, p_cmap, f_cmap, fallback_text=fallback_text)

    def _load_pair(sz: int):
        f0 = ImageFont.truetype(primary_p, sz) if primary_p else ImageFont.load_default()
        f1 = ImageFont.truetype(fancy_p, sz) if fancy_p else f0
        return (f0, f1)

    sz = base_size
    fonts = _load_pair(sz)
    while sz > min_size:
        total_w = sum(draw.textlength(seg, font=fonts[fi]) for fi, seg in runs)
        if total_w <= max_w:
            break
        sz -= 2
        fonts = _load_pair(sz)

    total_w = sum(draw.textlength(seg, font=fonts[fi]) for fi, seg in runs)
    if anchor.startswith("m"):
        cx = x - total_w / 2.0
    elif anchor.startswith("r"):
        cx = x - total_w
    else:
        cx = float(x)
    v_anchor = "l" + (anchor[1] if len(anchor) > 1 else "m")

    if shadow:
        for ox, oy in ((2, 2), (-1, -1)):
            cur = cx
            for fi, seg in runs:
                draw.text((cur + ox, y + oy), seg, font=fonts[fi],
                          fill=(4, 2, 4, 235), anchor=v_anchor)
                cur += draw.textlength(seg, font=fonts[fi])

    cur = cx
    for fi, seg in runs:
        draw.text((cur, y), seg, font=fonts[fi], fill=fill, anchor=v_anchor)
        cur += draw.textlength(seg, font=fonts[fi])


# S3: كاش خفيف للأصول الأساسية (الخامة البركانية + شعار CB + قالب الترحيب) لتسريع الريندر 4-5× على 0.25 vCPU
_IMG_ASSET_CACHE: dict[str, object] = {}
# Card rendering allocates multiple image buffers. Limit simultaneous renders
# without blocking Discord's event loop; other to_thread work keeps its pool.
_CARD_RENDER_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="card-render")


async def _render_card_in_worker(func, *args):
    return await asyncio.get_running_loop().run_in_executor(_CARD_RENDER_EXECUTOR, func, *args)


def _get_cached_image(key: str):
    """يحمل صورة أصل مرة ويخزّنها؛ حجم الذاكرة يعتمد على أبعاد الصورة."""
    from PIL import Image, ImageFilter
    if key in _IMG_ASSET_CACHE:
        return _IMG_ASSET_CACHE[key]
    if key == "welcome_bg":
        p = os.path.join(C.ASSETS_DIR, "welcome_card_bg.png")
        if os.path.isfile(p):
            im = Image.open(p).convert("RGBA")
            _IMG_ASSET_CACHE[key] = im
            return im
    elif key == "fire_strip":
        bg = _get_cached_image("welcome_bg")
        if bg is not None:
            rgb = bg.convert("RGB")
            sw, sh = rgb.size
            crop = rgb.crop((int(sw * 0.24), int(sh * 0.52), int(sw * 0.71), int(sh * 0.87)))
            crop = crop.filter(ImageFilter.GaussianBlur(1.2))
            _IMG_ASSET_CACHE[key] = crop
            return crop
    elif key == "cb_logo":
        p = os.path.join(C.ASSETS_DIR, "cb_logo.png")
        if os.path.isfile(p):
            im = Image.open(p).convert("RGBA")
            _IMG_ASSET_CACHE[key] = im
            return im
    return None


async def _fetch_avatar_safe(member: discord.abc.User | None, max_sec: float = 3.5) -> bytes | None:
    """يجلب أفاتار العضو بمهلة آمنة حتى لا يعلّق إعلان البث أو الترحيب عند بطء CDN."""
    if member is None:
        return None
    try:
        return await asyncio.wait_for(member.display_avatar.with_size(256).read(), timeout=max_sec)
    except Exception:
        return None


def _make_fire_backdrop(W: int, H: int, tint: tuple[int, int, int] = (255, 110, 40),
                        darken: float = 0.50, logo_watermark: bool = True):
    """يبني خلفية بركانية نارية صافية مشتقة من هوية CB الرسمية مع علامة مائية اختيارية للوجو CB."""
    from PIL import Image, ImageDraw, ImageEnhance
    strip = _get_cached_image("fire_strip")
    if strip is not None:
        base = strip.resize((W, H), Image.Resampling.LANCZOS)
        base = ImageEnhance.Brightness(base).enhance(max(0.24, 1.0 - darken))
        base = ImageEnhance.Contrast(base).enhance(1.18)
        overlay = Image.new("RGB", (W, H), tint)
        base = Image.blend(base, overlay, 0.18)
    else:
        base = Image.new("RGB", (W, H), (16, 12, 20))
    canvas = base.convert("RGBA")
    vig = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    vd = ImageDraw.Draw(vig)
    for y in range(H):
        a = int(115 * (0.35 + 0.65 * abs((y / H) - 0.5) * 2))
        vd.line([(0, y), (W, y)], fill=(8, 6, 12, a))
    canvas = Image.alpha_composite(canvas, vig)
    if logo_watermark:
        lg_src = _get_cached_image("cb_logo")
        if lg_src is not None:
            try:
                lh = int(H * 0.90)
                lw = int(lg_src.width * (lh / max(lg_src.height, 1)))
                lg = lg_src.resize((lw, lh), Image.Resampling.LANCZOS)
                r, g, b, a = lg.split()
                a = a.point(lambda p: int(p * 0.24))
                lg = Image.merge("RGBA", (r, g, b, a))
                canvas.alpha_composite(lg, (W - lw - 16, (H - lh) // 2))
            except Exception:
                pass
    return canvas


def _render_rank_card_sync(display_name: str, av_bytes: bytes | None,
                           xp: int, level: int, rank_num: int,
                           need: int, prev: int, extras: dict | None = None,
                           fallback_name: str = "Brother"):
    """رسم كارت البروفايل بهوية CB النارية مع الحفاظ الكامل على إطارات وألوان الـ cosmetics والـ RGB."""
    import colorsys
    from PIL import Image, ImageDraw
    ex = extras or {}
    frame_key = ex.get("frame_style", "gold")
    accent = C.PROFILE_FRAMES.get(frame_key, C.PROFILE_FRAMES["gold"])[2]
    honor = int(ex.get("honor", 0))
    gg = int(ex.get("gg_points", 0))
    bars = int(ex.get("service_bars", 0))
    # B1 FIX: get_user_profile_extras ترجّع اللقب في المفتاح "title" (المخصّص أو لقب الشرف التلقائي)
    custom_title = (ex.get("title") or ex.get("custom_title") or "").strip()[:30]
    W, H = 840, 280
    img = _make_fire_backdrop(W, H, tint=accent, darken=0.42, logo_watermark=True)
    d = ImageDraw.Draw(img)
    # لوحة زجاجية داكنة شفافة خلف البيانات لوضوح النص مع إظهار النار والعلامة المائية
    d.rounded_rectangle([206, 22, W - 22, H - 22], radius=18,
                        fill=(10, 9, 16, 130), outline=(*accent, 130), width=2)
    # شريط RGB علوي وسفلي لو الإطار نيون RGB، أو شريط متوهج بلون الثيم المختار
    if frame_key == "rgb":
        for x in range(18, W - 18, 4):
            r, g, b = colorsys.hsv_to_rgb(x / W, 0.90, 1.0)
            col = (int(r * 255), int(g * 255), int(b * 255), 255)
            d.rectangle([x, 4, x + 4, 10], fill=col)
            d.rectangle([x, H - 10, x + 4, H - 4], fill=col)
    else:
        d.rounded_rectangle([24, 5, W - 24, 9], radius=2, fill=(*accent, 235))
        d.rounded_rectangle([24, H - 9, W - 24, H - 5], radius=2, fill=(*accent, 235))
    d.rounded_rectangle([6, 6, W - 6, H - 6], radius=24, outline=(*accent, 245), width=3)

    # أفاتار العضو داخل حلقة مزدوجة مضيئة بلون الـ cosmetic
    acx, acy, diam = 108, 126, 146
    d.ellipse([acx - diam // 2 - 11, acy - diam // 2 - 11,
               acx + diam // 2 + 11, acy + diam // 2 + 11],
              outline=(*accent, 90), width=6)
    pasted = False
    if av_bytes:
        try:
            av = Image.open(io.BytesIO(av_bytes)).convert("RGBA").resize((diam, diam), Image.Resampling.LANCZOS)
            mask = Image.new("L", (diam, diam), 0)
            ImageDraw.Draw(mask).ellipse([0, 0, diam - 1, diam - 1], fill=255)
            img.paste(av, (acx - diam // 2, acy - diam // 2), mask)
            pasted = True
        except Exception:
            pass
    if not pasted:
        d.ellipse([acx - diam // 2, acy - diam // 2, acx + diam // 2, acy + diam // 2],
                  fill=(44, 34, 48, 255))
    d.ellipse([acx - diam // 2 - 4, acy - diam // 2 - 4,
               acx + diam // 2 + 4, acy + diam // 2 + 4],
              outline=(*accent, 255), width=5)

    # شرائط الخدمة تحت الأفاتار (شريط لكل 3 شهور في السيرفر)
    if bars > 0:
        cnt = min(bars, 7)
        total_bw = cnt * 16 - 4
        bx_start = acx - total_bw // 2
        for bi in range(cnt):
            d.rounded_rectangle([bx_start + bi * 16, 224, bx_start + bi * 16 + 12, 236],
                                radius=3, fill=(*accent, 255))

    f_sub = _rank_font(23, True)
    f_small = _rank_font(19, True)
    f_tiny = _rank_font(16, True)
    _draw_smart_text(d, display_name[:28], 228, 56, max_w=560,
                     base_size=34, min_size=19, fill=(255, 255, 255, 255),
                     anchor="lm", shadow=True, bold=True, fallback_text=fallback_name)
    if custom_title:
        _draw_smart_text(d, f"✦ {custom_title}", 228, 88, max_w=540,
                         base_size=17, min_size=13, fill=(255, 210, 130, 240),
                         anchor="lm", shadow=False, bold=True)
        lv_y, st_y = 114, 148
    else:
        lv_y, st_y = 98, 136
    d.text((228, lv_y), f"Level {level}   •   Rank #{rank_num}", font=f_sub, fill=(*accent, 255))
    d.text((228, st_y), f"Honor: {honor}   |   GG: {gg}   |   Service: {bars * 3}m+",
           font=f_small, fill=(215, 225, 245, 255))

    progress = max(0.0, min(1.0, (xp - prev) / max(need - prev, 1)))
    bx0, by0, bx1, by1 = 228, 186, W - 44, 216
    d.rounded_rectangle([bx0, by0, bx1, by1], radius=15, fill=(28, 24, 38, 240),
                        outline=(*accent, 110), width=1)
    fillw = int((bx1 - bx0 - 8) * progress)
    if fillw > 14:
        d.rounded_rectangle([bx0 + 4, by0 + 4, bx0 + 4 + fillw, by1 - 4],
                            radius=11, fill=(*accent, 255))
        d.rounded_rectangle([bx0 + 8, by0 + 6, bx0 + fillw, by0 + 11],
                            radius=3, fill=(255, 255, 255, 75))
    d.text((228, 232), f"XP  {xp:,} / {need:,}", font=f_small, fill=(235, 235, 245, 255))
    d.text((W - 44, 238), f"CB • {C.SERVER_NAME_PLAIN.upper()}",
           font=f_tiny, fill=(255, 190, 100, 215), anchor="rm")
    return img.convert("RGB")


async def make_rank_card(member: discord.Member, xp: int, level: int,
                         rank_num: int, need: int, prev: int, extras: dict | None = None):
    """كارت خبرة صورة بهوية CB النارية — مع إطار الزينة وشارات الخدمة والشرف."""
    av_bytes = await _fetch_avatar_safe(member, max_sec=3.5)
    return await _render_card_in_worker(
        _render_rank_card_sync, member.display_name, av_bytes,
        xp, level, rank_num, need, prev, extras, member.name)


def _render_welcome_card_sync(display_name: str, av_bytes: bytes | None, member_num: int,
                              inviter_name: str | None = None,
                              returning: bool = False,
                              theme: str = "normal",
                              fallback_name: str = "New Brother"):
    """يرسم بطاقة الترحيب السينمائية بـ لوجو CB الرسمي وصورة العضو الجديد + ثيمات VIP والعائدين."""
    from PIL import Image, ImageDraw
    base = _get_cached_image("welcome_bg")
    if base is None:
        return None
    img = base.copy()
    d = ImageDraw.Draw(img)

    theme_styles = {
        "normal":   ((255, 200, 105, 255), None, None),
        "member":   ((255, 165, 65, 255),  (255, 138, 43, 110),  "✦ PERSONAL INVITE"),
        "founder":  ((255, 215, 0, 255),   (255, 215, 0, 135),   "♛ ROYAL FOUNDER INVITE"),
        "staff":    ((239, 68, 68, 255),   (239, 68, 68, 130),   "✦ OFFICIAL STAFF INVITE"),
        "streamer": ((192, 110, 255, 255), (168, 85, 247, 130),  "✦ STREAMER VIP INVITE"),
        "vip":      ((0, 229, 255, 255),   (0, 229, 255, 130),   "✦ EXCLUSIVE VIP INVITE"),
        "ladies":   ((255, 105, 180, 255), (255, 105, 180, 135), "✦ ROYAL ROSE INVITE"),
        "clan":     ((255, 77, 46, 255),   (255, 77, 46, 125),   "✦ CLAN WARRIOR INVITE"),
        "legend":   ((245, 158, 11, 255),  (245, 158, 11, 130),  "✦ SERVER LEGEND INVITE"),
        "brother":  ((56, 189, 248, 255),  (56, 189, 248, 120),  "✦ BROTHERHOOD INVITE"),
    }
    ring_col, glow_col, vip_badge = theme_styles.get(theme, theme_styles["normal"])

    acx, acy, diam = 842, 150, 216
    r_in = diam // 2
    if glow_col is not None:
        d.ellipse((acx - r_in - 16, acy - r_in - 16, acx + r_in + 16, acy + r_in + 16),
                  outline=glow_col, width=10)
        d.rectangle((230, 34, 718, 38), fill=ring_col)
        d.rectangle((230, 260, 718, 264), fill=ring_col)

    if av_bytes:
        try:
            av = Image.open(io.BytesIO(av_bytes)).convert("RGBA").resize((diam, diam), Image.Resampling.LANCZOS)
            mask = Image.new("L", (diam, diam), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, diam - 1, diam - 1), fill=255)
            img.paste(av, (acx - diam // 2, acy - diam // 2), mask)
        except Exception:
            pass
    d = ImageDraw.Draw(img)
    d.ellipse((acx - r_in, acy - r_in, acx + r_in, acy + r_in), outline=ring_col, width=5)

    tx_c = 492
    top_badge = vip_badge or ("✦ WELCOME BACK ✦" if returning else None)
    if top_badge:
        pill_col = (145, 70, 220, 215) if theme == "streamer" else (185, 130, 15, 220)
        d.rounded_rectangle((tx_c - 125, 146, tx_c + 125, 170), radius=12,
                            fill=pill_col, outline=ring_col, width=1)
        _draw_smart_text(d, top_badge, tx_c, 158, max_w=236, base_size=14, min_size=11,
                         fill=(255, 255, 255, 255), anchor="mm", shadow=False, bold=True)
        name_y, sub_y, inv_y = 198, 229, 251
    else:
        name_y, sub_y, inv_y = 184, 222, 248

    nm = (display_name or fallback_name or "New Brother").strip()[:30]
    _draw_smart_text(d, nm, tx_c, name_y, max_w=410, base_size=34, min_size=18,
                     fill=(255, 255, 255, 255), anchor="mm", shadow=True, bold=True,
                     fallback_text=fallback_name)

    f_sub = _rank_font(18 if top_badge else 20, True)
    sub_txt = f"MEMBER #{member_num}  •  {'WELCOME BACK' if (returning and vip_badge) else 'EST. 2027'}"
    for ox, oy in ((2, 2), (-1, -1)):
        d.text((tx_c + ox, sub_y + oy), sub_txt, font=f_sub, fill=(4, 2, 4, 230), anchor="mm")
    d.text((tx_c, sub_y), sub_txt, font=f_sub, fill=ring_col, anchor="mm")

    if inviter_name:
        _draw_smart_text(d, f"Invited by {inviter_name[:22]}", tx_c, inv_y,
                         max_w=390, base_size=15, min_size=12,
                         fill=(225, 230, 245, 235), anchor="mm", shadow=True, bold=False)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


async def make_welcome_card(member: discord.Member,
                            inviter_name: str | None = None,
                            returning: bool = False,
                            theme: str = "normal") -> io.BytesIO | None:
    av_bytes = await _fetch_avatar_safe(member, max_sec=3.5)
    mnum = member.guild.member_count or len(member.guild.members)
    return await _render_card_in_worker(
        _render_welcome_card_sync, member.display_name, av_bytes, mnum,
        inviter_name, returning, theme, member.name)


def _render_invite_card_sync(display_name: str, av_bytes: bytes | None,
                             tier_key: str, code: str,
                             real_joins: int = 0, total_joins: int = 0,
                             fallback_name: str = "Clan Member",
                             duration_key: str = "permanent"):
    """يرسم بطاقة دعوة شخصية فخمة (920×320 PNG) مصممة خصيصًا حسب رتبة العضو الداعي."""
    from PIL import Image, ImageDraw
    meta = C.INVITE_TIERS.get(tier_key, C.INVITE_TIERS["member"])
    accent = meta["rgb"]
    accent2 = meta["accent2"]
    W, H = 920, 320

    # خلفية سينمائية ملونة بدرجة الرتبة
    img = _make_fire_backdrop(W, H, tint=accent, darken=0.52, logo_watermark=False)
    d = ImageDraw.Draw(img)

    # شرائط نيون علوية وسفلية + إطار مزدوج فاخر بلون الرتبة
    d.rounded_rectangle([26, 6, W - 26, 12], radius=3, fill=(*accent, 250))
    d.rounded_rectangle([26, H - 12, W - 26, H - 6], radius=3, fill=(*accent2, 240))
    d.rounded_rectangle([8, 8, W - 8, H - 8], radius=24, outline=(*accent, 220), width=3)
    d.rounded_rectangle([16, 16, W - 16, H - 16], radius=18, outline=(*accent2, 85), width=1)

    # لوحة زجاجية داكنة للنصوص على اليسار/المنتصف
    d.rounded_rectangle([28, 28, 646, H - 28], radius=18,
                        fill=(10, 9, 18, 192), outline=(*accent, 130), width=2)

    # شعار CB الرسمي في الزاوية اليسرى العليا
    lg_src = _get_cached_image("cb_logo")
    if lg_src is not None:
        try:
            lh = 76
            lw = int(lg_src.width * (lh / max(lg_src.height, 1)))
            lg = lg_src.resize((lw, lh), Image.Resampling.LANCZOS)
            img.alpha_composite(lg, (44, 38))
        except Exception:
            pass

    # شارة الرتبة العلوية (مثل ROYAL FOUNDER / STREAMER VIP / ROYAL ROSE / EXCLUSIVE VIP)
    d.rounded_rectangle([136, 46, 624, 88], radius=21,
                        fill=(24, 20, 36, 238), outline=(*accent, 240), width=2)
    d.ellipse([152, 60, 166, 74], fill=(*accent, 255))
    _draw_smart_text(d, meta["badge_en"], 390, 67, max_w=430, base_size=18, min_size=12,
                     fill=(*accent2, 255), anchor="mm", shadow=False, bold=True)

    # سطر "SPECIAL INVITATION FROM"
    _draw_smart_text(d, "SPECIAL PERSONAL INVITATION FROM", 338, 114, max_w=580,
                     base_size=14, min_size=11, fill=(210, 218, 236, 225),
                     anchor="mm", shadow=False, bold=True)

    # اسم العضو الداعي بخط عريض وواضح
    clean_name = (display_name or fallback_name or "Clan Member").strip()[:26]
    _draw_smart_text(d, clean_name, 338, 162, max_w=570,
                     base_size=42, min_size=22, fill=(255, 255, 255, 255),
                     anchor="mm", shadow=True, bold=True)

    # شريط فاصل مضيء صغير
    d.rounded_rectangle([140, 196, 536, 200], radius=2, fill=(*accent, 220))

    # شارة كود الدعوة + عدّاد الدعوات أسفل اللوحة
    d.rounded_rectangle([46, 210, 412, 260], radius=14,
                        fill=(18, 16, 28, 235), outline=(*accent, 195), width=2)
    _draw_smart_text(d, f"https://discord.gg/{code}", 229, 235, max_w=346,
                     base_size=19, min_size=13, fill=(*accent2, 255),
                     anchor="mm", shadow=False, bold=True)

    d.rounded_rectangle([424, 210, 624, 260], radius=14,
                        fill=(24, 18, 38, 238), outline=(*accent, 240), width=2)
    _draw_smart_text(d, f"INVITES: {real_joins}", 524, 235, max_w=180,
                     base_size=19, min_size=13, fill=(255, 255, 255, 255),
                     anchor="mm", shadow=True, bold=True)

    # صلاحية الرابط المحددة تظهر على الصورة نفسها؛ الافتراضي دائم بلا انتهاء.
    duration_badge = C.INVITE_DURATION_OPTIONS.get(
        duration_key, C.INVITE_DURATION_OPTIONS["permanent"])[4]
    _draw_smart_text(d, duration_badge, 335, 277, max_w=570,
                     base_size=12, min_size=9, fill=(205, 218, 235, 210),
                     anchor="mm", shadow=False, bold=True)

    # أفاتار العضو داخل حلقتين مضيئتين على اليمين
    acx, acy, diam = 782, 146, 188
    r = diam // 2
    d.ellipse([acx - r - 18, acy - r - 18, acx + r + 18, acy + r + 18],
              outline=(*accent, 80), width=6)
    d.ellipse([acx - r - 9, acy - r - 9, acx + r + 9, acy + r + 9],
              outline=(*accent2, 240), width=4)
    pasted = False
    if av_bytes:
        try:
            av = Image.open(io.BytesIO(av_bytes)).convert("RGBA").resize((diam, diam), Image.Resampling.LANCZOS)
            mask = Image.new("L", (diam, diam), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, diam - 1, diam - 1), fill=255)
            img.paste(av, (acx - r, acy - r), mask)
            pasted = True
        except Exception:
            pass
    if not pasted and lg_src is not None:
        try:
            lg2 = lg_src.resize((diam - 14, diam - 14), Image.Resampling.LANCZOS)
            img.alpha_composite(lg2, (acx - (diam - 14) // 2, acy - (diam - 14) // 2))
        except Exception:
            pass

    # بادج الرتبة الإنجليزي أسفل الأفاتار
    d.rounded_rectangle([684, 254, 880, 290], radius=16,
                        fill=(14, 12, 24, 240), outline=(*accent, 230), width=2)
    _draw_smart_text(d, meta["label_en"], 782, 272, max_w=178,
                     base_size=14, min_size=10, fill=(*accent2, 255),
                     anchor="mm", shadow=False, bold=True)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


async def make_invite_card(member: discord.Member, tier_key: str, code: str,
                           real_joins: int = 0, total_joins: int = 0,
                           duration_key: str = "permanent") -> io.BytesIO | None:
    av_bytes = await _fetch_avatar_safe(member, max_sec=3.5)
    return await _render_card_in_worker(
        _render_invite_card_sync, member.display_name, av_bytes,
        tier_key, code, real_joins, total_joins, member.name, duration_key)


def _render_live_card_sync(streamer_name: str, av_bytes: bytes | None,
                           platform_key: str, stream_title: str | None = None,
                           theme_color: int | None = None):
    """يرسم بطاقة LIVE NOW بالمنصة المختارة وقالب الألوان الذي اعتمده الصانع."""
    from PIL import Image, ImageDraw
    plat_rgb = {
        "youtube":  (255, 38, 38),
        "kick":     (83, 252, 24),
        "twitch":   (155, 89, 255),
        "facebook": (45, 136, 255),
        "tiktok":   (254, 44, 85),
    }
    p_name = C.PLATFORM_META.get(platform_key, ("🔴", "YouTube"))[1]
    accent = (
        ((theme_color >> 16) & 255, (theme_color >> 8) & 255, theme_color & 255)
        if theme_color is not None else plat_rgb.get(platform_key, (255, 60, 60))
    )
    W, H = 900, 300
    img = _make_fire_backdrop(W, H, tint=accent, darken=0.56, logo_watermark=False)
    d = ImageDraw.Draw(img)

    # شرائط نيون علوية وسفلية + إطار بلون المنصة
    d.rounded_rectangle([24, 5, W - 24, 10], radius=2, fill=(*accent, 245))
    d.rounded_rectangle([24, H - 10, W - 24, H - 5], radius=2, fill=(*accent, 245))
    d.rounded_rectangle([6, 6, W - 6, H - 6], radius=22, outline=(*accent, 235), width=3)

    # لوحة زجاجية للنصوص في المنتصف/اليسار
    d.rounded_rectangle([28, 26, 622, H - 26], radius=18,
                        fill=(10, 9, 16, 178), outline=(*accent, 110), width=2)

    # شعار CB الرسمي المصغّر في الزاوية اليسرى العليا كختم للكلان (من الكاش)
    lg_src = _get_cached_image("cb_logo")
    if lg_src is not None:
        try:
            lh = 76
            lw = int(lg_src.width * (lh / max(lg_src.height, 1)))
            lg = lg_src.resize((lw, lh), Image.Resampling.LANCZOS)
            img.alpha_composite(lg, (46, 38))
        except Exception:
            pass

    # شارة LIVE NOW الحمراء النابضة بجانب الشعار
    d.rounded_rectangle([136, 52, 314, 92], radius=20,
                        fill=(220, 26, 40, 250), outline=(255, 190, 190, 230), width=2)
    d.ellipse([152, 65, 166, 79], fill=(255, 255, 255, 255))
    _draw_smart_text(d, "LIVE NOW", 238, 72, max_w=132, base_size=21, min_size=15,
                     fill=(255, 255, 255, 255), anchor="mm", shadow=False, bold=True)

    # اسم المنصة بجانب شارة LIVE NOW
    d.rounded_rectangle([326, 52, 598, 92], radius=20,
                        fill=(24, 20, 34, 225), outline=(*accent, 230), width=2)
    _draw_smart_text(d, f"{p_name.upper()} STREAM", 462, 72, max_w=250, base_size=18, min_size=13,
                     fill=(*accent, 255), anchor="mm", shadow=False, bold=True)

    # اسم الستريمر
    _draw_smart_text(d, (streamer_name or "Clan Streamer")[:28], 325, 152, max_w=555,
                     base_size=40, min_size=20, fill=(255, 255, 255, 255),
                     anchor="mm", shadow=True, bold=True)

    # عنوان البث أو جملة دعوة أنيقة
    sub = (stream_title or "").strip()[:48] or f"Streaming Live on {p_name} • Clan of Brothers"
    _draw_smart_text(d, sub, 325, 204, max_w=555, base_size=20, min_size=14,
                     fill=(220, 228, 245, 240), anchor="mm", shadow=True, bold=False)

    # سطر ختامي بالأسفل
    _draw_smart_text(d, "CLAN OF BROTHERS  •  OFFICIAL STREAMER", 325, 246, max_w=540,
                     base_size=14, min_size=11, fill=(255, 195, 105, 220),
                     anchor="mm", shadow=False, bold=True)

    # أفاتار الستريمر داخل دائرة مضيئة على اليمين (أو شعار CB كبديل آمن عند تأخر CDN)
    acx, acy, diam = 762, 150, 200
    r = diam // 2
    d.ellipse([acx - r - 14, acy - r - 14, acx + r + 14, acy + r + 14],
              outline=(*accent, 110), width=8)
    pasted = False
    if av_bytes:
        try:
            av = Image.open(io.BytesIO(av_bytes)).convert("RGBA").resize((diam, diam), Image.Resampling.LANCZOS)
            mask = Image.new("L", (diam, diam), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, diam - 1, diam - 1), fill=255)
            img.paste(av, (acx - r, acy - r), mask)
            pasted = True
        except Exception:
            pass
    if not pasted:
        d.ellipse([acx - r, acy - r, acx + r, acy + r], fill=(22, 18, 30, 255))
        if lg_src is not None:
            try:
                lg2 = lg_src.resize((156, 156), Image.Resampling.LANCZOS)
                img.alpha_composite(lg2, (acx - 78, acy - 78))
            except Exception:
                pass
    d.ellipse([acx - r - 4, acy - r - 4, acx + r + 4, acy + r + 4],
              outline=(*accent, 255), width=6)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


async def make_live_card(member: discord.Member | None, platform_key: str,
                         stream_title: str | None = None,
                         fallback_name: str = "Clan Streamer",
                         theme_color: int | None = None) -> io.BytesIO:
    """توليد بطاقة LIVE NOW بمهلة آمنة وألوان القالب المختار (3.5s max)."""
    av_bytes = await _fetch_avatar_safe(member, max_sec=3.5)
    sname = member.display_name if member is not None else fallback_name
    return await _render_card_in_worker(
        _render_live_card_sync, sname, av_bytes, platform_key, stream_title, theme_color)


def _render_mvp_card_sync(winner_name: str, av_bytes: bytes | None,
                          period_kind: str, period_label: str, xp_amount: int):
    """يرسم بطاقة نجم الأسبوع / الشهر (MVP Card) بنفس الهوية النارية الملكية لـ CB."""
    from PIL import Image, ImageDraw
    is_monthly = (period_kind == "monthly")
    accent = (255, 200, 45) if is_monthly else (255, 130, 40)
    badge_txt = "♛  MONTHLY MVP  ♛" if is_monthly else "★  WEEKLY MVP  ★"
    W, H = 960, 320
    img = _make_fire_backdrop(W, H, tint=accent, darken=0.50, logo_watermark=False)
    d = ImageDraw.Draw(img)

    # إطار ملكي متوهج علوي وسفلي
    d.rounded_rectangle([26, 6, W - 26, 12], radius=3, fill=(*accent, 250))
    d.rounded_rectangle([26, H - 12, W - 26, H - 6], radius=3, fill=(*accent, 250))
    d.rounded_rectangle([6, 6, W - 6, H - 6], radius=24, outline=(*accent, 240), width=3)

    # شعار CB الرسمي على اليسار (من الكاش)
    lg_src = _get_cached_image("cb_logo")
    if lg_src is not None:
        try:
            lh = 232
            lw = int(lg_src.width * (lh / max(lg_src.height, 1)))
            lg = lg_src.resize((lw, lh), Image.Resampling.LANCZOS)
            img.alpha_composite(lg, (26, (H - lh) // 2))
        except Exception:
            pass

    # لوحة النجم الوسطى
    cx = 492
    d.rounded_rectangle([264, 30, 720, H - 30], radius=20,
                        fill=(10, 8, 15, 178), outline=(*accent, 130), width=2)
    _draw_smart_text(d, "CLAN OF BROTHERS", cx, 60, max_w=420, base_size=22, min_size=16,
                     fill=(255, 225, 160, 245), anchor="mm", shadow=True, bold=True)
    # شارة MVP الذهبية
    d.rounded_rectangle([cx - 155, 84, cx + 155, 124], radius=20,
                        fill=(*accent, 240), outline=(255, 245, 200, 255), width=2)
    _draw_smart_text(d, badge_txt, cx, 104, max_w=290, base_size=22, min_size=15,
                     fill=(20, 12, 6, 255), anchor="mm", shadow=False, bold=True)
    # اسم النجم
    _draw_smart_text(d, (winner_name or "Clan Legend")[:28], cx, 174, max_w=430,
                     base_size=38, min_size=20, fill=(255, 255, 255, 255),
                     anchor="mm", shadow=True, bold=True)
    # نقاط الفترة
    _draw_smart_text(d, f"+{xp_amount:,} XP EARNED", cx, 224, max_w=410,
                     base_size=22, min_size=15, fill=(*accent, 255),
                     anchor="mm", shadow=True, bold=True)
    _draw_smart_text(d, period_label, cx, 260, max_w=410,
                     base_size=16, min_size=12, fill=(215, 220, 238, 225),
                     anchor="mm", shadow=False, bold=False)

    # أفاتار النجم داخل إطار ذهبي ملكي على اليمين
    acx, acy, diam = 838, 166, 194
    r = diam // 2
    d.ellipse([acx - r - 14, acy - r - 14, acx + r + 14, acy + r + 14],
              outline=(*accent, 115), width=9)
    pasted = False
    if av_bytes:
        try:
            av = Image.open(io.BytesIO(av_bytes)).convert("RGBA").resize((diam, diam), Image.Resampling.LANCZOS)
            mask = Image.new("L", (diam, diam), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, diam - 1, diam - 1), fill=255)
            img.paste(av, (acx - r, acy - r), mask)
            pasted = True
        except Exception:
            pass
    if not pasted:
        d.ellipse([acx - r, acy - r, acx + r, acy + r], fill=(34, 24, 18, 255))
    d.ellipse([acx - r - 4, acy - r - 4, acx + r + 4, acy + r + 4],
              outline=(*accent, 255), width=6)
    # تاج ملكي فوق دائرة النجم
    _draw_smart_text(d, "♛", acx, 38, max_w=60, base_size=34, min_size=22,
                     fill=(255, 220, 70, 255), anchor="mm", shadow=True, bold=True)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


async def make_mvp_card(member: discord.Member | None, period_kind: str,
                        period_label: str, xp_amount: int,
                        fallback_name: str = "Clan Legend") -> io.BytesIO:
    av_bytes = await _fetch_avatar_safe(member, max_sec=3.5)
    wname = member.display_name if member is not None else fallback_name
    return await _render_card_in_worker(
        _render_mvp_card_sync, wname, av_bytes, period_kind, period_label, xp_amount)


# ══════════════════════ الأوامر السلاش ══════════════════════
# (تُسجَّل في setup_hook)

@bot.tree.command(name="setup", description="بناء السيرفر بالكامل: الرتب والرومات والألواح (للمؤسس فقط)")
@app_commands.default_permissions(administrator=True)
@need_level(5)
async def setup_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    created, errors, info = await run_setup(interaction.guild)
    private_cards_removed = 0
    if interaction.guild is not None:
        try:
            private_cards_removed, private_card_errors = await _cleanup_public_personal_invite_cards(interaction.guild)
            errors.extend(private_card_errors)
        except Exception as ex:
            errors.append(f"تنظيف بطاقات الدعوة العامة القديمة: {ex}")
    heading = (
        "✅ **تم بناء السيرفر بالكامل! | Server built successfully**\n"
        if not errors else
        "⚠️ **اكتمل البناء جزئيًا؛ راجع الأخطاء أدناه | Setup partially completed**\n"
    )
    msg = (heading +
           "ℹ️ نشر اللوحات الجديدة معطّل لحين اختبار الأمان | New panel publication is disabled.\n"
           "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
           f"🎭 رتب جديدة: **{info['roles_created']}** | 🗂️ تصنيفات: **{info['categories']}** "
           f"| 💬 رومات: **{info['channels']}**\n"
           f"🚪 المصيدة: {info['trap']} | ✅ التفعيل: {info['verify']} "
           f"| 🎭 لوحة الرتب: {info['roles_panel']}\n"
           f"📺 صنّاع متزامنون: **{info.get('streamers_synced', 0)}** "
           f"| قنوات الصانع/المنصة النشطة: **{info.get('streamer_channels', 0)}**\n"
           f"🧹 قنوات المنصات العامة القديمة حُذفت: **{info.get('stream_channels_deleted', 0)}**\n"
           f"🔒 بطاقات الدعوة العامة القديمة أُزيلت: **{private_cards_removed}**\n"
           "🛡️ الهرم اتحط تلقائيًا تحت رتبة البوت — وكل الإعدادات متسجّلة.")
    if errors:
        msg += "\n⚠️ أخطاء: " + " | ".join(errors[:5])
    # لو البناء جه بعد /wipe: نبعت التقرير في روم ظاهر ونمسح روم الإبقاء
    leftovers = [ch for ch in interaction.guild.text_channels
                 if ch.name == C.SETUP_CHANNEL]
    should_clean = bool(leftovers) and info.get("channels", 0) > 0
    posted = False
    if should_clean:
        target = (discord.utils.get(interaction.guild.text_channels,
                                    name=C.CH_WELCOME)
                  or discord.utils.get(interaction.guild.text_channels,
                                       name=C.CH_CHAT)
                  or next((c for c in interaction.guild.text_channels
                           if c.name != C.SETUP_CHANNEL), None))
        if target is not None:
            try:
                await target.send(
                    f"{interaction.user.mention} {msg}\n"
                    f"ابدأ من قناة التفعيل `{C.CH_VERIFY}`، ثم اختر دولتك من قناة الرتب `{C.CH_ROLES}`.")
                posted = True
            except Exception:
                posted = False
    if should_clean and posted and _LEGACY_CHANNEL_CLEANUP_ENABLED:
        kept_channels = []
        for ch in leftovers:
            try:
                async for _message in ch.history(limit=1):
                    kept_channels.append(ch)
                    break
                else:
                    await ch.delete(reason="setup: remove empty wipe channel")
            except Exception as ex:
                kept_channels.append(ch)
                log.warning("تعذّر فحص/إزالة قناة الإبقاء %s: %s", ch.id, ex)
        if kept_channels:
            await interaction.followup.send(
                f"✅ التقرير اتبعت في {target.mention}. أُبقيت {len(kept_channels)} قناة إعداد كما هي لاحتوائها على رسائل أو لتعذّر فحصها؛ لم تُحذف رسائل.")
        else:
            await interaction.followup.send(
                f"✅ التقرير اتبعت في {target.mention} — حُذفت قناة الإبقاء لأنها كانت خالية.")
    else:
        await interaction.followup.send(msg)


async def _refresh_sticky_guides_safe(guild: discord.Guild) -> tuple[int, list[str]]:
    """يستبدل الشريط المتغيّر بعد نشر بديله، ولا يلمس رسالة غير تابعة للبوت."""
    changed, _unchanged, errors = await F.refresh_sticky_guides_diff(guild)
    return changed, errors


async def run_live_update(guild: discord.Guild) -> tuple[dict, list]:
    """تحديث حي وذكي للسيرفر بدون مسح رسائل الأعضاء:
    يرقّي الرتب ويرتّب الأقسام والقنوات، ويستبدل اللوحات المتغيّرة بعد نشر النسخة الجديدة وحفظها.
    تُنظّف نسخ البوت المكررة فقط، وتُترك الرسائل البشرية دون تعديل أو حذف."""
    errors = []
    stats = {
        "roles_renamed": 0, "bots_assigned": 0, "owner_assigned": 0,
        "cats_ordered": 0, "channels_ordered": 0, "cleaned_legacy": 0,
        "panels_refreshed": 0, "duplicates_cleaned": 0,
        "topics_updated": 0, "member_guides": 0,
        "private_invite_cards_removed": 0,
    }
    me = guild.me
    if not me.guild_permissions.administrator:
        return stats, ["❌ البوت محتاج صلاحية Administrator."]

    # 1) ترقية أسماء الرتب القديمة للأسماء الفخمة الجديدة في مكانها (بدون فقدان أي عضو)
    for old_nm, new_nm in C.LEGACY_ROLE_RENAMES.items():
        if get_role(guild, new_nm) is None:
            old_r = get_role(guild, old_nm)
            if old_r is not None and old_r < me.top_role:
                try:
                    await old_r.edit(name=new_nm, reason="/update — ترقية اسم الرتبة")
                    stats["roles_renamed"] += 1
                except Exception as ex:
                    errors.append(f"رتبة {old_nm}: {ex}")

    # 2) حذف بقايا البطولات الملغاة إن وُجدت من /setup سابق
    old_tr_role = get_role(guild, "🏆・البطولات｜𝗧𝗼𝘂𝗿𝗻𝗮𝗺𝗲𝗻𝘁𝘀")
    if old_tr_role and old_tr_role < me.top_role:
        try:
            await old_tr_role.delete(reason="/update — إزالة رتبة البطولات الملغاة")
            stats["cleaned_legacy"] += 1
        except Exception:
            pass
    old_tr_ch = find_text_channel(guild, "🏆・𝗧𝗼𝘂𝗿𝗻𝗮𝗺𝗲𝗻𝘁𝘀-البطولات")
    if old_tr_ch is not None:
        # لا نحذف قناة كاملة؛ سجلّها قد يحتوي رسائل أعضاء، وتنظيفنا يقتصر على نسخ البوت المحددة.
        errors.append(f"تم الإبقاء على القناة القديمة {old_tr_ch.name} لحماية سجل رسائل الأعضاء")

    # 3) ضمان وجود كل الرتب الأساسية الجديدة (بما فيها 🔥 Veteran و 🎮 Gamer و PRO_BOT و BOTS والدول) + ترتيب الهرم
    for name, color, hoist in C.SPECIAL_ROLE_DEFS:
        if get_role(guild, name) is None:
            r = await _ensure_role(guild, name, color, hoist, None, errors,
                                   mentionable=(name in C.MENTIONABLE_ROLES))
            if r is not None:
                stats["roles_renamed"] += 1
    for e_fl, cn in C.ARAB_NATIONS + C.FOREIGN_NATIONS:
        nm = C.nation_role_name(e_fl, cn)
        if get_role(guild, nm) is None:
            await _ensure_role(guild, nm, None, False, None, errors, mentionable=False)

    pro_bot_r = get_role(guild, C.PRO_BOT_ROLE)
    if pro_bot_r is not None and pro_bot_r < me.top_role and (pro_bot_r.color.value != 0xFF8C2A or not pro_bot_r.hoist):
        try:
            await pro_bot_r.edit(color=discord.Color(0xFF8C2A), hoist=True, reason="/update — إبراز رتبة CB Pro Bot على اليمين")
        except Exception:
            pass

    bots_r = get_role(guild, C.BOTS_ROLE)
    if bots_r is not None and bots_r < me.top_role and (bots_r.color.value != 0x00D4FF or not bots_r.hoist):
        try:
            await bots_r.edit(color=discord.Color(0x00D4FF), hoist=True, reason="/update — ترقية لون وإبراز رتبة البوتات")
        except Exception:
            pass

    await edit_role_positions(guild, errors)
    if pro_bot_r and pro_bot_r < me.top_role and pro_bot_r not in me.roles:
        try:
            await me.add_roles(pro_bot_r, reason="/update — إبراز البوت الرسمي على اليمين")
            stats["bots_assigned"] += 1
        except Exception:
            pass
    if bots_r and bots_r < me.top_role:
        for bm in guild.members:
            if bm.bot and bm.id != me.id and bots_r not in bm.roles:
                try:
                    await bm.add_roles(bots_r, reason="/update — رتبة البوتات التلقائية")
                    stats["bots_assigned"] += 1
                except Exception:
                    pass
    founder_r = _trusted_staff_role(guild, C.FOUNDER_ROLE)
    if founder_r and founder_r < me.top_role:
        owner_ids = set(C.OWNER_IDS)
        if guild.owner_id:
            owner_ids.add(guild.owner_id)
        for oid in owner_ids:
            om = guild.get_member(oid)
            if om and founder_r not in om.roles:
                try:
                    await om.add_roles(founder_r, reason="/update — رتبة المؤسس للمالك")
                    stats["owner_assigned"] += 1
                except Exception:
                    pass

    # 4) ترقية أسماء الأقسام القديمة عدا تصنيف البث الأب الذي استُبدل بأقسام منفصلة للصنّاع.
    for old_cat_nm, new_cat_nm in C.LEGACY_CATEGORY_RENAMES.items():
        if new_cat_nm == C.CAT_STREAMS:
            continue
        if find_category(guild, new_cat_nm) is None:
            old_c = find_category(guild, old_cat_nm)
            if old_c is not None:
                try:
                    await old_c.edit(name=new_cat_nm, reason="/update — ترقية اسم القسم")
                except Exception as ex:
                    errors.append(f"قسم {old_cat_nm}: {ex}")

    for old_ch_nm, new_ch_nm in C.LEGACY_CHANNEL_RENAMES.items():
        if new_ch_nm in C.LEGACY_STREAM_PLATFORM_CHANNELS:
            continue  # قنوات المنصات القديمة تُحذف بالاسم ولا تُعاد تسميتها قبل الترحيل.
        if find_text_channel(guild, new_ch_nm) is None:
            old_ch = find_text_channel(guild, old_ch_nm)
            if old_ch is not None:
                try:
                    await old_ch.edit(name=new_ch_nm, reason="/update — تسمية قنوات البثوث بالعربي بدون كلمة بثوث")
                    stats["topics_updated"] += 1
                except Exception as ex:
                    errors.append(f"قناة {old_ch_nm}: {ex}")

    cats = {
        nm: find_category(guild, nm)
        for nm in C.MAIN_CATEGORIES
        if nm != C.CAT_STREAMS
    }
    ordered_cats = []
    for category_name in C.MAIN_CATEGORIES:
        if category_name == C.CAT_STREAMS:
            ordered_cats.extend(_streamer_categories_for_guild(guild))
        elif cats.get(category_name) is not None:
            ordered_cats.append(cats[category_name])

    gw_cat = cats.get(C.CAT_GATEWAY)
    news_cat = cats.get(C.CAT_NEWS)
    gen_cat = cats.get(C.CAT_GENERAL)
    gam_cat = cats.get(C.CAT_GAMING)
    shop_cat = cats.get(C.CAT_SHOP)
    ops_cat = cats.get(C.CAT_OPS)

    # 5) نقل شات الكلان السري + إنشاء روم الأوامر للأعضاء (⌨️・الأوامر-cmd) داخل الساحة العامة
    clan_ch = find_text_channel(guild, C.CH_CLAN_CHAT)
    if gen_cat is not None and clan_ch is not None and clan_ch.category_id != gen_cat.id:
        try:
            await clan_ch.edit(category=gen_cat, overwrites=clan_chat_ows(guild),
                               reason="/update — نقل شات الكلان تحت الساحة العامة")
        except Exception as ex:
            errors.append(f"نقل شات الكلان: {ex}")
    if gen_cat is not None:
        await ensure_text(guild, gen_cat, C.CH_COMMANDS, errors)
        await ensure_text(guild, gen_cat, C.CH_INVITES, errors,
                          overwrites={**verified_ows(guild, send=False), **panel_staff_ows(guild)})
    if gam_cat is not None:
        try:
            await _ensure_free_games_channel(guild)
        except Exception as ex:
            errors.append(f"قناة الألعاب المجانية: {ex}")

    # 5.5) دمج قسم الصوت القديم داخل «🎮 ┇ الألعاب والصوت» وإزالة التكرار (بدون مسح رسائل بشرية)
    old_voice_cat = find_category(guild, C.LEGACY_VOICE_CAT_NAME)
    if gam_cat is not None:
        # نقل قنوات الصوت الأساسية (صوتي عام + AFK + عدّاد الأعضاء) إلى الألعاب والصوت
        v_ows = {**verified_ows(guild, send=False), **staff_ows(guild)}
        for v_nm, v_ow in (
            (C.CH_VOICE_MAIN, v_ows),
            (C.CH_AFK, afk_voice_ows(guild)),
        ):
            vch = find_voice_channel(guild, v_nm)
            if vch is not None and vch.category_id != gam_cat.id:
                try:
                    await vch.edit(category=gam_cat, overwrites=v_ow,
                                   reason="/update — دمج الصوت داخل الألعاب والصوت")
                except Exception as ex:
                    errors.append(f"نقل {v_nm}: {ex}")
        stats_v = next((v for v in guild.voice_channels
                        if v.name.startswith("👥・الأعضاء") or v.name == C.CH_STATS), None)
        if stats_v is not None:
            try:
                await stats_v.edit(category=gam_cat,
                                   overwrites={**verified_ows(guild, send=False, connect=False),
                                               **panel_staff_ows(guild)},
                                   reason="/update — عزل عداد الأعضاء للموثّقين فقط داخل الألعاب والصوت")
            except Exception:
                pass
        # تُترك القنوات الصوتية/النصية القديمة كما هي؛ حذف قناة كاملة قد يمحو سجل رسائل الأعضاء.
        dup_temp = find_voice_channel(guild, C.CH_TEMP_VOICE)
        if dup_temp is not None:
            errors.append(f"تم الإبقاء على قناة الصوت القديمة {dup_temp.name} لحماية سجلّها")
        dup_smart = find_text_channel(guild, C.CH_SMART_ROOM)
        if dup_smart is not None:
            errors.append(f"تم الإبقاء على القناة القديمة {dup_smart.name} لحماية رسائل الأعضاء")
        # لو قسم الصوت القديم بقى فاضي (أو فيه قنوات مؤقتة منتهية) نمسح القسم الفاضي فقط
        if (old_voice_cat is not None and old_voice_cat.id != gam_cat.id and not old_voice_cat.channels
                and _LEGACY_CHANNEL_CLEANUP_ENABLED):
            try:
                await old_voice_cat.delete(reason="/update — حذف قسم الصوت القديم بعد الدمج")
                stats["cleaned_legacy"] += 1
            except Exception:
                pass
    else:
        stats_v = next((v for v in guild.voice_channels
                        if v.name.startswith("👥・الأعضاء") or v.name == C.CH_STATS), None)

    # 5.8) فرض التحصين الشامل ضد الغدر + عزل الغرباء (القوانين والتفعيل فقط!) + AutoMod + مزامنة سلّم رتب الموثّقين
    try:
        fixed_p, fp_errs = await run_fixperms(guild)
        stats["perms_locked"] = fixed_p
        errors.extend(fp_errs[:3])
    except Exception as ex:
        errors.append(f"fixperms: {ex}")
    # ضمان وجود قاعدة AutoMod لحجب روابط الاحتيال والدعوات الخارجية
    try:
        existing_am = {r.name for r in await guild.fetch_automod_rules()}
        if "🛡️・منع الروابط الاحتيالية والدعوات | Anti-Scam & Invites" not in existing_am:
            staff_ids = [role.id for _name, _level, role in _trusted_staff_roles(guild)]
            await guild.create_automod_rule(
                name="🛡️・منع الروابط الاحتيالية والدعوات | Anti-Scam & Invites",
                event_type=discord.AutoModRuleEventType.message_send,
                trigger=discord.AutoModTrigger(
                    type=discord.AutoModRuleTriggerType.keyword,
                    keyword_filter=[
                        "*discord.gg/*", "*discordapp.com/invite/*", "*dsc.gg/*",
                        "*dlscord*", "*discorcl*", "*grabify.link*", "*iplogger.*",
                        "*free-nitro*", "*discordgift*",
                    ]),
                actions=[discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.block_message)],
                exempt_roles=staff_ids, enabled=True,
                reason="/update — AutoMod scam & external invite backstop")
    except Exception:
        pass
    # مزامنة سلّم الترقي (🎮 Gamer ← ⚡ Active ← 🔥 Veteran ← 🦁 Brotherhood ← 👑 Legend) للموثّقين الحاليين
    vr_sync = get_role(guild, C.VERIFIED_ROLE)
    if vr_sync is not None:
        xp_map = {
            int(r[0]): int(r[1])
            for r in _db.execute("SELECT user_id, xp FROM xp WHERE guild_id=?", (guild.id,)).fetchall()
        }
        for m_sync in list(guild.members):
            if m_sync.bot or vr_sync not in m_sync.roles:
                continue
            try:
                await grant_level_roles(m_sync, level_of(xp_map.get(m_sync.id, 0)))
            except Exception:
                pass

    # تحديث أوصاف القنوات (channel.topic)
    for ch in guild.text_channels:
        spec = C.CHANNEL_SPECS.get(ch.name)
        if spec:
            wanted_topic, _wanted_slow = spec
            if (ch.topic or "") != wanted_topic:
                try:
                    await ch.edit(topic=wanted_topic, reason="/update — تحديث اختصارات ووصف القناة")
                    stats["topics_updated"] += 1
                except Exception:
                    pass

    # ترتيب الأقسام الثابتة وأقسام الصنّاع المنفصلة مع القنوات في طلب PATCH مجمّع.
    order_plan = [
        ordered_cats,
        [find_text_channel(guild, n, cat=gw_cat) for n in (C.CH_RULES, C.CH_VERIFY, C.CH_WELCOME, C.CH_ROLES, C.CH_TRAP)] if gw_cat else [],
        [find_text_channel(guild, n, cat=news_cat) for n in (C.CH_ANNOUNCE, C.CH_LEVELUP)] if news_cat else [],
        [find_text_channel(guild, n, cat=gen_cat) for n in (C.CH_CHAT, C.CH_COMMANDS, C.CH_INVITES, C.CH_INTRO, C.CH_MEDIA, C.CH_SUGGESTIONS, C.CH_CLAN_CHAT)] if gen_cat else [],
        ([find_text_channel(guild, n, cat=gam_cat) for n in (C.CH_GAME_PLAY, C.GAM_CHAT, C.GAM_NEWS, C.GAM_FREE_GAMES, C.GAM_CLIPS)]
         + [find_voice_channel(guild, C.CH_GAME_JOIN, cat=gam_cat),
            find_voice_channel(guild, C.CH_VOICE_MAIN, cat=gam_cat),
            find_voice_channel(guild, C.CH_AFK, cat=gam_cat),
            stats_v]) if gam_cat else [],
        [find_text_channel(guild, n, cat=shop_cat) for n in (C.CH_TICKETS, C.CH_SHOP)] if shop_cat else [],
        ([find_text_channel(guild, n, cat=ops_cat) for n in (C.CH_ADMIN, C.CH_ADMIN_ROOMS, C.CH_PUNISH_LOG, C.CH_SERVER_LOG)]
         + [find_voice_channel(guild, C.CH_ADMIN_VOICE, cat=ops_cat)]) if ops_cat else [],
    ]
    moved = await _bulk_order_positions(guild, order_plan, reason="/update — ترتيب الأقسام والقنوات دفعة واحدة")
    stats["cats_ordered"] = len(ordered_cats)
    stats["channels_ordered"] = moved

    # 6) تحديث المصيدة ولوحات الرتب فقط عند تغيّر المحتوى الفعلي (بصمة SHA-1 — صفر تعديل للثابت)
    trap_ch = find_text_channel(guild, C.CH_TRAP)
    if trap_ch is not None:
        try:
            snd = await _panel_sender(trap_ch, C.trap_warning_embed(), None, image_name="warning", panel_key="trap_warn")
            stats["duplicates_cleaned"] += await upsert_panel(
                guild, trap_ch, "trap_warn", snd, skip_if_unchanged=True)
            if snd._last_changed:
                await _pin_panel(trap_ch, "trap_warn", errors=errors)
                stats["panels_refreshed"] += 1
        except Exception as ex:
            errors.append(f"لوحة المصيدة: {ex}")

    r_changed, r_cleaned, r_errs = await _sync_roles_panels(guild)
    stats["panels_refreshed"] += r_changed
    stats["duplicates_cleaned"] += r_cleaned
    errors.extend(r_errs)

    # 7) تحديث اللوحات الأساسية بالبانرات الـ GIF فقط إذا تغيّر محتواها أو كانت مفقودة (لا يلمس الثابت أبدًا)
    for ch_name, key, emb_fn, vw_fn, img_nm in _get_static_panel_specs():
        tch = find_text_channel(guild, ch_name)
        if tch is not None:
            try:
                snd = await _panel_sender(tch, emb_fn(), vw_fn() if vw_fn else None, image_name=img_nm, panel_key=key)
                stats["duplicates_cleaned"] += await upsert_panel(
                    guild, tch, key, snd, skip_if_unchanged=True)
                if snd._last_changed:
                    stats["panels_refreshed"] += 1
            except Exception as ex:
                errors.append(f"لوحة {key}: {ex}")

    # 8) تنظيف أدلة الأخبار القديمة التابعة للبوت فقط؛ لا تُحذف إعلانات أو رسائل أعضاء.
    legacy_guides_cleaned, legacy_guides_errors = await _cleanup_legacy_bot_news_guides(guild)
    stats["duplicates_cleaned"] += legacy_guides_cleaned
    errors.extend(legacy_guides_errors)

    for g_ch_name, g_key, g_emb_fn, g_vw_fn in _get_guide_panel_specs():
        g_ch = find_text_channel(guild, g_ch_name)
        if g_ch is not None:
            try:
                snd = await _panel_sender(g_ch, g_emb_fn(), g_vw_fn(), panel_key=g_key)
                stats["duplicates_cleaned"] += await upsert_panel(
                    guild, g_ch, g_key, snd, skip_if_unchanged=True)
                if snd._last_changed:
                    await _pin_panel(g_ch, g_key, errors=errors)
                    stats["member_guides"] += 1
            except Exception as ex:
                errors.append(f"دليل {g_key}: {ex}")

    try:
        # لا ننشر بدائل ولا نغيّر توقيت أشرطة Sticky المسجّلة.
        sticky_changed, sticky_errors = await _refresh_sticky_guides_safe(guild)
        stats["stickies"] = sticky_changed
        errors.extend(sticky_errors)
    except Exception as ex:
        stats["stickies"] = 0
        errors.append(f"تحديث أشرطة Sticky: {ex}")

    # 9) تنظيف رسائل نظام ديسكورد «pinned a message to this channel» من كل القنوات النصية
    pins_cleaned = 0
    for tch in guild.text_channels:
        try:
            pins_cleaned += await _clean_pin_system_msgs(tch, limit=25)
        except Exception:
            pass
    stats["pins_cleaned"] = pins_cleaned

    # 10) مزامنة أيقونة السيرفر تلقائيًا باللوجو الرسمي الجديد (عند تغيّر assets/cb_logo.png فقط)
    stats["icon_updated"] = 0
    if guild.me and guild.me.guild_permissions.manage_guild:
        try:
            logo_path = os.path.join(C.ASSETS_DIR, "cb_logo.png")
            def _read_logo():
                if not os.path.isfile(logo_path):
                    return None, ""
                with open(logo_path, "rb") as fh:
                    raw = fh.read()
                return raw, hashlib.sha1(raw).hexdigest()
            logo_bytes, logo_sha = await asyncio.to_thread(_read_logo)
            if logo_bytes and get_cfg(guild.id).get("logo_icon_sha") != logo_sha:
                await guild.edit(icon=logo_bytes, reason="تحديث أيقونة السيرفر بشعار Clan of Brothers الرسمي")
                cfg_update(guild.id, lambda d, s=logo_sha: d.__setitem__("logo_icon_sha", s))
                stats["icon_updated"] = 1
        except Exception:
            pass

    try:
        removed_cards, invite_card_errors = await _cleanup_public_personal_invite_cards(guild)
        stats["private_invite_cards_removed"] = removed_cards
        errors.extend(invite_card_errors)
    except Exception as ex:
        errors.append(f"تنظيف بطاقات الدعوة العامة القديمة: {ex}")

    return stats, errors


# ══════════════════════ محرّك التحديثات التفاضلية الذكي (Delta / Versioned Updates) ══════════════════════
def _welcome_static_panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🎉 أهلًا بك في بيت الإخوة",
        description=C.welcome_text("@everyone"),
        color=0xFF8C2A)
    return C.bidi_fix_embed(embed)


def _get_static_panel_specs():
    return (
        (C.CH_RULES, "rules", C.rules_embed, None, "rules"),
        (C.CH_VERIFY, "gate", C.gate_embed, GateView, "verify"),
        (C.CH_INVITES, "invites_hub", invite_hub_panel_embed, InviteHubView, "invites"),
        (C.CH_TICKETS, "tickets", ticket_panel_embed, TicketPanelView, "tickets"),
        (C.CH_SHOP, "shop", shop_panel_embed, ShopPanelView, "shop"),
        (C.CH_GAME_PLAY, "game_hub", game_hub_panel_embed, GameHubPanelView, "gaming"),
        (C.CH_ADMIN_ROOMS, "admin_rooms", admin_rooms_panel_embed, AdminRoomManagerView, None),
        (C.CH_WELCOME, "welcome_card", _welcome_static_panel_embed, None, "welcome"),
    )


def _get_guide_panel_specs():
    return (
        (C.CH_COMMANDS, "commands_guide", _commands_guide_embed, MemberQuickGuideView),
        (C.CH_LEVELUP, "levelup_guide", _levelup_guide_embed, LevelUpQuickView),
        (C.CH_ADMIN, "staff_ops_guide", _staff_ops_guide_embed, StaffOpsGuideView),
    )


async def _sync_roles_panels(guild: discord.Guild, *, silent_fingerprint_only: bool = False,
                             tracked_only: bool = True) -> tuple[int, int, list[str]]:
    lock = _PANEL_UPSERT_LOCKS.setdefault(guild.id, asyncio.Lock())
    async with lock:
        return await _sync_roles_panels_locked(
            guild, silent_fingerprint_only=silent_fingerprint_only,
            tracked_only=tracked_only)


async def _sync_roles_panels_locked(guild: discord.Guild, *, silent_fingerprint_only: bool = False,
                                   tracked_only: bool = True) -> tuple[int, int, list[str]]:
    """يعدّل لوحة الرتب المسجّلة في مكانها ويترك النسخ الملتبسة دون حذف."""
    changed, cleaned, errs = 0, 0, []
    roles_ch = find_text_channel(guild, C.CH_ROLES)

    cfg = get_cfg(guild.id)
    panels_ids = cfg.setdefault("panels", {})
    raw_roles_msgs = panels_ids.get("roles_multi") or []
    roles_msgs = list(raw_roles_msgs) if isinstance(raw_roles_msgs, (list, tuple)) else []
    role_channels = panels_ids.get("roles_multi_channels", [])
    if not isinstance(role_channels, (list, tuple)):
        return 0, 0, ["سجل قنوات الرتب غير صالح | Invalid role channel records"]
    prev_hashes = panels_ids.get("roles_multi_hashes") or []
    prev_hashes = list(prev_hashes) if isinstance(prev_hashes, (list, tuple)) else []
    prev_img_sha = panels_ids.get("roles_img_sha", "")
    ems = roles_panel_embeds()
    for key, em in zip(("roles_countries", "roles_ranks", "roles_alerts"), ems, strict=False):
        C.bidi_fix_embed(em)
        _apply_panel_marker(em, key)
    views = [NationPanelView(guild), GamesPanelView(guild), StreamerPanelView(guild)]
    for view in views:
        _format_outgoing_view(view)
    roles_path = asset_path("roles")
    img_sha = await asyncio.to_thread(_asset_file_sha1, roles_path)
    if roles_path:
        ems[0].set_image(url="attachment://roles.gif")
    new_hashes = [
        _panel_fingerprint(None, emb, vw, img_sha if idx == 0 else "")
        for idx, (emb, vw) in enumerate(zip(ems, views, strict=False))
    ]

    if silent_fingerprint_only:
        if len(roles_msgs) == len(ems) and all(roles_msgs) and not prev_hashes:
            panels_ids["roles_multi_hashes"] = new_hashes
            panels_ids["roles_img_sha"] = img_sha
            save_cfg(guild.id, cfg)
        return 0, 0, []

    # نحتفظ بمعرّف كل لوحة في موضعه، ولا نحذف النسخة القديمة قبل نجاح البديل وحفظه.
    kept_ids: list[int] = []
    final_hashes = [str(value or "") for value in prev_hashes[:3]]
    for raw_id in roles_msgs[:3]:
        try:
            kept_ids.append(int(raw_id or 0))
        except (TypeError, ValueError):
            kept_ids.append(0)
    while len(final_hashes) < len(kept_ids):
        final_hashes.append("")
    may_create_later_slots = True

    for idx, (emb, view, fingerprint) in enumerate(zip(ems, views, new_hashes, strict=False)):
        has_slot = idx < len(kept_ids)
        message_id = kept_ids[idx] if has_slot else 0
        if tracked_only and not message_id:
            errs.append(f"لوحة الرتب #{idx + 1} غير مسجلة؛ تم تجاوزها دون نشر نسخة")
            continue
        if not tracked_only and not message_id and idx > len(kept_ids):
            # لا ننشئ فجوة وسط المصفوفة؛ المحاولة التالية ستكمل من أول خانة ناقصة.
            break
        if not has_slot and not may_create_later_slots:
            break
        recorded_channel = role_channels[idx] if idx < len(role_channels) else None
        slot_channel = _recorded_panel_channel(guild, roles_ch, recorded_channel)
        if slot_channel is None:
            errs.append(f"قناة لوحة الرتب #{idx + 1} غير متاحة | Recorded role channel unavailable")
            may_create_later_slots = False
            continue

        message = None
        if message_id:
            try:
                slot_channel = await _verify_active_panel_thread(guild, slot_channel)
                message = await slot_channel.fetch_message(message_id)
            except discord.NotFound:
                message = None
            except Exception as ex:
                errs.append(f"تعذر جلب لوحة الرتب #{idx + 1} ({message_id}): {ex}")
                may_create_later_slots = False
                continue

        if message is not None:
            own_id = getattr(getattr(bot, "user", None), "id", None)
            author_id = getattr(getattr(message, "author", None), "id", None)
            if own_id is None:
                errs.append(f"تعذّر التحقق من مالك لوحة الرتب #{idx + 1}")
                continue
            if author_id != own_id:
                log.warning("معرّف لوحة الرتب #%d يشير إلى رسالة عضو؛ تُركت دون تعديل", idx + 1)
                message = None

        if message is None:
            if message_id:
                errs.append(f"مرجع لوحة الرتب #{idx + 1} غير متاح أو ليس للبوت؛ يحتاج مراجعة")
                continue
            if tracked_only:
                errs.append(f"لوحة الرتب #{idx + 1} غير مسجلة؛ لم تُنشأ نسخة")
                continue
            panel_key = ("roles_countries", "roles_ranks", "roles_alerts")[idx]
            panel_meta = {"content": None, "embed": emb, "view": view,
                          "image_name": "roles" if idx == 0 and roles_path else None,
                          "img_sha": img_sha if idx == 0 and roles_path else ""}
            try:
                exact_matches, identity_matches = await _find_panel_history_matches(
                    guild, slot_channel, panel_key, panel_meta)
            except Exception as ex:
                errs.append(f"تعذر فحص لوحة الرتب #{idx + 1}: {ex}")
                may_create_later_slots = False
                continue
            if exact_matches or identity_matches:
                errs.append(f"لوحة رتب محتملة #{idx + 1} تحتاج اعتمادًا إداريًا قبل النشر")
                may_create_later_slots = False
                continue

        if message is not None and not has_slot:
            while len(kept_ids) <= idx:
                kept_ids.append(0)
            kept_ids[idx] = message.id
            while len(final_hashes) <= idx:
                final_hashes.append("")

        if message is not None:
            has_roles_image = any(
                getattr(attachment, "filename", "") == "roles.gif"
                for attachment in getattr(message, "attachments", ())
            )
            need_file = bool(idx == 0 and roles_path and (not has_roles_image or prev_img_sha != img_sha))
            content_matches = _message_matches_panel(
                message, None, emb, "roles" if idx == 0 and roles_path else None, view,
            )
            if content_matches and not need_file:
                final_hashes[idx] = fingerprint
                continue

            # نحافظ على المعرّف والتثبيت؛ لا ننشر بديلًا إذا فشل التعديل.
            file_arg = None
            try:
                file_arg = discord.File(roles_path, filename="roles.gif") if (idx == 0 and roles_path) else None
                await message.edit(content=None, embed=emb, view=view,
                                   attachments=[file_arg] if file_arg else [],
                                   allowed_mentions=discord.AllowedMentions.none())
            except Exception as ex:
                errs.append(f"تعذر تعديل لوحة الرتب #{idx + 1} ({message_id}): {ex}")
                continue
            finally:
                if file_arg is not None:
                    file_arg.close()
            final_hashes[idx] = fingerprint
            changed += 1
            continue

        # الرسالة مفقودة/غير مملوكة للبوت، أو اللوحة جديدة: انشر بديلًا دون لمس رسالة العضو.
        try:
            file_arg = discord.File(roles_path, filename="roles.gif") if (idx == 0 and roles_path) else None
            replacement = await slot_channel.send(embed=emb, view=view, file=file_arg,
                                              allowed_mentions=discord.AllowedMentions.none())
        except Exception as ex:
            errs.append(f"تعذر نشر لوحة الرتب #{idx + 1}: {ex}")
            may_create_later_slots = False
            continue
        if has_slot:
            kept_ids[idx] = replacement.id
        else:
            kept_ids.append(replacement.id)
        while len(final_hashes) <= idx:
            final_hashes.append("")
        final_hashes[idx] = fingerprint
        changed += 1

    # حفظ كل ما نجح حتى لو فشل جزء آخر؛ المعرّفات والبصمات القديمة للفاشل تبقى قابلة لإعادة المحاولة.
    if kept_ids:
        panels_ids["roles_multi"] = kept_ids
        panels_ids["roles_multi_hashes"] = final_hashes[:len(kept_ids)]
        if final_hashes and final_hashes[0] == new_hashes[0]:
            panels_ids["roles_img_sha"] = img_sha
        elif prev_img_sha:
            panels_ids["roles_img_sha"] = prev_img_sha
        save_cfg(guild.id, cfg)

    return changed, cleaned, errs


# التحديثات القديمة التي تم تطبيقها بالفعل على السيرفر القائم قبل نظام Delta Updates (لا تتكرر أبدًا)
BASELINE_APPLIED_UPDATES: tuple[tuple[str, str], ...] = (
    ("2026_r42_security_isolation_roles", "عزل الغرباء + تحصين الصلاحيات + سلّم الرتب والدول الثنائية (PR #42)"),
)


def _get_applied_updates(guild_id: int) -> dict[str, tuple[float, str]]:
    rows = _db.execute(
        "SELECT update_id, applied_at, summary FROM applied_updates WHERE guild_id=?",
        (guild_id,)).fetchall()
    return {uid: (float(ts), sm or "") for uid, ts, sm in rows}


def _mark_update_applied(guild_id: int, update_id: str, summary: str = ""):
    _db.execute(
        "INSERT OR REPLACE INTO applied_updates (guild_id, update_id, applied_at, summary) VALUES (?,?,?,?)",
        (guild_id, update_id, time.time(), (summary or "")[:300]))
    _db.commit()


def _ensure_baseline_updates(guild_id: int):
    """للسيرفرات القائمة بالفعل (قبل PR #44): يسجّل التحديثات الأساسية القديمة كمطبّقة حتى لا تتكرر أبدًا."""
    applied = _get_applied_updates(guild_id)
    now = time.time()
    changed = False
    for uid, desc in BASELINE_APPLIED_UPDATES:
        if uid not in applied:
            _db.execute(
                "INSERT OR IGNORE INTO applied_updates (guild_id, update_id, applied_at, summary) VALUES (?,?,?,?)",
                (guild_id, uid, now, f"مطبّق مسبقًا — {desc}"))
            changed = True
    if changed:
        _db.commit()


async def _mig_2026_r43_invite_hub(guild: discord.Guild) -> str:
    """PR #43: يحدّث لوحة بوابة الدعوات فقط (الروابط الدائمة + BiDi) ويزامن كاش الدعوات دون لمس أي قناة أخرى."""
    notes = []
    inv_ch = find_text_channel(guild, C.CH_INVITES)
    if inv_ch is not None:
        snd = await _panel_sender(inv_ch, invite_hub_panel_embed(), InviteHubView(), image_name="invites", panel_key="invites_hub")
        cleaned = await upsert_panel(guild, inv_ch, "invites_hub", snd, skip_if_unchanged=True)
        if snd._last_changed:
            notes.append("تم تحديث لوحة بوابة الدعوات (توضيح الروابط الدائمة + BiDi)"
                         + (f" وتنظيف {cleaned} نسخة مكررة" if cleaned else ""))
        else:
            notes.append("لوحة بوابة الدعوات كانت محدّثة بالفعل (لم تُلمس)")
    else:
        notes.append(f"قناة {C.CH_INVITES} غير موجودة")
    await _refresh_invites(guild)
    notes.append("تمت مزامنة كاش الدعوات وتنظيف الأكواد المنتهية")
    return " • ".join(notes)


async def _mig_2026_r44_delta_fingerprints(guild: discord.Guild) -> str:
    """PR #44: يسجّل بصمات كل اللوحات الثابتة الحالية بصمت تام (Read-Only) دون تعديل أو إرسال أي رسالة."""
    cfg = get_cfg(guild.id)
    panels = cfg.setdefault("panels", {})
    locked = 0

    all_specs = [
        (C.CH_TRAP, "trap_warn", C.trap_warning_embed, None, "warning"),
        *_get_static_panel_specs(),
        *((ch, key, emb_fn, vw_fn, None) for ch, key, emb_fn, vw_fn in _get_guide_panel_specs()),
    ]
    for ch_name, key, emb_fn, vw_fn, img_nm in all_specs:
        entry = panels.get(key)
        if not isinstance(entry, dict) or not entry.get("msg") or entry.get("hash"):
            continue
        ch = find_text_channel(guild, ch_name)
        if ch is None:
            continue
        snd = await _panel_sender(ch, emb_fn(), vw_fn() if vw_fn else None, image_name=img_nm, panel_key=key)
        meta = snd._meta
        panels[key] = {
            "ch": entry.get("ch", ch.id),
            "msg": entry["msg"],
            "hash": meta["fingerprint"],
            "img_sha": meta["img_sha"],
        }
        locked += 1

    if locked > 0:
        save_cfg(guild.id, cfg)
    await _sync_roles_panels(guild, silent_fingerprint_only=True)
    return f"تم تثبيت بصمات {locked} لوحة ثابتة + لوحات الرتب بصمت (صفر تعديلات على الرسائل)"


async def _mig_2026_r45_fix_gateway_trap_perms(guild: discord.Guild) -> str:
    """PR #45: إصلاح صلاحيات القنوات الثلاث المتأثرة بخطأ bot.ov (القوانين + التفعيل + المصيدة) فقط دون لمس أي رسالة."""
    fixed_names = []
    targets = (
        (C.CH_RULES, gateway_unverified_ows(guild, hide_for_verified=False), "/update r45 — fix Rules perms"),
        (C.CH_VERIFY, gateway_unverified_ows(guild, hide_for_verified=True), "/update r45 — fix Verify perms"),
        (C.CH_TRAP, trap_ows(guild), "/update r45 — fix Trap perms"),
    )
    for ch_name, ows, rsn in targets:
        ch = find_text_channel(guild, ch_name)
        if ch is not None:
            await ch.edit(overwrites=ows, reason=rsn)
            fixed_names.append(ch.name)
    return (
        f"تم ضبط صلاحيات القنوات الثلاث بنجاح دون لمس أي رسالة: {', '.join(fixed_names)}"
        if fixed_names
        else "لم يتم العثور على قنوات البوابة المطلوبة"
    )


async def _mig_2026_r46_readable_bidi_copy(guild: discord.Guild) -> str:
    """PR #46: تحديث النصوص الثابتة المتغيّرة وفصل AR/EN؛ البدائل تُنشر قبل إزالة القديمة."""
    panel_stats, panel_errors = await run_panels_diff_update(guild)
    sticky_changed, sticky_unchanged, sticky_errors = await F.refresh_sticky_guides_diff(guild)

    topic_specs = {
        C.normalize_discord_name(name): topic
        for name, (topic, _slowmode) in C.CHANNEL_SPECS.items()
    }
    for old_name, new_name in C.LEGACY_CHANNEL_RENAMES.items():
        topic = C.CHANNEL_SPECS.get(new_name)
        if topic:
            topic_specs[C.normalize_discord_name(old_name)] = topic[0]

    topics_changed = 0
    topic_errors = []
    for ch in guild.text_channels:
        wanted_topic = topic_specs.get(C.normalize_discord_name(ch.name))
        if wanted_topic is None or ch.topic == wanted_topic:
            continue
        try:
            await ch.edit(topic=wanted_topic, reason="/update r46 — تنسيق وصف القناة واتجاهه")
            topics_changed += 1
        except Exception as ex:
            topic_errors.append(f"{ch.name}: {ex}")

    errors = panel_errors + sticky_errors + topic_errors
    if errors:
        raise RuntimeError("تعذّر تحديث بعض النصوص: " + " | ".join(errors[:5]))

    return (
        f"تم تحديث {panel_stats['changed']} لوحة و{sticky_changed} شريط إرشادي و{topics_changed} وصف قناة. "
        f"تم تجاوز {panel_stats['unchanged']} لوحة و{sticky_unchanged} شريطًا مطابقًا دون تعديل أو تغيير توقيت، "
        "تعدّلت الرسائل المسجّلة في مكانها؛ لم تُحذف النسخ الملتبسة."
    )


async def _mig_2026_r47_polish_and_deduplicate_panels(guild: discord.Guild) -> str:
    """PR #47: يبقى معلّقًا إذا تعذر إجراء تنظيف النسخ القديمة بأمان."""
    if not _LEGACY_MESSAGE_CLEANUP_ENABLED:
        raise RuntimeError("تنظيف التكرارات معطّل ولم يُسجّل الترحيل | Duplicate cleanup disabled")
    panel_stats, panel_errors = await run_panels_diff_update(guild)
    sticky_changed, sticky_unchanged, sticky_errors = await F.refresh_sticky_guides_diff(guild)
    errors = panel_errors + sticky_errors
    if errors:
        raise RuntimeError("تعذّر إنهاء تنظيف اللوحات: " + " | ".join(errors[:5]))
    return (
        f"تم تنسيق وتحديث {panel_stats['changed']} لوحة و{sticky_changed} شريط إرشادي، "
        f"وحذف {panel_stats['duplicates_cleaned']} نسخة لوحة مكررة. "
        f"تم فحص {panel_stats['unchanged']} لوحة و{sticky_unchanged} شريطًا دون إعادة نشر. "
        "أُبقيت الرسائل المطابقة، وتعدّلت الرسائل المسجّلة في مكانها."
    )


async def _cleanup_legacy_bot_news_guides(guild: discord.Guild) -> tuple[int, list[str]]:
    """ينظّف رسائل أدلة الأخبار القديمة التابعة للبوت فقط، ويترك أي رسالة عضو كما هي."""
    if not _LEGACY_MESSAGE_CLEANUP_ENABLED:
        return 0, ["تنظيف الأدلة القديمة معطّل حتى اختباره والموافقة | Legacy cleanup disabled"]
    cleaned = 0
    errors = []
    own_id = getattr(getattr(bot, "user", None), "id", None)
    targets = (
        (C.CH_ANNOUNCE, "announce_guide", "📢 دليل روم الأخبار والإنجازات ｜ News & Shortcuts Guide"),
        (C.GAM_NEWS, "gaming_news_guide", "📰 دليل روم أخبار الألعاب ｜ Gaming News & Shortcuts"),
    )

    def _normal_title(value: str) -> str:
        return re.sub(r"\s+", " ", C._BIDI_CLEAN_RX.sub("", str(value or ""))).strip().casefold()

    cfg = get_cfg(guild.id)
    panel_cfg = cfg.setdefault("panels", {})
    for channel_name, key, title in targets:
        channel = find_text_channel(guild, channel_name)
        if channel is None:
            continue
        local_errors = []
        entry = panel_cfg.get(key)
        if isinstance(entry, dict) and entry.get("msg"):
            try:
                message = await channel.fetch_message(entry["msg"])
            except discord.NotFound:
                message = None
            except Exception as ex:
                message = None
                local_errors.append(f"تعذّر جلب سجل لوحة {key}: {ex}")
            if message is not None:
                author_id = getattr(getattr(message, "author", None), "id", None)
                actual_titles = [getattr(embed, "title", "") or "" for embed in message.embeds]
                if own_id is None or author_id != own_id:
                    local_errors.append(f"تم حفظ معرّف غير تابع للبوت للوحة {key}؛ الرسالة تُركت دون تعديل")
                elif not any(_normal_title(actual) == _normal_title(title) for actual in actual_titles):
                    local_errors.append(f"رسالة اللوحة {key} لا تطابق العنوان القديم؛ تم الحفاظ عليها")
                else:
                    try:
                        await message.delete()
                        cleaned += 1
                    except discord.NotFound:
                        pass
                    except (discord.Forbidden, discord.HTTPException) as ex:
                        local_errors.append(f"تعذّر حذف دليل البوت القديم {key}: {ex}")

        cleanup_errors = []
        cleaned += await _purge_stale_bot_panels(
            channel, keep_ids=set(), match_titles=[title], errors=cleanup_errors)
        local_errors.extend(cleanup_errors)
        if local_errors:
            errors.extend(local_errors)
        else:
            panel_cfg.pop(key, None)
            save_cfg(guild.id, cfg)
    return cleaned, errors


async def _ensure_free_games_channel(guild: discord.Guild):
    """ينشئ/يضبط قناة عروض الألعاب داخل Gaming مع قراءة للأعضاء فقط."""
    gaming_category = find_category(guild, C.CAT_GAMING)
    if gaming_category is None:
        raise RuntimeError(f"قسم الألعاب غير موجود: {C.CAT_GAMING} — شغّل /setup أولًا")
    expected_overwrites = {
        **verified_ows(guild, send=False),
        **panel_staff_ows(guild),
    }
    errors = []
    channel = await ensure_text(
        guild, gaming_category, C.GAM_FREE_GAMES, errors,
        overwrites=expected_overwrites)
    if channel is None:
        detail = " | ".join(errors) or "لم تُنشأ القناة"
        raise RuntimeError(f"تعذّر تجهيز قناة الألعاب المجانية: {detail}")

    topic, slowmode = C.CHANNEL_SPECS[C.GAM_FREE_GAMES]
    edits = {}
    if channel.name != C.GAM_FREE_GAMES:
        edits["name"] = C.GAM_FREE_GAMES
    if getattr(channel, "category_id", None) != gaming_category.id:
        edits["category"] = gaming_category
    if (getattr(channel, "topic", None) or "") != topic:
        edits["topic"] = topic
    if getattr(channel, "slowmode_delay", None) != slowmode:
        edits["slowmode_delay"] = slowmode
    if getattr(channel, "overwrites", None) != expected_overwrites:
        edits["overwrites"] = expected_overwrites
    if edits:
        await channel.edit(**edits, reason="/update r48 — تجهيز قناة عروض الألعاب المجانية")

    # تحقق بعد التعديل كي لا يُسجّل الترحيل نجاحًا إذا تعذّر تطبيق الإعدادات.
    if channel.name != C.GAM_FREE_GAMES:
        raise RuntimeError(f"اسم قناة الألعاب المجانية لم يتحدّث: {channel.name}")
    if getattr(channel, "category_id", None) != gaming_category.id:
        raise RuntimeError("قناة الألعاب المجانية ليست داخل قسم Gaming")
    if (getattr(channel, "topic", None) or "") != topic:
        raise RuntimeError("تعذّر تثبيت وصف قناة الألعاب المجانية")
    if getattr(channel, "overwrites", None) != expected_overwrites:
        raise RuntimeError("تعذّر ضبط صلاحيات القراءة فقط لقناة الألعاب المجانية")
    if getattr(channel, "slowmode_delay", None) != slowmode:
        raise RuntimeError("تعذّر ضبط مهلة إرسال قناة الألعاب المجانية")
    return channel


async def _cleanup_public_personal_invite_cards(guild: discord.Guild) -> tuple[int, list[str]]:
    """يحذف بطاقات الدعوة الشخصية القديمة التابعة للبوت فقط، ولا يلمس رسائل الأعضاء."""
    if not _LEGACY_MESSAGE_CLEANUP_ENABLED:
        return 0, ["تنظيف بطاقات الدعوة العامة معطّل؛ قد تبقى روابط قديمة مكشوفة | Invite cleanup disabled"]
    if _db is None:
        return 0, ["قاعدة البيانات غير مهيّأة"]
    own_id = getattr(getattr(bot, "user", None), "id", None)
    if own_id is None:
        return 0, ["تعذّر التحقق من مالك رسائل البوت"]

    rows = _db.execute(
        "SELECT user_id, message_id, channel_id FROM personal_invites "
        "WHERE guild_id=? AND (message_id!=0 OR channel_id!=0)",
        (guild.id,),
    ).fetchall()
    guild_channels = {getattr(channel, "id", 0): channel
                      for channel in getattr(guild, "text_channels", ())}
    hub = find_text_channel(guild, C.CH_INVITES)
    scan_channels: dict[int, object] = {hub.id: hub} if hub is not None else {}
    errors: list[str] = []
    removed = 0
    seen: set[tuple[int, int]] = set()

    async def _resolve_channel(channel_id: int):
        channel = scan_channels.get(channel_id) or guild_channels.get(channel_id)
        if channel is not None:
            scan_channels[channel_id] = channel
            return channel
        getter = getattr(guild, "get_channel", None)
        if callable(getter):
            channel = getter(channel_id)
        if channel is None:
            fetcher = getattr(bot, "fetch_channel", None)
            if not callable(fetcher):
                return None
            channel = await fetcher(channel_id)
        if channel is not None:
            actual_gid = getattr(getattr(channel, "guild", None), "id", guild.id)
            if actual_gid != guild.id:
                raise RuntimeError(f"القناة {channel_id} ليست ضمن السيرفر الحالي")
            scan_channels[channel_id] = channel
        return channel

    for user_id, raw_message_id, raw_channel_id in rows:
        message_id, channel_id = int(raw_message_id or 0), int(raw_channel_id or 0)
        if not message_id or not channel_id:
            _db.execute(
                "UPDATE personal_invites SET message_id=0, channel_id=0 "
                "WHERE guild_id=? AND user_id=?",
                (guild.id, user_id),
            )
            continue
        try:
            channel = await _resolve_channel(channel_id)
        except discord.NotFound:
            channel = None
        except Exception as ex:
            errors.append(f"تعذّر جلب قناة بطاقة العضو {user_id}: {ex}")
            continue
        if channel is None:
            # قناة محذوفة: الرسالة لم تعد موجودة، لذا امسح المؤشر القديم فقط.
            _db.execute(
                "UPDATE personal_invites SET message_id=0, channel_id=0 "
                "WHERE guild_id=? AND user_id=?",
                (guild.id, user_id),
            )
            continue
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            message = None
        except Exception as ex:
            errors.append(f"تعذّر فحص بطاقة العضو {user_id} ({message_id}): {ex}")
            continue
        if message is not None:
            seen.add((channel_id, message_id))
            author_id = getattr(getattr(message, "author", None), "id", None)
            if author_id == own_id:
                try:
                    await message.delete()
                    removed += 1
                except discord.NotFound:
                    pass
                except Exception as ex:
                    errors.append(f"تعذّر حذف بطاقة البوت للعضو {user_id}: {ex}")
                    continue
            else:
                log.warning(
                    "مرجع بطاقة الدعوة للعضو %s يشير إلى رسالة ليست للبوت؛ تُركت كما هي",
                    user_id,
                )
        _db.execute(
            "UPDATE personal_invites SET message_id=0, channel_id=0 "
            "WHERE guild_id=? AND user_id=?",
            (guild.id, user_id),
        )

    def _is_personal_invite_card(message) -> bool:
        filename_match = any(
            re.fullmatch(r"invite_card_[0-9]+\.png", str(getattr(attachment, "filename", "")), re.IGNORECASE)
            for attachment in getattr(message, "attachments", ())
        )
        footer_match = any(
            C.SERVER_NAME in (getattr(getattr(embed, "footer", None), "text", "") or "")
            and "Auto-updated" in (getattr(getattr(embed, "footer", None), "text", "") or "")
            for embed in getattr(message, "embeds", ())
        )
        return filename_match or footer_match

    for channel_id, channel in list(scan_channels.items()):
        history = getattr(channel, "history", None)
        if not callable(history):
            errors.append(f"قناة الدعوات {channel_id} لا تدعم فحص السجل")
            continue

        async def _inspect(message, channel_id=channel_id):
            nonlocal removed
            message_id = getattr(message, "id", None)
            key = (channel_id, message_id)
            if message_id is not None and key in seen:
                return
            if message_id is not None:
                seen.add(key)
            if getattr(getattr(message, "author", None), "id", None) != own_id:
                return
            if not _is_personal_invite_card(message):
                return
            try:
                await message.delete()
                removed += 1
            except discord.NotFound:
                pass
            except Exception as ex:
                errors.append(f"تعذّر حذف بطاقة الدعوة القديمة {message_id}: {ex}")

        try:
            async for message in history(limit=None):
                await _inspect(message)
        except Exception as ex:
            errors.append(f"تعذّر فحص سجل قناة الدعوات {channel_id}: {ex}")
        pins = getattr(channel, "pins", None)
        if callable(pins):
            try:
                for message in await pins():
                    await _inspect(message)
            except Exception as ex:
                errors.append(f"تعذّر فحص تثبيتات قناة الدعوات {channel_id}: {ex}")

    _db.commit()
    return removed, errors


async def _mig_2026_r49_private_invite_cards(guild: discord.Guild) -> str:
    """يحدّث واجهة الدعوات الخاصة وينظّف البطاقات العامة القديمة بأمان."""
    errors = []
    removed, cleanup_errors = await _cleanup_public_personal_invite_cards(guild)
    errors.extend(cleanup_errors)
    inv_ch = find_text_channel(guild, C.CH_INVITES)
    if inv_ch is None:
        errors.append(f"قناة الدعوات غير موجودة: {C.CH_INVITES}")
    else:
        try:
            sender = await _panel_sender(
                inv_ch, invite_hub_panel_embed(), InviteHubView(), image_name="invites", panel_key="invites_hub")
            await upsert_panel(guild, inv_ch, "invites_hub", sender, skip_if_unchanged=True)
        except Exception as ex:
            errors.append(f"تعذّر تحديث لوحة الدعوات الخاصة: {ex}")
    if errors:
        raise RuntimeError("تعذّر إكمال تحديث خصوصية الدعوات: " + " | ".join(errors[:8]))
    return f"تم تنظيف {removed} بطاقة دعوة شخصية قديمة وتحديث اللوحة؛ الروابط والصور والإحصاءات تُعرض لصاحبها عبر رد خاص فقط."


async def _mig_2026_r48_invite_refresh_and_free_games(guild: discord.Guild) -> str:
    """PR #48: تحديث بطاقة الدعوات بصريًا، تدقيق اللوحات بأمان، وإضافة قناة الألعاب المجانية."""
    channel = await _ensure_free_games_channel(guild)
    panel_stats, panel_errors = await run_panels_diff_update(guild)
    legacy_cleaned, legacy_errors = await _cleanup_legacy_bot_news_guides(guild)
    sticky_changed, sticky_unchanged, sticky_errors = await F.refresh_sticky_guides_diff(guild)
    errors = panel_errors + legacy_errors + sticky_errors
    if errors:
        raise RuntimeError("بقيت خطوات لم تكتمل؛ لم يُسجّل الترحيل نجاحًا: " + " | ".join(errors[:8]))

    game_category = find_category(guild, C.CAT_GAMING)
    await _bulk_order_positions(
        guild,
        [[find_text_channel(guild, name, cat=game_category)
          for name in (C.CH_GAME_PLAY, C.GAM_CHAT, C.GAM_NEWS, C.GAM_FREE_GAMES, C.GAM_CLIPS)]
         + [find_voice_channel(guild, C.CH_GAME_JOIN, cat=game_category),
            find_voice_channel(guild, C.CH_VOICE_MAIN, cat=game_category),
            find_voice_channel(guild, C.CH_AFK, cat=game_category)]],
        reason="/update r48 — ترتيب قناة الألعاب المجانية",
    )
    return (
        f"تم تجهيز {channel.mention} داخل Gaming بصلاحيات قراءة فقط، وتحديث {panel_stats['changed']} لوحة "
        f"وتنظيف {panel_stats['duplicates_cleaned']} نسخة لوحة و{legacy_cleaned} دليل أخبار قديم تابع للبوت. "
        f"تم فحص {panel_stats['unchanged']} لوحة و{sticky_unchanged} شريطًا دون إعادة نشر، "
        f"وتعديل {sticky_changed} شريطًا مسجّلًا في مكانه."
    )


# قائمة التحديثات التفاضلية الجديدة — كل إصلاح جديد في المستقبل يُضاف هنا كخطوة واحدة مستقلة فقط!
LIVE_UPDATE_MIGRATIONS: tuple[tuple[str, str, object], ...] = (
    ("2026_r43_invite_hub_permanent_bidi", "🎟️ تحديث لوحة بوابة الدعوات (الروابط الدائمة + BiDi) وكاش الدعوات (PR #43)", _mig_2026_r43_invite_hub),
    ("2026_r44_delta_panel_fingerprints", "🔒 تفعيل نظام التحديث التفاضلي وتثبيت بصمات اللوحات بصمت (PR #44)", _mig_2026_r44_delta_fingerprints),
    ("2026_r45_fix_gateway_trap_ov_perms", "🛡️ إصلاح صلاحيات القوانين والتفعيل والمصيدة (إصلاح bot.ov) بدون لمس الرسائل (PR #45)", _mig_2026_r45_fix_gateway_trap_perms),
    ("2026_r46_readable_bidi_copy", "🧭 تحسين وضوح كل اللوحات والأشرطة وأوصاف القنوات مع تصحيح RTL/LTR (PR #46)", _mig_2026_r46_readable_bidi_copy),
    ("2026_r47_panel_polish_and_deduplication", "✨ تنسيق بصري أوضح وتنظيف نسخ اللوحات المكررة في كل روم (PR #47)", _mig_2026_r47_polish_and_deduplicate_panels),
    ("2026_r48_invite_refresh_and_free_games", "🎟️ تحديث لوحة الدعوات وإضافة إعلانات الألعاب المجانية التلقائية", _mig_2026_r48_invite_refresh_and_free_games),
    ("2026_r49_private_invite_cards", "🔒 جعل بطاقات وروابط الدعوة خاصة بصاحبها وتنظيف النسخ العامة القديمة", _mig_2026_r49_private_invite_cards),
)


async def run_delta_update(guild: discord.Guild) -> tuple[list[tuple[str, str, str]], list[str]]:
    """ينفّذ فقط التحديثات الجديدة المعلّقة التي لم تُطبّق بعد على هذا السيرفر — ولا يلمس أي تحديث قديم أو رسالة ثابتة!"""
    if not guild.me or not guild.me.guild_permissions.administrator:
        return [], ["❌ البوت محتاج صلاحية Administrator."]
    _ensure_baseline_updates(guild.id)
    applied = _get_applied_updates(guild.id)
    done: list[tuple[str, str, str]] = []
    errors: list[str] = []
    for uid, title, fn in LIVE_UPDATE_MIGRATIONS:
        if uid in applied:
            continue
        try:
            detail = await fn(guild)
            _mark_update_applied(guild.id, uid, detail)
            done.append((uid, title, detail))
        except Exception as ex:
            errors.append(f"`{uid}`: {ex}")
    return done, errors


def _visible_panel_channel(guild, channel_id):
    """Only use cached guild text channels and active threads; never fetch outside the guild."""
    if not channel_id:
        return None
    return next((channel for channel in (*getattr(guild, "text_channels", ()),
                                        *getattr(guild, "threads", ()))
                 if getattr(channel, "id", None) == channel_id), None)


def _recorded_panel_channel(guild, default_channel, channel_id):
    if not channel_id:
        return None if getattr(default_channel, "archived", False) else default_channel
    if default_channel is not None and channel_id == getattr(default_channel, "id", None):
        result = default_channel
    else:
        result = _visible_panel_channel(guild, channel_id)
    # Editing an archived thread can unarchive it; require a separate manual action.
    return None if getattr(result, "archived", False) else result


async def _verify_active_panel_thread(guild, channel):
    """Re-fetch a cached thread before writes; this is still not an atomic Discord lock."""
    if not isinstance(channel, discord.Thread):
        return channel
    try:
        fresh = await guild.fetch_channel(channel.id)
    except (discord.HTTPException, discord.InvalidData, OSError) as ex:
        raise RuntimeError("تعذّر التحقق من الثريد | Thread verification failed") from ex
    if (not isinstance(fresh, discord.Thread) or fresh.id != channel.id
            or getattr(getattr(fresh, "guild", None), "id", None) != guild.id
            or fresh.archived):
        raise RuntimeError("الثريد مؤرشف أو تغيّر؛ لم نعدّل شيئًا | Thread is archived or changed")
    return fresh


async def run_panels_diff_update(guild: discord.Guild, *, only_tracked: bool = True) -> tuple[dict, list[str]]:
    """يفحص اللوحات الثابتة ويعدّل فقط اللوحات التي تغيّر محتواها الفعلي (حسب SHA-1)، ويتخطى كل الثابت بصفر تعديلات."""
    st = {"changed": 0, "unchanged": 0, "duplicates_cleaned": 0, "untracked_skipped": 0}
    errors: list[str] = []
    all_specs = [
        (C.CH_TRAP, "trap_warn", C.trap_warning_embed, None, "warning", True),
        *((ch, key, emb_fn, vw_fn, img_nm, False) for ch, key, emb_fn, vw_fn, img_nm in _get_static_panel_specs()),
        *((ch, key, emb_fn, vw_fn, None, True) for ch, key, emb_fn, vw_fn in _get_guide_panel_specs()),
    ]
    for ch_name, key, emb_fn, vw_fn, img_nm, should_pin in all_specs:
        panels = get_cfg(guild.id).get("panels", {})
        entry = panels.get(key) if isinstance(panels, dict) else None
        if not isinstance(entry, dict) or not entry.get("msg"):
            st["untracked_skipped"] += 1
            continue
        ch = _recorded_panel_channel(guild, find_text_channel(guild, ch_name), entry.get("ch"))
        if ch is None:
            errors.append(f"لوحة {key}: القناة المسجّلة غير متاحة | Recorded channel unavailable")
            continue
        try:
            snd = await _panel_sender(ch, emb_fn(), vw_fn() if vw_fn else None, image_name=img_nm, panel_key=key)
            st["duplicates_cleaned"] += await upsert_panel(
                guild, ch, key, snd, skip_if_unchanged=True,
                allow_create=False)
            errors.extend(getattr(snd, "_cleanup_errors", ()))
            if snd._last_changed:
                if should_pin:
                    await _pin_panel(ch, key, errors=errors)
                st["changed"] += 1
            else:
                st["unchanged"] += 1
        except Exception as ex:
            errors.append(f"لوحة {key}: {ex}")

    role_cfg = get_cfg(guild.id).get("panels", {})
    role_ids = role_cfg.get("roles_multi", []) if isinstance(role_cfg, dict) else []
    if not isinstance(role_ids, (list, tuple)):
        role_ids = []
    tracked_roles = sum(bool(index < len(role_ids) and role_ids[index]) for index in range(3))
    st["untracked_skipped"] += 3 - tracked_roles
    r_changed, r_cleaned, r_errs = await _sync_roles_panels(guild, tracked_only=True)
    st["changed"] += r_changed
    if not r_errs:
        st["unchanged"] += max(0, tracked_roles - r_changed)
    st["duplicates_cleaned"] += r_cleaned
    errors.extend(r_errs)
    return st, errors


async def preview_tracked_panels(guild) -> list[tuple[str, str]]:
    """معاينة القراءة فقط للوحات المفردة المسجّلة؛ لا تُنشئ أو تعدّل أو تحذف شيئًا."""
    own_id = getattr(getattr(bot, "user", None), "id", None)
    if own_id is None:
        raise RuntimeError("تعذّر التحقق من هوية البوت | Bot identity unavailable")
    cfg = get_cfg(guild.id)
    panels = cfg.get("panels", {}) if isinstance(cfg, dict) else {}
    if not isinstance(panels, dict):
        raise TypeError("إعداد اللوحات غير صالح | Invalid panel configuration")
    specs = [(C.CH_TRAP, "trap_warn", C.trap_warning_embed, None, "warning"),
             *_get_static_panel_specs(),
             *((ch, key, factory, view, None) for ch, key, factory, view in _get_guide_panel_specs())]
    results = []
    for ch_name, key, factory, view_factory, image_name in specs:
        entry = panels.get(key)
        if not isinstance(entry, dict) or not entry.get("msg"):
            results.append((key, "untracked"))
            continue
        channel = _recorded_panel_channel(guild, find_text_channel(guild, ch_name), entry.get("ch"))
        if channel is None:
            results.append((key, "channel_missing"))
            continue
        try:
            channel = await _verify_active_panel_thread(guild, channel)
            message = await channel.fetch_message(entry["msg"])
        except discord.NotFound:
            results.append((key, "message_missing"))
            continue
        except (discord.HTTPException, OSError, RuntimeError, ValueError, TypeError, AttributeError):
            results.append((key, "unavailable"))
            continue
        if getattr(getattr(message, "author", None), "id", None) != own_id:
            results.append((key, "not_bot"))
            continue
        try:
            sender = await _panel_sender(channel, factory(), view_factory() if view_factory else None,
                                         image_name=image_name, panel_key=key)
            meta = sender._meta
            img_sha = meta.get("img_sha", "")
            expected_image = meta.get("image_name") if img_sha else None
            same_image = not expected_image or entry.get("img_sha", "") == img_sha
            same = same_image and _message_matches_panel(
                message, meta.get("content"), meta.get("embed"), expected_image, meta.get("view"))
            results.append((key, "unchanged" if same else "different"))
        except (discord.HTTPException, OSError, ValueError, TypeError, AttributeError):
            results.append((key, "unavailable"))
    roles = panels.get("roles_multi") or []
    role_channels = panels.get("roles_multi_channels", [])
    default_role_channel = find_text_channel(guild, C.CH_ROLES)
    role_embeds = roles_panel_embeds()
    role_views = [NationPanelView(guild), GamesPanelView(guild), StreamerPanelView(guild)]
    for index, key in enumerate(("roles_countries", "roles_ranks", "roles_alerts")):
        if not isinstance(roles, (list, tuple)) or index >= len(roles) or not roles[index]:
            results.append((key, "untracked"))
            continue
        if not isinstance(role_channels, (list, tuple)):
            results.append((key, "unavailable"))
            continue
        channel_id = role_channels[index] if index < len(role_channels) else None
        role_channel = _recorded_panel_channel(guild, default_role_channel, channel_id)
        if role_channel is None:
            results.append((key, "channel_missing"))
            continue
        try:
            role_channel = await _verify_active_panel_thread(guild, role_channel)
            message = await role_channel.fetch_message(int(roles[index]))
            if getattr(getattr(message, "author", None), "id", None) != own_id:
                results.append((key, "not_bot"))
                continue
            sender = await _panel_sender(role_channel, role_embeds[index], role_views[index],
                                         image_name="roles" if index == 0 else None, panel_key=key)
            meta = sender._meta
            image_name = meta.get("image_name") if meta.get("img_sha") else None
            same_image = not image_name or panels.get("roles_img_sha", "") == meta.get("img_sha")
            same = same_image and _message_matches_panel(message, meta.get("content"),
                                                         meta.get("embed"), image_name, meta.get("view"))
            results.append((key, "unchanged" if same else "different"))
        except discord.NotFound:
            results.append((key, "message_missing"))
        except (discord.HTTPException, OSError, RuntimeError, ValueError, TypeError, AttributeError):
            results.append((key, "unavailable"))
    return results


def build_update_status_text(guild: discord.Guild) -> str:
    """يعرض حالة التحديثات المعلّقة والمطبّقة للسيرفر بدون تعديل أي شيء."""
    applied = _get_applied_updates(guild.id)
    pending = [(uid, title) for uid, title, _ in LIVE_UPDATE_MIGRATIONS if uid not in applied]
    lines = ["📋 **حالة تحديثات السيرفر (معاينة فقط — لم يتم تعديل أي شيء):**",
             "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈"]
    if pending:
        lines.append(f"⏳ **تحديثات جديدة معلّقة بانتظار التطبيق ({len(pending)}):**")
        for uid, title in pending:
            lines.append(f"◈ `{uid}` — {title}")
        lines.append("\n⚠️ التنفيذ قد يغيّر الصلاحيات واللوحات والقنوات ويحذف موارد محددة؛ "
                     "المعاينة لا تفحص الفروق الفعلية ولا تضمن النتيجة. | "
                     "Execution may change or delete resources; this is not a live diff.")
    else:
        lines.append("✅ **لا توجد ترحيلات معلّقة في السجل؛ لم نتحقق من حالة السيرفر الفعلية.**")
        lines.append("⚠️ الإصلاح الشامل قد يغيّر القنوات والصلاحيات؛ هذه ليست مقارنة فعلية. | "
                     "Full repair may change resources; this is not a live diff.")
    done_all = list(BASELINE_APPLIED_UPDATES) + [(u, t) for u, t, _ in LIVE_UPDATE_MIGRATIONS]
    done_lines = []
    for uid, title in done_all:
        if uid in applied:
            ts, _ = applied[uid]
            done_lines.append(f"✓ `{uid}` — {title} (<t:{int(ts)}:d>)")
    if done_lines:
        lines.append(f"\n📌 **التحديثات المطبّقة والمثبّتة مسبقًا ({len(done_lines)}):**")
        lines.extend(done_lines[-8:])
    return C.bidi_fix("\n".join(lines))


async def run_full_setup_repair(guild: discord.Guild):
    """يشغّل الترحيلات ويطابق موارد /setup؛ يحذف أسماء القنوات العامة القديمة المحددة فقط ويحفظ بقية المحتوى."""
    migrations_done, errors = await run_delta_update(guild)
    try:
        roles_created, setup_errors, setup_stats = await run_setup(guild)
        errors.extend(setup_errors)
    except Exception as ex:
        roles_created = 0
        setup_stats = {}
        errors.append(f"إعادة توفيق موارد /setup: {ex}")
    return migrations_done, roles_created, setup_stats, errors


# كتالوج عرض فقط: لا يستدعي إرسال اللوحات أو تحديث إعدادات السيرفر.
_TEXT_CATALOG_CHOICES = (
    ("القوانين | Rules", "rules"), ("التفعيل | Verification", "gate"),
    ("الدعوات | Invites", "invites_hub"), ("التذاكر | Tickets", "tickets"),
    ("السوق | Shop", "shop"), ("الألعاب | Games", "game_hub"),
    ("رومات الإدارة | Admin rooms", "admin_rooms"), ("الترحيب | Welcome", "welcome_card"),
    ("دليل الأوامر | Commands", "commands_guide"), ("دليل الترقيات | Levels", "levelup_guide"),
    ("دليل الإدارة | Staff guide", "staff_ops_guide"), ("تحذير المصيدة | Trap", "trap_warn"),
    ("الدول | Countries", "roles_countries"), ("الرتب | Ranks", "roles_ranks"),
    ("التنبيهات | Alerts", "roles_alerts"),
    ("شريط الشات | Chat bar", "sticky_chat"), ("شريط التعارف | Intro bar", "sticky_intro"),
    ("شريط الاقتراحات | Suggestions bar", "sticky_suggestions"),
    ("شريط الوسائط | Media bar", "sticky_media"), ("شريط الكلان | Clan bar", "sticky_clan"),
    ("شريط الألعاب | Gaming bar", "sticky_gaming"), ("شريط البث | Streams bar", "sticky_streams"),
)


def _text_catalog_embed(key: str) -> discord.Embed | None:
    """النصوص الحالية المبنية محليًا فقط؛ لا يقرأ الرسائل المنشورة أو يطابقها."""
    factories = {key: factory for _channel, key, factory, _view, _image in _get_static_panel_specs()}
    factories.update({key: factory for _channel, key, factory, _view in _get_guide_panel_specs()})
    factories["trap_warn"] = C.trap_warning_embed
    if key in factories:
        return C.bidi_fix_embed(factories[key]())
    role_keys = ("roles_countries", "roles_ranks", "roles_alerts")
    if key in role_keys:
        return C.bidi_fix_embed(roles_panel_embeds()[role_keys.index(key)])
    if key.startswith("sticky_") and key[7:] in F._STICKY_DEFS:
        return F._build_sticky_embed(key[7:])
    return None


@bot.tree.command(name="text_catalog", description="📖 عرض النصوص الحالية للّوحات والأشرطة — قراءة فقط")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.describe(item="النص المطلوب | Text to preview")
@app_commands.choices(item=[app_commands.Choice(name=name, value=value) for name, value in _TEXT_CATALOG_CHOICES])
@need_level(4)
async def text_catalog_cmd(interaction: discord.Interaction, item: str):
    embed = _text_catalog_embed(item)
    if embed is None:
        return await interaction.response.send_message(
            "❌ النص مش موجود | Text not found.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
    return await interaction.response.send_message(
        content="📖 معاينة النص الحالي فقط؛ لا تتضمن الأزرار أو الصور | Text preview only.",
        embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


_PANEL_AUDIT_LOCKS: dict[int, asyncio.Lock] = {}
_PANEL_AUDIT_LIMIT = 500
_PANEL_ARCHIVE_LIMIT = 50
_PANEL_SCAN_CHANNEL_LIMIT = 1000


async def _panel_scan_channels(guild):
    """Bounded read-only enumeration of channels, active and archived threads.

    Private archived enumeration requires manage_threads. A failure or any
    bound hit must be propagated so approval/publication can fail closed.
    """
    channels, visited = [], {}
    failed = truncated = 0

    def add(channel):
        nonlocal failed, truncated
        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            raise ValueError("Channel identity unavailable")
        if channel_id in visited:
            if bool(getattr(channel, "archived", False)) != bool(getattr(visited[channel_id], "archived", False)):
                failed += 1
            return True
        if len(channels) >= _PANEL_SCAN_CHANNEL_LIMIT:
            truncated += 1
            return False
        visited[channel_id] = channel
        channels.append(channel)
        return True

    text_channels = tuple(getattr(guild, "text_channels", ()))
    forums = tuple(getattr(guild, "forums", ()))
    # Discord's active_threads endpoint sees accessible active threads beyond the
    # local cache. Keep cached entries too; disagreement makes the scan incomplete.
    try:
        active_threads = await guild.active_threads()
    except (discord.HTTPException, discord.InvalidData, OSError, AttributeError, TypeError, ValueError):
        active_threads = ()
        failed += 1
    for channel in (*text_channels, *getattr(guild, "threads", ()), *active_threads):
        if not add(channel):
            return channels, failed, truncated

    parents = [(parent, (False, True)) for parent in text_channels]
    parents.extend((parent, (None,)) for parent in forums)
    if len(parents) > _PANEL_SCAN_CHANNEL_LIMIT:
        truncated += 1
        parents = parents[:_PANEL_SCAN_CHANNEL_LIMIT]
    for parent, modes in parents:
        for mode in modes:
            try:
                kwargs = {"limit": _PANEL_ARCHIVE_LIMIT + 1}
                if mode is not None:
                    kwargs["private"] = mode
                seen = 0
                async for thread in parent.archived_threads(**kwargs):
                    seen += 1
                    if seen > _PANEL_ARCHIVE_LIMIT:
                        truncated += 1
                        break
                    if not add(thread):
                        return channels, failed, truncated
            except (discord.HTTPException, OSError, AttributeError, TypeError, ValueError):
                failed += 1
    return channels, failed, truncated


def _panel_audit_signatures(guild) -> dict[str, tuple[set[str], str]]:
    """بصمات استدلالية للمعاينة فقط؛ التطابق لا يثبت الملكية أو يسمح بالحذف."""
    specs = [(key, factory, view) for _ch, key, factory, view, _img in _get_static_panel_specs()]
    specs.extend((key, factory, view) for _ch, key, factory, view in _get_guide_panel_specs())
    signatures = {}
    for key, factory, view_factory in specs:
        embed = factory()
        view = view_factory() if view_factory else None
        title = C._BIDI_CLEAN_RX.sub("", embed.title or "").strip().casefold()
        signatures[key] = (set(_panel_view_custom_ids(view)), title)
    trap = C.trap_warning_embed()
    signatures["trap_warn"] = (set(), C._BIDI_CLEAN_RX.sub("", trap.title or "").strip().casefold())
    for key, embed, view in zip(
        ("roles_countries", "roles_ranks", "roles_alerts"), roles_panel_embeds(),
        (NationPanelView(guild), GamesPanelView(guild), StreamerPanelView(guild)), strict=True,
    ):
        signatures[key] = (set(_panel_view_custom_ids(view)),
                           C._BIDI_CLEAN_RX.sub("", embed.title or "").strip().casefold())
    for kind in F._STICKY_DEFS:
        embed = F._build_sticky_embed(kind)
        signatures[f"sticky_{kind}"] = (
            set(_panel_view_custom_ids(F._build_sticky_view(kind))),
            C._BIDI_CLEAN_RX.sub("", embed.title or "").strip().casefold())
    return signatures


async def _audit_managed_messages(guild) -> tuple[list[tuple[str, int, int, bool]], int, int]:
    """فحص محدود للقراءة فقط؛ لا يتبنى الرسائل ولا يعدّلها أو يحذفها."""
    own_id = getattr(getattr(bot, "user", None), "id", None)
    if own_id is None:
        raise RuntimeError("تعذّر التحقق من هوية البوت | Bot identity unavailable")
    signatures = _panel_audit_signatures(guild)
    results = []
    channels, failed, archive_truncated = await _panel_scan_channels(guild)
    for channel in channels:
        matches = ambiguous = seen = 0
        try:
            async for message in channel.history(limit=_PANEL_AUDIT_LIMIT + 1):
                seen += 1
                if seen > _PANEL_AUDIT_LIMIT:
                    break
                if getattr(getattr(message, "author", None), "id", None) != own_id:
                    continue
                ids = {str(child.custom_id) for row in (getattr(message, "components", ()) or ())
                       for child in (getattr(row, "children", ()) or ())
                       if getattr(child, "custom_id", None)}
                titles = {C._BIDI_CLEAN_RX.sub("", getattr(embed, "title", "") or "").strip().casefold()
                          for embed in getattr(message, "embeds", ())}
                keys = {key for key, (expected_ids, title) in signatures.items()
                        if (ids & expected_ids) or (title and title in titles)}
                marker = _panel_message_marker(message)
                if marker in signatures:
                    keys.add(marker)
                if keys:
                    matches += 1
                    ambiguous += len(keys) > 1
            if matches or seen > _PANEL_AUDIT_LIMIT:
                results.append((str(getattr(channel, "name", "channel")), matches, ambiguous,
                                seen > _PANEL_AUDIT_LIMIT))
        except (discord.HTTPException, OSError, AttributeError):
            failed += 1
    return results, failed, archive_truncated


@bot.tree.command(name="panel_audit", description="🔎 معاينة مرشّحات اللوحات بدون أي تعديل أو حذف")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def panel_audit_cmd(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        return await interaction.response.send_message("❌ للسيرفرات فقط | Servers only.", ephemeral=True)
    lock = _PANEL_AUDIT_LOCKS.setdefault(guild.id, asyncio.Lock())
    if lock.locked():
        return await interaction.response.send_message(
            "⏳ الفحص شغّال | Audit already running.", ephemeral=True)
    async with lock:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            results, failed, archive_truncated = await _audit_managed_messages(guild)
        except Exception:
            log.exception("Panel audit failed")
            return await interaction.followup.send(
                "❌ تعذّر الفحص | Audit failed.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        lines = ["🔎 **مرشّحات فقط — لم نعدّل أو نحذف شيئًا | Read-only candidates**",
                 f"حتى {_PANEL_AUDIT_LIMIT} رسالة لكل قناة وثريد، وحتى {_PANEL_ARCHIVE_LIMIT} مؤرشف لكل نوع وقناة.",
                 "الثريدات الخاصة تحتاج صلاحية إدارتها؛ النتائج محدودة وليست إثبات ملكية."]
        for name, count, ambiguous, limited in results:
            safe_name = discord.utils.escape_markdown(discord.utils.escape_mentions(name))[:80]
            line = f"• {safe_name}: {count} مرشّح، {ambiguous} ملتبس" + (" ⚠️ سجل مقطوع" if limited else "")
            if len("\n".join(lines + [line])) > 1600:
                lines.append("⚠️ باقي النتائج لم تُعرض لضيق المساحة.")
                break
            lines.append(line)
        lines.append(f"⚠️ فحوص تعذّرت: {failed}، قوائم مؤرشفة مقطوعة: {archive_truncated}. لا حذف تلقائي.")
        await interaction.followup.send("\n".join(lines), ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())


# نشر جديد يظل معطّلًا حتى مراجعة الترحيل واختبار تكامل بموافقة منفصلة.
_PANEL_NEW_PUBLICATION_ENABLED = False
# Stable footer markers identify newer panels; older panels use conservative heuristics.
_PANEL_ROLE_KEYS = ("roles_countries", "roles_ranks", "roles_alerts")


def _panel_recovery_target(guild, key):
    specs = [(C.CH_TRAP, "trap_warn"),
             *((ch, name) for ch, name, *_ in _get_static_panel_specs()),
             *((ch, name) for ch, name, *_ in _get_guide_panel_specs())]
    if key in _PANEL_ROLE_KEYS:
        return find_text_channel(guild, C.CH_ROLES)
    return next((find_text_channel(guild, ch) for ch, name in specs if name == key), None)


def _panel_recovery_reference(panels, key):
    if key in _PANEL_ROLE_KEYS:
        values = panels.get("roles_multi") or []
        channels = panels.get("roles_multi_channels", [])
        if not isinstance(values, (list, tuple)) or not isinstance(channels, (list, tuple)):
            raise TypeError("سجل الرتب غير صالح | Invalid role panel record")
        index = _PANEL_ROLE_KEYS.index(key)
        message_id = values[index] if index < len(values) else None
        if not message_id:
            return None
        channel_id = channels[index] if index < len(channels) else None
        return (channel_id or None, message_id)
    entry = panels.get(key)
    if entry is not None and not isinstance(entry, dict):
        raise RuntimeError("سجل اللوحة غير صالح | Invalid panel record")
    return (entry.get("ch"), entry.get("msg")) if entry else None


def _panel_candidate_identity(message, key, signatures):
    """Marker and legacy identity are hints; conflicting strong identities are ambiguous."""
    marker = _panel_message_marker(message)
    other_strong = any(
        other_key != key and other_ids and _panel_history_identity_match(message, other_key, signatures)
        for other_key, (other_ids, _title) in signatures.items()
    )
    if other_strong:
        return "ambiguous"
    if marker == key:
        return "marker"
    if marker is None and signatures[key][0] and _panel_history_identity_match(message, key, signatures):
        return "legacy"
    return "ambiguous"


async def _scan_panel_candidates(guild, key):
    """Read-only bounded scan; incomplete or inaccessible history is explicitly reported."""
    signatures = _panel_audit_signatures(guild)
    if key not in signatures or key.startswith("sticky_"):
        raise ValueError("مفتاح لوحة غير مدعوم | Unsupported panel key")
    own_id = getattr(getattr(bot, "user", None), "id", None)
    if own_id is None:
        raise RuntimeError("هوية البوت غير متاحة | Bot identity unavailable")
    ids, title = signatures[key]
    results = []
    channels, failures, truncated = await _panel_scan_channels(guild)
    for channel in channels:
        try:
            seen = 0
            async for message in channel.history(limit=_PANEL_AUDIT_LIMIT + 1):
                seen += 1
                if seen > _PANEL_AUDIT_LIMIT:
                    truncated += 1
                    break
                if getattr(getattr(message, "author", None), "id", None) != own_id:
                    continue
                actual_ids = {str(child.custom_id)
                              for row in (getattr(message, "components", ()) or ())
                              for child in (getattr(row, "children", ()) or ())
                              if getattr(child, "custom_id", None)}
                titles = {C._BIDI_CLEAN_RX.sub("", str(getattr(em, "title", "") or "")).strip().casefold()
                          for em in (getattr(message, "embeds", ()) or ())}
                marker = _panel_message_marker(message)
                if not (marker == key or actual_ids & set(ids) or (title and title in titles)):
                    continue
                identity = _panel_candidate_identity(message, key, signatures)
                results.append((channel.id, message.id, identity))
        except (discord.HTTPException, OSError, AttributeError):
            failures += 1
    return results, failures, truncated


async def _panel_attempt_status(guild_id, key):
    try:
        return await asyncio.to_thread(panel_publish_store.get_attempt, C.DB_FILE, guild_id, key)
    except sqlite3.OperationalError as ex:
        if not _PANEL_NEW_PUBLICATION_ENABLED and str(ex) == "no such table: panel_publish_attempts":
            return None
        raise


async def _approve_panel_candidate(guild, key, channel_id, message_id, expected_reference,
                                   expected_attempt=None):
    """Revalidate everything after confirmation; only the stored reference is changed."""
    lock = _PANEL_UPSERT_LOCKS.setdefault(guild.id, asyncio.Lock())
    async with lock:
        default_channel = _panel_recovery_target(guild, key)
        target = _recorded_panel_channel(guild, default_channel, channel_id)
        if target is None:
            raise RuntimeError("قناة المرشح غير متاحة | Candidate channel unavailable")
        target = await _verify_active_panel_thread(guild, target)
        panels = get_cfg(guild.id).get("panels", {})
        if not isinstance(panels, dict) or _panel_recovery_reference(panels, key) != expected_reference:
            raise RuntimeError("السجل تغيّر؛ ابدأ المعاينة من جديد | Record changed; preview again")
        old_id = (expected_reference or (None, None))[1]
        old_channel_id = (expected_reference or (None, None))[0]
        if old_id:
            old_channel = _recorded_panel_channel(guild, default_channel, old_channel_id)
            if old_channel is None:
                raise RuntimeError("القناة القديمة غير متاحة | Old channel unavailable")
            try:
                old_message = await old_channel.fetch_message(int(old_id))
            except discord.NotFound:
                old_message = None
            if old_message is not None:
                raise RuntimeError("المرجع القديم موجود؛ لم نستبدله | Existing reference retained")
        candidates, failed, truncated = await _scan_panel_candidates(guild, key)
        if (failed or truncated or len(candidates) != 1
                or candidates[0][:2] != (channel_id, message_id)
                or candidates[0][2] not in ("marker", "legacy")):
            raise RuntimeError("الفحص غير مكتمل أو ملتبس؛ لم يُعتمد شيء | Incomplete or ambiguous scan")
        identity = candidates[0][2]
        target = await _verify_active_panel_thread(guild, target)
        message = await target.fetch_message(message_id)
        signatures = _panel_audit_signatures(guild)
        if (getattr(getattr(message, "author", None), "id", None) != getattr(getattr(bot, "user", None), "id", None)
                or _panel_candidate_identity(message, key, signatures) != identity):
            raise RuntimeError("المرشح تغيّر | Candidate changed")
        if expected_attempt is not None:
            if identity != "marker" or _panel_message_attempt_marker(message) != expected_attempt:
                raise RuntimeError("علامة المحاولة تغيّرت | Publication marker changed")
            await asyncio.to_thread(panel_publish_store.record_sent, C.DB_FILE, guild.id, key,
                                    channel_id, message_id, expected_reference, expected_attempt)
            return
        # When the optional ledger is provisioned, reference adoption and send reservations
        # share one transaction across processes; never hold it while contacting Discord.
        try:
            await asyncio.to_thread(panel_publish_store.adopt, C.DB_FILE, guild.id, key,
                                    channel_id, message_id, expected_reference)
            return
        except sqlite3.OperationalError as ex:
            if _PANEL_NEW_PUBLICATION_ENABLED or str(ex) != "no such table: panel_publish_attempts":
                raise
        # Fail-closed compatibility path: the ledger must still be absent inside
        # the same write transaction, and any legacy pending send blocks adoption.
        await asyncio.to_thread(panel_publish_store.adopt_without_ledger, C.DB_FILE, guild.id,
                                key, channel_id, message_id, expected_reference)



class PanelRecoveryConfirmView(_SafeView):
    def __init__(self, guild_id, user_id, key, channel_id, message_id, reference, attempt_marker=None):
        super().__init__(timeout=120)
        self.guild_id, self.user_id, self.key = guild_id, user_id, key
        self.channel_id, self.message_id, self.reference = channel_id, message_id, reference
        self.attempt_marker = attempt_marker
        self.used = False

    @discord.ui.button(label="اعتماد المرجع | Approve", style=discord.ButtonStyle.danger)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        if (not interaction.guild or interaction.guild.id != self.guild_id
                or interaction.user.id != self.user_id or not isinstance(interaction.user, discord.Member)
                or staff_level(interaction.user) < 4):
            return await interaction.response.send_message("❌ صلاحيتك مش كفاية | Not authorized.",
                                                           ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if self.used:
            return await interaction.response.send_message("⚠️ التأكيد استُخدم | Confirmation already used.",
                                                           ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        self.used = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await _approve_panel_candidate(interaction.guild, self.key, self.channel_id,
                                           self.message_id, self.reference, self.attempt_marker)
        except (RuntimeError, ValueError, TypeError, sqlite3.Error, discord.HTTPException, OSError):
            log.exception("Panel recovery failed")
            return await interaction.followup.send("❌ لم يُعتمد المرجع؛ أعد الفحص وراجع الالتباس | Not approved.",
                                                   ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        self.stop()
        return await interaction.followup.send("✅ تم تسجيل المرجع فقط؛ لم تُعدّل أو تُحذف رسالة | Reference saved only.",
                                               ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="panel_recover", description="🔎 معاينة مرشّح لوحة مفقودة واعتماده يدويًا")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.describe(key="مفتاح اللوحة مثل gate | Panel key")
@need_level(4)
async def panel_recover_cmd(interaction: discord.Interaction, key: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    try:
        default_channel = _panel_recovery_target(guild, key)
        cfg = get_cfg(guild.id)
        panels = cfg.get("panels", {})
        reference = _panel_recovery_reference(panels, key)
        legacy_pending = cfg.get("panel_publish_pending", {})
        attempt = await _panel_attempt_status(guild.id, key)
        candidates, failed, truncated = await _scan_panel_candidates(guild, key)
    except (ValueError, TypeError, RuntimeError, sqlite3.Error, discord.HTTPException, OSError):
        return await interaction.followup.send("❌ تعذّر الفحص أو المفتاح غير صالح | Preview failed.",
                                               ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    lines = [f"🔎 `{key}`: مرشّحات فقط، بدون تعديل | Read-only candidates",
             "علامة CB-PANEL قرينة وليست إثباتًا. المؤرشف للمعاينة فقط؛ الخاص يحتاج صلاحيات إضافية."]
    labels = {"marker": "علامة ثابتة", "legacy": "قديم بقرائن", "ambiguous": "ملتبس"}
    for ch_id, msg_id, identity in candidates[:15]:
        lines.append(f"• {labels[identity]}: https://discord.com/channels/{guild.id}/{ch_id}/{msg_id} — `{msg_id}`")
    if len(candidates) > 15:
        lines.append("⚠️ نتائج إضافية غير معروضة | More candidates omitted")
    lines.append(f"⚠️ فحوص تعذّرت: {failed}، حدود فحص تم بلوغها: {truncated}.")
    lines.append(f"حتى {_PANEL_AUDIT_LIMIT} رسالة و{_PANEL_ARCHIVE_LIMIT} مؤرشف لكل نوع؛ المرئي فقط، وقد تتغير النتائج.")
    view = None
    if len(candidates) == 1 and not failed and not truncated:
        ch_id, msg_id, identity = candidates[0]
        target = _recorded_panel_channel(guild, default_channel, ch_id)
        ledger_allows = attempt is None or (attempt[1] in ("recorded", "adopted")
                                            and attempt[0] == ch_id and attempt[2] == msg_id)
        legacy_allows = isinstance(legacy_pending, dict) and key not in legacy_pending
        if identity in ("marker", "legacy") and target is not None and ledger_allows and legacy_allows:
            view = PanelRecoveryConfirmView(guild.id, interaction.user.id, key, ch_id, msg_id, reference)
            lines.append("راجع الرابط قبل التأكيد؛ سنعيد التحقق ولن نعدّل الرسالة. | Review before approval.")
        elif (identity == "marker" and target is not None and legacy_allows and attempt
              and attempt[1] == "pending" and attempt[0] == ch_id and attempt[3]
              and not (reference and reference[1])):
            try:
                message = await target.fetch_message(msg_id)
                own_id = getattr(getattr(bot, "user", None), "id", None)
                marker_matches = (own_id is not None and getattr(getattr(message, "author", None), "id", None) == own_id
                                  and _panel_message_marker(message) == key
                                  and _panel_message_attempt_marker(message) == attempt[3])
            except (discord.HTTPException, OSError, ValueError, TypeError, AttributeError):
                marker_matches = False
            if marker_matches:
                view = PanelRecoveryConfirmView(guild.id, interaction.user.id, key, ch_id, msg_id,
                                                reference, attempt[3])
                lines.append("⚠️ نتيجة نشر معلّقة: راجع الرابط والنسخ أولًا؛ التأكيد يسجّل المرجع فقط "
                             "ولا يضمن عدم وجود نسخ أخرى | Review uncertain send before approval.")
    if view is None:
        lines.append("لا اعتماد عند الالتباس أو نقص الفحص أو وجود محاولة معلّقة | Approval unavailable.")
    await interaction.followup.send("\n".join(lines), ephemeral=True, view=view,
                                    allowed_mentions=discord.AllowedMentions.none())

@bot.tree.command(name="content_settings", description="⚙️ معاينة أو حفظ قناة العروض بدون تفعيل النشر")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.describe(action="عرض أو حفظ القناة مع بقاء النشر متوقفًا", channel="قناة نصية من نفس السيرفر",
                       source="مصدر المحتوى | Source")
@app_commands.choices(action=[
    app_commands.Choice(name="📋 عرض الإعداد", value="status"),
    app_commands.Choice(name="💾 حفظ قناة والنشر متوقف", value="set_channel"),
    app_commands.Choice(name="🧹 إزالة الوجهة دون نشر", value="clear_channel"),
])
@app_commands.choices(source=[
    app_commands.Choice(name="🎁 العروض | GamerPower", value="gamerpower"),
    app_commands.Choice(name="📰 أخبار CS2 | Steam", value="steamnews-cs2"),
])
@need_level(4)
async def content_settings_cmd(interaction: discord.Interaction, action: str = "status",
                               channel: discord.TextChannel | None = None, source: str = "gamerpower"):
    if interaction.guild is None:
        return await interaction.response.send_message(
            "❌ الأمر للسيرفرات فقط | Server only.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
    if action not in ("status", "set_channel", "clear_channel") or source not in ("gamerpower", "steamnews-cs2"):
        return await interaction.response.send_message(
            "❌ اختيار غير صالح | Invalid action.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
    if action == "set_channel" and (
            channel is None or getattr(getattr(channel, "guild", None), "id", None) != interaction.guild.id
            or interaction.guild.get_channel(channel.id) is not channel):
        return await interaction.response.send_message(
            "❌ اختر قناة نصية متاحة من السيرفر | Choose a visible local text channel.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
    if action == "set_channel" and not guild_content_settings.can_send_embeds(interaction.guild, channel):
        return await interaction.response.send_message(
            "❌ البوت محتاج عرض القناة وإرسال الرسائل والإيمبد | Missing channel permissions.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        if action in ("set_channel", "clear_channel"):
            await asyncio.to_thread(guild_content_settings.configure_disabled, C.DB_FILE,
                                    interaction.guild.id, source, channel.id if action == "set_channel" else None)
        channel_id, enabled = await asyncio.to_thread(
            guild_content_settings.read, C.DB_FILE, interaction.guild.id, source)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        log.exception("Content settings unavailable")
        return await interaction.followup.send(
            "❌ تعذّر تأكيد الإعداد؛ قد يكون الحفظ تم. أعد المعاينة | Save outcome may be unknown.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    destination = f"<#{channel_id}>" if channel_id else "غير محددة | Not set"
    # The legacy task is separately disabled; a database flag alone does not enable publication.
    note = "تحتاج مراجعة" if enabled else "متوقف"
    return await interaction.followup.send(
        f"⚙️ المصدر: {'GamerPower' if source == 'gamerpower' else 'Steam CS2'} | القناة: {destination}\n"
        f"النشر الجديد: {note}؛ هذا الإعداد لا يرسل أو ينشئ رسائل. | No publication performed.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="content_game", description="⚙️ تفضيل لعبة للسيرفر دون تشغيل النشر")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.describe(game="معرف ثابت مثل valorant أو cs2", action="عرض أو اختيار أو إلغاء اختيار اللعبة")
@app_commands.choices(action=[
    app_commands.Choice(name="📋 عرض | Status", value="status"),
    app_commands.Choice(name="✅ اختيار | Select", value="select"),
    app_commands.Choice(name="⏸️ إلغاء | Unselect", value="unselect"),
])
@need_level(4)
async def content_game_cmd(interaction: discord.Interaction, game: str, action: str = "status"):
    if action not in ("status", "select", "unselect") or game not in game_room_identity.known_ids():
        return await interaction.response.send_message(
            "❌ استخدم معرف لعبة معروف مثل valorant أو cs2 | Unknown game ID.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        if action != "status":
            await asyncio.to_thread(content_game_preferences.configure, C.DB_FILE,
                                    interaction.guild.id, game, action == "select")
        selected = await asyncio.to_thread(content_game_preferences.read, C.DB_FILE, interaction.guild.id, game)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        log.warning("Content game preferences unavailable")
        return await interaction.followup.send(
            "⚠️ تعذّر تأكيد الإعداد؛ قد يكون الحفظ تم. راجع السجل | Outcome uncertain.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    return await interaction.followup.send(
        f"🎮 `{game}`: {'مختارة' if selected else 'غير مختارة'}.\n"
        "التفضيل مسودة فقط ولا يفعّل جلبًا أو نشرًا | Draft preference; no publication.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="content_games", description="📋 عرض ألعاب المحتوى المختارة للسيرفر")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def content_games_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        games = await asyncio.to_thread(content_game_preferences.list_selected, C.DB_FILE, interaction.guild.id)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return await interaction.followup.send(
            "⚠️ تفضيلات الألعاب غير متاحة أو ملتبسة | Preferences unavailable.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    listing = ", ".join(f"`{game}`" for game in games) if games else "لا توجد ألعاب مختارة | None selected"
    return await interaction.followup.send(
        f"🎮 الألعاب المختارة: {listing}\nلا يُفعّل ذلك النشر | Publishing remains disabled.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="content_preview", description="🔎 فحص مبدئي للعروض بدون نشر أو تخزين")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def content_preview_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        payload = await safe_source_fetch.fetch_gamerpower()
        candidates, skipped = safe_source_fetch.summarize_candidates(payload)
    except (safe_source_fetch.SourceFetchError, aiohttp.ClientError, TimeoutError, OSError):
        log.warning("Content preview source unavailable or rejected")
        return await interaction.followup.send(
            "❌ تعذّر فحص المصدر بأمان؛ لم ننشر شيئًا | Source unavailable; nothing published.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    return await interaction.followup.send(
        f"🔎 مرشحات مبدئية: {candidates}، مستبعد أو غير كافٍ: {skipped}.\n"
        "المصدر لا يثبت السعر أو صلاحية العرض؛ لا نشر أو تخزين | Unverified; nothing published.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="news_preview", description="🔎 معاينة أخبار CS2 من Steam بدون نشر")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.describe(selected_only="افحص فقط لو لعبة CS2 مختارة للسيرفر")
@need_level(4)
async def news_preview_cmd(interaction: discord.Interaction, selected_only: bool = False):
    await interaction.response.defer(ephemeral=True, thinking=True)
    if selected_only:
        try:
            selected = await asyncio.to_thread(content_game_preferences.read, C.DB_FILE, interaction.guild.id, "cs2")
        except (sqlite3.Error, OSError, ValueError, TypeError):
            return await interaction.followup.send(
                "⚠️ تعذّر فحص التفضيل؛ لم نتصل بالمصدر | Preference unavailable; no fetch.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if not selected:
            return await interaction.followup.send(
                "⏸️ CS2 غير مختارة للسيرفر؛ لم نتصل بالمصدر | Not selected; no fetch.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    try:
        payload = await safe_source_fetch.fetch_steam_news()
        candidates, skipped = safe_source_fetch.summarize_steam_news(payload)
    except (safe_source_fetch.SourceFetchError, aiohttp.ClientError, TimeoutError, OSError, ValueError):
        log.warning("News preview source unavailable or rejected")
        return await interaction.followup.send(
            "❌ تعذّر فحص الأخبار بأمان؛ لم ننشر شيئًا | News unavailable; nothing published.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    return await interaction.followup.send(
        f"📰 أخبار CS2 — مرشحات مبدئية: {candidates}، مستبعدة: {skipped}.\n"
        "Steam يجمع مصادر متعددة؛ لم نتحقق من الخبر أو الرابط النهائي. لا نشر أو تخزين | Unverified preview.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="content_audit", description="🔎 معاينة سجل نشر المحتوى دون إعادة إرسال")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def content_audit_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        counts, truncated = await asyncio.to_thread(content_outbox.audit, C.DB_FILE, interaction.guild.id)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        log.warning("Content outbox audit unavailable")
        return await interaction.followup.send(
            "⚠️ سجل المحتوى غير متاح أو غير مجهز؛ لم نغيّر شيئًا | Outbox unavailable.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    return await interaction.followup.send(
        "📋 **معاينة سجل المحتوى فقط | Read-only outbox audit**\n"
        f"حجز معلّق: {counts['reserved']}، نتيجة مجهولة: {counts['unknown']}، "
        f"مراجع إرسال مسجلة: {counts['sent']}.\n"
        f"سجلات غير صالحة: {counts['invalid']}، مراجع رسائل مكررة: {counts['shared_message']}.\n"
        f"{'⚠️ العينة مقطوعة؛ الأعداد غير شاملة. ' if truncated else ''}"
        "لا نتحقق من Discord؛ المعلّق والمجهول يحتاجان مراجعة ولا يعنيان إعادة الإرسال.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def _prepare_new_panel(guild, key, channel, attempt_marker):
    if key in _PANEL_ROLE_KEYS:
        index = _PANEL_ROLE_KEYS.index(key)
        embed = roles_panel_embeds()[index]
        view = (NationPanelView(guild), GamesPanelView(guild), StreamerPanelView(guild))[index]
        return await _panel_sender(channel, embed, view, image_name="roles" if index == 0 else None,
                                   panel_key=key, attempt_marker=attempt_marker)
    specs = [(C.CH_TRAP, "trap_warn", C.trap_warning_embed, None, "warning"),
             *_get_static_panel_specs(),
             *((ch, name, factory, view, None) for ch, name, factory, view in _get_guide_panel_specs())]
    for _ch, name, factory, view, image in specs:
        if name == key:
            return await _panel_sender(channel, factory(), view() if view else None, image_name=image,
                                       panel_key=key, attempt_marker=attempt_marker)
    raise ValueError("مفتاح غير مدعوم | Unsupported key")


async def _publish_new_panel(guild, key):
    """Persist an unresolved intent before Discord; never retry an uncertain send automatically."""
    if not _PANEL_NEW_PUBLICATION_ENABLED:
        raise RuntimeError("النشر الجديد معطّل حتى اختبار التزامن | New panel publication disabled")
    lock = _PANEL_UPSERT_LOCKS.setdefault(guild.id, asyncio.Lock())
    async with lock:
        channel = _panel_recovery_target(guild, key)
        if channel is None:
            raise RuntimeError("القناة غير موجودة | Channel unavailable")
        cfg = get_cfg(guild.id)
        panels = cfg.get("panels", {})
        if not isinstance(panels, dict):
            raise TypeError("سجل اللوحات غير صالح | Invalid panel record")
        ref = _panel_recovery_reference(panels, key)
        if ref and ref[1]:
            raise RuntimeError("اللوحة مسجّلة؛ لا تنشر نسخة | Panel already tracked")
        pending = cfg.get("panel_publish_pending", {})
        if not isinstance(pending, dict) or key in pending:
            raise RuntimeError("محاولة نشر سابقة غير محسومة؛ راجعها يدويًا | Unresolved previous send")
        candidates, failed, truncated = await _scan_panel_candidates(guild, key)
        if candidates or failed or truncated:
            raise RuntimeError("الفحص غير مكتمل أو وجد مرشحًا؛ النشر متوقف | Candidate or incomplete scan")
        attempt_marker = secrets.token_hex(16)
        sender = await _prepare_new_panel(guild, key, channel, attempt_marker)
        # Reservation and final reference are transactional across processes; the
        # pending row survives crashes and no database lock is held across Discord.
        await asyncio.to_thread(panel_publish_store.reserve, C.DB_FILE, guild.id, key, channel.id, ref, attempt_marker)
        sent = await sender(None)
        if sent is None:
            raise RuntimeError("نتيجة الإرسال غير معروفة؛ راجعها قبل إعادة المحاولة | Send outcome unknown")
        await asyncio.to_thread(panel_publish_store.record_sent, C.DB_FILE, guild.id, key,
                                channel.id, sent.id, ref, attempt_marker)



class PanelPublishConfirmView(_SafeView):
    def __init__(self, guild_id, user_id, key):
        super().__init__(timeout=120)
        self.guild_id, self.user_id, self.key = guild_id, user_id, key
        self.used = False

    @discord.ui.button(label="نشر لوحة جديدة | Publish", style=discord.ButtonStyle.danger)
    async def publish(self, interaction: discord.Interaction, button: discord.ui.Button):
        if (not interaction.guild or interaction.guild.id != self.guild_id
                or interaction.user.id != self.user_id or not isinstance(interaction.user, discord.Member)
                or staff_level(interaction.user) < 4):
            return await interaction.response.send_message("❌ صلاحيتك مش كفاية | Not authorized.",
                                                           ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if self.used:
            return await interaction.response.send_message("⚠️ التأكيد استُخدم | Confirmation already used.",
                                                           ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        self.used = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await _publish_new_panel(interaction.guild, self.key)
        except (RuntimeError, ValueError, TypeError, sqlite3.Error, discord.HTTPException, OSError):
            log.exception("Panel publish failed or outcome uncertain")
            return await interaction.followup.send(
                "❌ لم يكتمل النشر أو نتيجته مجهولة؛ راجع السجل قبل أي إعادة | Review before retry.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        self.stop()
        return await interaction.followup.send("✅ نُشرت اللوحة وسُجّل مرجعها | Panel published and tracked.",
                                               ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="panel_publish", description="➕ نشر لوحة جديدة بعد معاينة وتأكيد منفصل")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.describe(key="مفتاح اللوحة مثل gate | Panel key")
@need_level(4)
async def panel_publish_cmd(interaction: discord.Interaction, key: str):
    if not _PANEL_NEW_PUBLICATION_ENABLED:
        return await interaction.response.send_message(
            "⚠️ نشر اللوحات الجديدة معطّل حتى اختبار الأمان | New panel publication disabled.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    try:
        channel = _panel_recovery_target(guild, key)
        cfg = get_cfg(guild.id)
        panels = cfg.get("panels", {})
        ref = _panel_recovery_reference(panels, key)
        pending = cfg.get("panel_publish_pending", {})
        attempt = await _panel_attempt_status(guild.id, key)
        candidates, failed, truncated = await _scan_panel_candidates(guild, key)
        eligible = (channel is not None and not (ref and ref[1])
                    and isinstance(pending, dict) and key not in pending and attempt is None
                    and not candidates and not failed and not truncated)
    except (ValueError, TypeError, RuntimeError, sqlite3.Error, discord.HTTPException, OSError):
        return await interaction.followup.send("❌ تعذّرت المعاينة | Preview failed.", ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())
    view = PanelPublishConfirmView(guild.id, interaction.user.id, key) if eligible else None
    text = (f"🔎 `{key}`: {len(candidates)} مرشح، {failed} قناة غير متاحة، {truncated} سجل مقطوع.\n"
            "الالفحص محدود والصلاحيات قد تحجب نتائج؛ الإرسال وSQLite ليسا معاملة واحدة.\n"
            + ("تأكيد منفصل ينشر لوحة جديدة؛ افحص القناة أولًا | Confirm new publication."
               if eligible else "النشر متوقف؛ راجع المرجع أو المرشحين والمحاولات السابقة | Publication blocked."))
    await interaction.followup.send(text, ephemeral=True, view=view,
                                    allowed_mentions=discord.AllowedMentions.none())

def preview_server_structure(guild):
    """Compare a limited set of setup resources with the guild cache, without I/O.

    This is not an authorization, permission, or repair plan. A missing cache
    entry is a candidate only and must never be used to auto-create resources.
    """
    categories = (C.CAT_GATEWAY, C.CAT_NEWS, C.CAT_GENERAL, C.CAT_GAMING, C.CAT_SHOP, C.CAT_OPS)
    specs = [
        (C.CAT_GATEWAY, "text", name) for name in
        (C.CH_RULES, C.CH_VERIFY, C.CH_WELCOME, C.CH_ROLES, C.CH_TRAP)
    ] + [(C.CAT_NEWS, "text", name) for name in (C.CH_ANNOUNCE, C.CH_LEVELUP)]
    specs += [(C.CAT_GENERAL, "text", name) for name in
              (C.CH_CHAT, C.CH_COMMANDS, C.CH_INVITES, C.CH_INTRO, C.CH_MEDIA,
               C.CH_SUGGESTIONS, C.CH_CLAN_CHAT)]
    specs += [(C.CAT_GAMING, "voice", name) for name in (C.CH_VOICE_MAIN, C.CH_AFK)]
    if not C.GAME_SECTIONS_SEPARATE:
        specs += [(C.CAT_GAMING, "text", name) for name in
                  (C.CH_GAME_PLAY, C.GAM_CHAT, C.GAM_NEWS, C.GAM_FREE_GAMES, C.GAM_CLIPS)]
        specs.append((C.CAT_GAMING, "voice", C.CH_GAME_JOIN))
    specs += [(C.CAT_SHOP, "text", name) for name in (C.CH_TICKETS, C.CH_SHOP)]
    specs += [(C.CAT_OPS, "text", name) for name in
              (C.CH_ADMIN, C.CH_ADMIN_ROOMS, C.CH_PUNISH_LOG, C.CH_SERVER_LOG)]
    specs.append((C.CAT_OPS, "voice", C.CH_ADMIN_VOICE))

    roles = list(guild.roles)
    cached_categories = list(guild.categories)
    channels = list(guild.channels)
    findings = []
    for name in [*(item[0] for item in C.STAFF_ROLE_DEFS),
                 *(item[0] for item in C.SPECIAL_ROLE_DEFS), *C.ALL_NATION_NAMES]:
        count = sum(role.name == name for role in roles)
        if count != 1:
            findings.append(("role", name, "missing" if count == 0 else "ambiguous"))
    for name in categories:
        count = sum(category.name == name for category in cached_categories)
        if count != 1:
            findings.append(("category", name, "missing" if count == 0 else "ambiguous"))
    for parent, kind, name in specs:
        parent_matches = [category for category in cached_categories if category.name == parent]
        # A duplicate name anywhere is ambiguous: do not suggest creation based on
        # a channel found in a wrong category, or on a partial cached view.
        matches = [channel for channel in channels if channel.name == name]
        if len(parent_matches) != 1 or len(matches) > 1:
            findings.append((kind, name, "ambiguous"))
        elif not matches:
            findings.append((kind, name, "missing"))
        else:
            channel = matches[0]
            expected = discord.TextChannel if kind == "text" else discord.VoiceChannel
            if (not isinstance(channel, expected)
                    or getattr(channel, "category_id", None) != parent_matches[0].id):
                findings.append((kind, name, "review"))
    return findings


def preview_gateway_permissions(guild):
    """Compare a few effective role permissions from cached channels only.

    This is deliberately not a complete security audit. It does not evaluate
    individual members, arbitrary role combinations, member overwrites, or live
    Discord state; an ambiguous name must not be selected for repair.
    """
    roles = [role for role in guild.roles if role.name == C.VERIFIED_ROLE]
    verified = roles[0] if len(roles) == 1 else None
    checks = [
        (C.CH_RULES, guild.default_role, {"view_channel": True, "send_messages": False}),
        (C.CH_VERIFY, guild.default_role, {"view_channel": True, "send_messages": False}),
        (C.CH_TRAP, guild.default_role, {"view_channel": False, "send_messages": False}),
        (C.CH_VERIFY, verified, {"view_channel": False}),
        (C.CH_TRAP, verified, {"view_channel": True, "send_messages": True}),
    ]
    findings = []
    for channel_name, role, expected in checks:
        matches = [channel for channel in guild.text_channels if channel.name == channel_name]
        role_label = "everyone" if role is guild.default_role else "verified"
        if role is None:
            findings.append((channel_name, "verified", "role_unavailable"))
        elif len(matches) != 1:
            findings.append((channel_name, role_label, "channel_unavailable"))
        else:
            try:
                permissions = matches[0].permissions_for(role)
                if any(getattr(permissions, key) != value for key, value in expected.items()):
                    findings.append((channel_name, role_label, "different"))
            except (AttributeError, TypeError, ValueError):
                findings.append((channel_name, role_label, "unavailable"))
    return findings


async def preview_upgrade_overview(guild):
    """Independent bounded checks; failures are reported, never treated as clean."""
    lines = ["📋 **ملخص الترقية | Upgrade overview — read only**"]
    try:
        findings = preview_server_structure(guild)
        lines.append(f"🏗️ الهيكل: {len(findings)} يحتاج مراجعة من الكاش | /update preview_structure")
    except (AttributeError, TypeError, ValueError):
        lines.append("⚠️ الهيكل: تعذّر الفحص | Unavailable")
    try:
        findings = preview_gateway_permissions(guild)
        lines.append(f"🔐 البوابة: {len(findings)} يحتاج مراجعة جزئية | /update preview_gateway")
    except (AttributeError, TypeError, ValueError):
        lines.append("⚠️ البوابة: تعذّر الفحص | Unavailable")
    try:
        panels = await preview_tracked_panels(guild)
        different = sum(state == "different" for _, state in panels)
        unchanged = sum(state == "unchanged" for _, state in panels)
        lines.append(f"🖼️ اللوحات المسجّلة: {different} مختلفة، {unchanged} مطابقة، "
                     f"{len(panels) - different - unchanged} تحتاج مراجعة | /update preview_panels")
    except (RuntimeError, ValueError, TypeError, sqlite3.Error, discord.HTTPException, OSError, AttributeError):
        lines.append("⚠️ اللوحات: تعذّر الفحص | Unavailable")
    try:
        groups, unresolved, truncated, shared = await asyncio.to_thread(
            game_room_identity.read_report, C.DB_FILE, guild.id, include_shared_channels=True)
        lines.append(f"🎮 الغرف بالسجل: {len(groups)} مجموعات مكررة، {len(unresolved)} غير مصنفة، "
                     f"{len(shared)} مراجع مشتركة{'؛ العينة مقطوعة' if truncated else ''} | /game_room_audit")
    except (sqlite3.Error, OSError, ValueError, TypeError):
        lines.append("⚠️ الغرف: تعذّر الفحص | Unavailable")
    try:
        creators, channels, truncated = await asyncio.to_thread(streamer_audit.snapshot, C.DB_FILE, guild.id)
        summary = streamer_audit.summarize(
            creators, channels, {c.id for c in guild.categories}, {c.id for c in guild.text_channels},
            set(C.PLATFORM_META), channel_parents={c.id: c.category_id for c in guild.text_channels})
        issues = sum(summary[key] for key in (
            "category_unavailable", "channel_unavailable", "invalid_platforms", "invalid_channels",
            "duplicate_channels", "orphan_rows", "shared_categories", "wrong_category",
            "missing_expected", "unexpected_active"))
        lines.append(f"📺 الصنّاع: {summary['creators']}، مؤشرات مراجعة: {issues}"
                     f"{'؛ العينة مقطوعة' if truncated else ''} | /streamer_audit")
    except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
        lines.append("⚠️ الصنّاع: تعذّر الفحص | Unavailable")
    try:
        counts, truncated = await asyncio.to_thread(game_room_reservations.audit_ledger, C.DB_FILE, guild.id)
        issues = sum(counts[key] for key in (
            "reserved", "unknown", "invalid_intents", "unresolved_rooms", "duplicate_games",
            "untracked_rooms", "stale_recorded", "unpaired_pending", "orphan_owner_locks",
            "invalid_owner_locks"))
        lines.append(f"📋 حجز الغرف: مؤشرات مراجعة {issues}"
                     f"{'؛ العينة مقطوعة' if truncated else ''} | /game_room_intents")
    except (sqlite3.Error, OSError, ValueError, TypeError):
        lines.append("⚠️ حجز الغرف: غير متاح أو غير مجهز | /game_room_intents")
    try:
        counts, truncated = await asyncio.to_thread(content_outbox.audit, C.DB_FILE, guild.id)
        issues = sum(counts[key] for key in ("reserved", "unknown", "invalid", "shared_message"))
        lines.append(f"📰 سجل المحتوى: مؤشرات مراجعة {issues}"
                     f"{'؛ العينة مقطوعة' if truncated else ''} | /content_audit")
    except (sqlite3.Error, OSError, ValueError, TypeError):
        lines.append("⚠️ سجل المحتوى: غير متاح أو غير مجهز | /content_audit")
    try:
        schema = await asyncio.to_thread(migration_readiness.inspect, C.DB_FILE)
        missing = sum(state == "missing" for _, state in schema)
        review = sum(state == "review" for _, state in schema)
        lines.append(f"🗃️ مخطط الترقية: {missing} غير موجود، {review} مختلف يحتاج مراجعة | /update preview_schema")
    except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
        lines.append("⚠️ مخطط الترقية: تعذّر الفحص | /update preview_schema")
    lines.append("لم نعدّل شيئًا. الكاش والفحص المحدود لا يثبتان حالة السيرفر أو شمول النتائج. "
                 "للتعديل المقيد للّوحات المسجّلة اختر /update panels_diff؛ "
                 "غير المسجّل يحتاج /panel_audit و/panel_recover. "
                 "الإصلاح الشامل والصلاحيات خيارات منفصلة وقد تغيّر موارد.")
    return "\n".join(lines)


@bot.tree.command(name="update",
                  description="📋 معاينة التحديثات أو اختيار نطاق إصلاح السيرفر")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.describe(scope="الافتراضي معاينة فقط؛ اختر نطاقًا آخر للتنفيذ")
@app_commands.choices(scope=[
    app_commands.Choice(name="🛠️ تنفيذ الإصلاح الشامل والترحيلات", value="pending"),
    app_commands.Choice(name="📋 معاينة حالة التحديثات فقط (الافتراضي)", value="status"),
    app_commands.Choice(name="🧭 ملخص الترقية الشامل للمعاينة", value="review_all"),
    app_commands.Choice(name="🔄 حالة التحديث التلقائي", value="updater_status"),
    app_commands.Choice(name="🔎 معاينة اللوحات المسجّلة دون تعديل", value="preview_panels"),
    app_commands.Choice(name="🏗️ معاينة مبدئية للهيكل دون تعديل", value="preview_structure"),
    app_commands.Choice(name="🔐 معاينة جزئية لصلاحيات البوابة", value="preview_gateway"),
    app_commands.Choice(name="🗃️ فحص مخطط الترحيلات دون تطبيق", value="preview_schema"),
    app_commands.Choice(name="🖼️ تحديث اللوحات المتغيّرة فقط (حسب البصمة)", value="panels_diff"),
    app_commands.Choice(name="🔒 فحص وتحصين الصلاحيات فقط", value="perms"),
    app_commands.Choice(name="🔁 إعادة تشغيل الإصلاح الشامل", value="full_repair"),
])
@need_level(4)
async def update_cmd(interaction: discord.Interaction, scope: str = "status"):
    if interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)

    if scope == "status":
        return await interaction.response.send_message(
            build_update_status_text(interaction.guild), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())

    await interaction.response.defer(ephemeral=True, thinking=True)

    if scope == "updater_status":
        saved_sha = await asyncio.to_thread(_read_saved_sha)
        saved = saved_sha[:7] if re.fullmatch(r"[0-9a-fA-F]{40}", saved_sha) else None
        if not _AUTO_UPDATER_ENABLED:
            state = "متوقف للحماية | Disabled for safety"
        elif not C.AUTO_UPDATE_TOKEN or not C.AUTO_UPDATE_REPO:
            state = "الإعداد غير مكتمل | Configuration missing"
        elif auto_update_task.is_running():
            state = "مهمة الفحص تعمل | Polling task running"
        else:
            state = "مهمة الفحص لا تعمل | Polling task stopped"
        version = f"`{saved}`" if saved else "غير معروف | Unknown"
        return await interaction.followup.send(
            "🔄 **حالة التحديث الذاتي | Self-update status**\n"
            f"الحالة: {state}.\n"
            f"آخر معرّف محفوظ: {version} (قد لا يطابق النسخة العاملة).\n"
            "الدمج على GitHub لا يثبت وصول التحديث للاستضافة؛ عند التوقف لن يظهر إشعار تحديث تلقائي. "
            "هذه معاينة فقط؛ لم نتصل بـGitHub أو نحدّث الملفات.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    if scope == "review_all":
        return await interaction.followup.send(
            await preview_upgrade_overview(interaction.guild), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())

    if scope == "preview_schema":
        try:
            schema = await asyncio.to_thread(migration_readiness.inspect, C.DB_FILE)
        except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
            log.warning("Migration schema preview unavailable")
            return await interaction.followup.send(
                "⚠️ تعذّر فحص المخطط؛ لم نطبّق ترحيلًا | Schema preview unavailable.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        labels = {"missing": "غير موجود", "matching": "مطابق للنص المقترح", "review": "مختلف؛ يحتاج مراجعة"}
        lines = ["🗃️ **معاينة المخطط فقط | Read-only schema preview**"]
        lines.extend(f"• `{name}`: {labels[state]}" for name, state in schema)
        lines.append("المطابقة النصية لا تفحص البيانات أو التكرار ولا تعني أمان الترحيل. "
                     "لم نغيّر شيئًا | Not migration approval.")
        return await interaction.followup.send("\n".join(lines), ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())

    if scope == "preview_gateway":
        try:
            findings = preview_gateway_permissions(interaction.guild)
        except (AttributeError, TypeError, ValueError):
            log.exception("Gateway permission preview failed")
            return await interaction.followup.send(
                "❌ تعذّرت معاينة البوابة | Gateway preview failed.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        labels = {"different": "تحتاج مراجعة", "role_unavailable": "رتبة غير متاحة أو مكررة",
                  "channel_unavailable": "قناة غير متاحة أو مكررة", "unavailable": "تعذّر الفحص"}
        lines = ["🔐 **معاينة جزئية من الكاش فقط | Partial gateway preview**",
                 f"حالات تحتاج مراجعة: {len(findings)}."]
        for name, role, status in findings:
            safe_name = discord.utils.escape_markdown(discord.utils.escape_mentions(name))[:75]
            lines.append(f"• {safe_name} / {role}: {labels[status]}")
        lines.append("فقط القوانين والتفعيل والمصيدة لرتبتي الجميع والموثّق؛ لا تشمل الأعضاء أو كل الرتب أو الصلاحيات. لم نعدّل شيئًا.")
        return await interaction.followup.send("\n".join(lines), ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())

    if scope == "preview_structure":
        try:
            findings = preview_server_structure(interaction.guild)
        except (AttributeError, TypeError, ValueError):
            log.exception("Server structure preview failed")
            return await interaction.followup.send(
                "❌ تعذّرت معاينة الهيكل | Structure preview failed.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        lines = ["🏗️ **معاينة مبدئية من الكاش فقط | Read-only structure preview**",
                 f"للمراجعة: {len(findings)} عنصر؛ لا يعني الغياب ضرورة الإنشاء."]
        labels = {"missing": "غير ظاهر", "ambiguous": "ملتبس", "review": "نوع أو قسم مختلف"}
        for kind, name, status in findings[:12]:
            safe = discord.utils.escape_markdown(discord.utils.escape_mentions(name))[:75]
            lines.append(f"• {kind}: {safe} — {labels[status]}")
        if len(findings) > 12:
            lines.append("⚠️ نتائج إضافية غير معروضة | More results omitted.")
        lines.append("لا تشمل المعاينة الصلاحيات والترتيب والستريمرز وSticky؛ الكاش قد يكون ناقصًا. لم يُعدّل شيء.")
        return await interaction.followup.send("\n".join(lines), ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())

    if scope == "preview_panels":
        try:
            results = await preview_tracked_panels(interaction.guild)
        except (RuntimeError, ValueError, TypeError, sqlite3.Error, discord.HTTPException, OSError):
            log.exception("Tracked panel preview failed")
            return await interaction.followup.send(
                "❌ تعذّرت المعاينة | Preview failed.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        labels = {"unchanged": "مطابقة | Unchanged", "different": "مختلفة | Different",
                  "untracked": "غير مسجّلة | Untracked", "channel_missing": "القناة غير موجودة",
                  "different_channel": "مسجّلة بقناة أخرى", "message_missing": "الرسالة مفقودة",
                  "not_bot": "ليست رسالة البوت", "unavailable": "تعذّر الفحص"}
        counts = {state: sum(result_state == state for _key, result_state in results) for state in labels}
        skipped = sum(counts[state] for state in ("untracked", "channel_missing", "different_channel",
                                                   "message_missing", "not_bot", "unavailable"))
        lines = ["🔎 **معاينة اللوحات والرتب — بدون تعديل | Read-only preview**",
                 (f"✏️ مختلفة قد تحتاج تعديلًا: {counts['different']} | مطابقة: {counts['unchanged']} | "
                  f"متخطّاة أو تحتاج مراجعة: {skipped}")]
        lines.extend(f"• `{key}`: {labels[state]}" for key, state in results)
        lines.append("⚠️ المرشّحات والالتباس يُفحصان لكل مفتاح عبر /panel_recover. "
                     "لا تشمل المعاينة Sticky أو الصلاحيات؛ ليست ضمانًا للتنفيذ أو الحذف.")
        return await interaction.followup.send(
            "\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    if scope in ("pending", "full_repair"):
        migrations_done, roles_created, setup_stats, errors = await run_full_setup_repair(
            interaction.guild,
        )
        status_line = (
            "⚠️ **اكتمل جزء من الإصلاح فقط؛ راجع الملاحظات ثم أعد `/update`.**"
            if errors else
            "✅ **اكتملت مطابقة موارد /setup والتحديثات المعلّقة بنجاح.**"
        )
        lines = [
            status_line,
            "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈",
            f"🔄 ترحيلات إصدار جديدة اكتملت: **{len(migrations_done)}**",
            f"🎭 رتب أُنشئت عند الحاجة: **{roles_created}**",
            f"📂 الأقسام الموجودة: **{setup_stats.get('categories', 0)}** • "
            f"💬 القنوات الموجودة: **{setup_stats.get('channels', 0)}**",
            f"📺 صنّاع تمت مزامنتهم: **{setup_stats.get('streamers_synced', 0)}** • "
            f"قنوات الصانع/المنصة النشطة: **{setup_stats.get('streamer_channels', 0)}**",
            f"🧹 قنوات المنصات العامة القديمة حُذفت: **{setup_stats.get('stream_channels_deleted', 0)}**",
            "ℹ️ حذف قنوات المنصات القديمة والتنظيف التلقائي للرسائل القديمة معطّل في هذا الإصدار.",
        ]
        if migrations_done:
            lines.append("\n**التحديثات المطبّقة:**")
            lines.extend(f"• `{uid}` — {title}" for uid, title, _detail in migrations_done[:8])
        if errors:
            lines.append("\n⚠️ **أخطاء/موارد تحتاج إعادة محاولة:**")
            lines.extend(f"• {error}" for error in errors[:8])
            lines.append("\n⏳ العناصر الفاشلة لا تُعتبر مكتملة؛ عالج السبب ثم أعد تشغيل `/update`.")
        else:
            lines.append("\n✅ لا توجد أخطاء مُبلّغ عنها في هذه الجولة.")
        return await interaction.followup.send(
            C.bidi_fix("\n".join(lines)),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    if scope == "panels_diff":
        st, errors = await run_panels_diff_update(interaction.guild)
        msg = C.bidi_fix(
            "🖼️ **اكتمل فحص اللوحات التفاضلي (حسب البصمة الحقيقية):**\n"
            "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
            f"✏️ لوحات تغيّر محتواها وتم تحديثها: **{st['changed']}**\n"
            f"🔒 لوحات ثابتة لم تُلمس (نفس التوقيت والمحتوى): **{st['unchanged']}**\n"
            f"⏭️ لوحات غير مسجّلة اتخطّت: **{st['untracked_skipped']}**\n"
            f"⚠️ ملاحظات وفشل فحص: **{len(errors)}** — لم تُحذف نسخ تلقائيًا."
        )
        if errors:
            msg += "\n" + C.bidi_fix("⚠️ ملاحظات (العدد الثابت قد لا يشمل رتبًا مع أخطاء):\n" + "\n".join(f"• {e}" for e in errors[:5]))
        return await interaction.followup.send(msg, ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())

    if scope == "perms":
        fixed_p, fp_errs = await run_fixperms(interaction.guild)
        msg = C.bidi_fix(
            "🔒 **تم فحص وتحصين صلاحيات السيرفر فقط (بدون لمس أي رسالة أو لوحة)!**\n"
            "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
            f"🛡️ صلاحيات وقنوات تم ضبطها: **{fixed_p}**"
        )
        if fp_errs:
            msg += "\n" + C.bidi_fix("⚠️ ملاحظات:\n" + "\n".join(f"• {e}" for e in fp_errs[:5]))
        return await interaction.followup.send(msg, ephemeral=True)



# ══════════════════════ التحديث الذاتي المباشر من GitHub (حتى لو Private) ══════════════════════
_RESTART_AFTER_CLOSE = False
_UPDATER_LOCK = asyncio.Lock()
_LAST_UPDATE_ETAG = None
_UPDATER_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   ".last_commit_sha")
_UPDATER_ALLOWED_FILES = {"main.py", "bot.py", "config.py", "features.py", "requirements.txt"}


def _git_blob_sha1(data: bytes) -> str:
    """يحسب SHA-1 بنفس صيغة Git blob لمقارنة الملفات المحلية مع GitHub بدون تحميل غير ضروري."""
    hdr = f"blob {len(data)}\0".encode("utf-8")
    return hashlib.sha1(hdr + data).hexdigest()


def _is_safe_update_path(rel_path: str) -> bool:
    """يسمح فقط بتحديث ملفات الكود والأصول ولا يمس أبدًا قاعدة البيانات أو .env."""
    if not rel_path or rel_path.startswith("/") or ".." in rel_path.split("/"):
        return False
    if rel_path in _UPDATER_ALLOWED_FILES:
        return True
    if rel_path.startswith("assets/") and not rel_path.endswith("/"):
        if rel_path.startswith("assets/discord_portal/"):
            return False
        return True
    return False


def _read_saved_sha() -> str:
    try:
        with open(_UPDATER_STATE_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def _write_saved_sha(sha: str):
    tmp = f"{_UPDATER_STATE_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(sha.strip() + "\n")
    os.replace(tmp, _UPDATER_STATE_FILE)


_UPDATER_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


async def _notify_updater_requirements():
    text = "⚠️ المتطلبات اتغيّرت، راجعها | Dependencies changed; review them."
    for owner_id in C.OWNER_IDS:
        try:
            owner = bot.get_user(owner_id) or await bot.fetch_user(owner_id)
            await owner.send(text, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, OSError):
            log.warning("Could not notify an owner about changed dependencies")


async def _notify_updater_rollback():
    alert_path = os.path.join(update_recovery._BASE_DIR, update_recovery._ALERT)
    alert = await asyncio.to_thread(update_recovery._load_json, alert_path)
    if not alert:
        return
    text = "⚠️ التحديث فشل ورجعنا النسخة السابقة | Update failed; previous version restored."
    success = True
    for guild in bot.guilds:
        channel = find_text_channel(guild, C.CH_SERVER_LOG)
        if channel is None:
            success = False
            continue
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, OSError):
            success = False
            log.warning("Could not send rollback server log")
    for owner_id in C.OWNER_IDS:
        try:
            owner = bot.get_user(owner_id) or await bot.fetch_user(owner_id)
            await owner.send(text, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, OSError):
            success = False
            log.warning("Could not notify an owner about rollback")
    if success and bot.guilds and C.OWNER_IDS:
        await asyncio.to_thread(os.unlink, alert_path)


async def _check_and_apply_github_update(force: bool = False) -> tuple[bool, str]:
    """يفحص مستودع GitHub (حتى لو Private باستخدام AUTO_UPDATE_TOKEN).
    يرجع (updated: bool, summary: str). يتحقق من صحة الكود قبل الكتابة ولا يلمس DB أبدًا."""
    global _LAST_UPDATE_ETAG
    if not _AUTO_UPDATER_ENABLED:
        return False, "التحديث الذاتي معطّل للمراجعة | Self-update disabled."
    if not C.AUTO_UPDATE_TOKEN or not C.AUTO_UPDATE_REPO:
        return False, "لم يتم ضبط AUTO_UPDATE_TOKEN."
    if _UPDATER_LOCK.locked():
        return False, "جاري فحص التحديث بالفعل..."

    async with _UPDATER_LOCK:
        headers = {
            "Authorization": f"Bearer {C.AUTO_UPDATE_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ClanOfBrothers-AutoUpdater",
        }
        if _LAST_UPDATE_ETAG and not force:
            headers["If-None-Match"] = _LAST_UPDATE_ETAG

        base_dir = _UPDATER_BASE_DIR
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=45)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                commit_url = (f"https://api.github.com/repos/{C.AUTO_UPDATE_REPO}"
                              f"/commits/{urllib.parse.quote(C.AUTO_UPDATE_TAG or C.AUTO_UPDATE_BRANCH, safe='')}")
                async with sess.get(commit_url, headers=headers) as resp:
                    if resp.status == 304:
                        return False, "لا يوجد تحديث جديد."
                    if resp.status != 200:
                        _LAST_UPDATE_ETAG = None
                        return False, f"خطأ GitHub API ({resp.status}) — تأكد من صحة AUTO_UPDATE_TOKEN."
                    if resp.headers.get("ETag"):
                        _LAST_UPDATE_ETAG = resp.headers["ETag"]
                    cdata = await resp.json()

                remote_sha = str(cdata.get("sha") or "").strip()
                if not remote_sha:
                    return False, "استجابة GitHub غير مكتملة."
                saved_sha = _read_saved_sha()
                if not force and saved_sha == remote_sha:
                    return False, f"البوت على أحدث نسخة بالفعل (`{remote_sha[:7]}`)."

                # جلب شجرة الملفات لمقارنة الـ blob sha1 وتحميل المتغيّر فقط
                tree_url = (f"https://api.github.com/repos/{C.AUTO_UPDATE_REPO}"
                            f"/git/trees/{remote_sha}?recursive=1")
                tree_headers = {k: v for k, v in headers.items() if k != "If-None-Match"}
                async with sess.get(tree_url, headers=tree_headers) as tresp:
                    if tresp.status != 200:
                        _LAST_UPDATE_ETAG = None
                        return False, f"تعذّر قراءة شجرة الملفات ({tresp.status})."
                    tdata = await tresp.json()

                if tdata.get("truncated"):
                    _LAST_UPDATE_ETAG = None
                    return False, "قائمة ملفات التحديث غير كاملة | Update tree is incomplete."
                tree = tdata.get("tree")
                if not isinstance(tree, list) or any(not isinstance(item, dict) for item in tree):
                    _LAST_UPDATE_ETAG = None
                    return False, "قائمة ملفات التحديث غير صالحة | Invalid update tree."
                # Never call an update complete if root Python modules would be
                # ignored. Newer versions import files outside the legacy list.
                omitted_modules = any(
                    item.get("type") == "blob" and isinstance(item.get("path"), str)
                    and "/" not in item["path"] and item["path"].endswith(".py")
                    and not _is_safe_update_path(item["path"])
                    for item in tree)
                if omitted_modules:
                    _LAST_UPDATE_ETAG = None
                    return False, "توجد ملفات كود خارج نطاق المُحدّث؛ لم نطبّق شيئًا | Incomplete updater coverage."
                to_download = []
                for item in tree:
                    if item.get("type") != "blob":
                        continue
                    rel = item.get("path", "")
                    if not _is_safe_update_path(rel):
                        continue
                    remote_blob_sha = item.get("sha", "")
                    local_path = os.path.join(base_dir, rel)
                    def _local_blob(p=local_path):
                        if not os.path.isfile(p):
                            return ""
                        try:
                            with open(p, "rb") as fh:
                                return _git_blob_sha1(fh.read())
                        except Exception:
                            return ""
                    local_sha = await asyncio.to_thread(_local_blob)
                    if local_sha != remote_blob_sha:
                        to_download.append((rel, item.get("url", ""), remote_blob_sha))

                if not to_download:
                    _write_saved_sha(remote_sha)
                    return False, f"كل الملفات مطابقة لأحدث نسخة (`{remote_sha[:7]}`)."

                # تحميل وفحص كل ملف قبل الكتابة بصيغة raw binary مباشرة (توفير 33% حجم وذاكرة بدون JSON/base64 bloat)
                raw_headers = dict(tree_headers)
                raw_headers["Accept"] = "application/vnd.github.raw+json"
                staged = {}
                for rel, blob_url, expected_blob in to_download:
                    async with sess.get(blob_url, headers=raw_headers) as bresp:
                        if bresp.status != 200:
                            _LAST_UPDATE_ETAG = None
                            return False, f"فشل تحميل `{rel}` ({bresp.status}) — تم إلغاء التحديث بأمان."
                        raw = await bresp.read()
                    if _git_blob_sha1(raw) != expected_blob:
                        _LAST_UPDATE_ETAG = None
                        return False, "تعذر التحقق من ملفات التحديث | Update verification failed."
                    if rel.endswith(".py"):
                        try:
                            await asyncio.to_thread(compile, raw.decode("utf-8"), rel, "exec")
                        except Exception as ex:
                            _LAST_UPDATE_ETAG = None
                            return False, f"ملف `{rel}` فيه خطأ برمجي ({ex}) — تم إلغاء التحديث."
                    staged[rel] = raw

                req_changed = "requirements.txt" in staged
                assets_changed = any(k.startswith("assets/") for k in staged)
                await asyncio.to_thread(update_recovery.prepare_update, base_dir, staged,
                                        C.DB_FILE, remote_sha)
                if assets_changed:
                    _IMG_ASSET_CACHE.clear()
                if req_changed:
                    await _notify_updater_requirements()

                commit_lines = (cdata.get("commit", {}).get("message") or "").splitlines()
                commit_msg = commit_lines[0][:80] if commit_lines else ""
                files_list = ", ".join(sorted(staged.keys())[:6])
                assets_hint = "\n💡 تم تحديث ملفات صور/أصول (`assets/`) — شغّل `/update` لو حابب تحدث اللوحات الثابتة داخل السيرفر." if assets_changed else ""
                return True, (f"تم التحديث إلى `{remote_sha[:7]}` ({files_list})"
                              + (f" — {commit_msg}" if commit_msg else "")
                              + assets_hint)
        except update_recovery.RecoveryRequired:
            _LAST_UPDATE_ETAG = None
            log.error("Update installation needs recovery; stopping the worker")
            asyncio.create_task(bot.close())
            return False, "⚠️ التحديث توقف للاستعادة | Update stopped for recovery."
        except Exception as ex:
            _LAST_UPDATE_ETAG = None
            return False, f"تعذّر الاتصال بـ GitHub: {ex}"


async def _trigger_clean_restart(summary: str):
    """يسجّل إشعار التحديث ثم يقفل البوت بنظافة ليعيد التشغيل بالنسخة الجديدة فورًا."""
    global _RESTART_AFTER_CLOSE
    print(f"🔄 [Auto-Updater] {summary} — جاري إعادة التشغيل...", flush=True)
    for g in bot.guilds:
        log_ch = find_text_channel(g, C.CH_SERVER_LOG)
        if log_ch:
            try:
                await log_ch.send(f"🔄 **تحديث تلقائي للبوت:** {summary}\n⏳ جاري إعادة التشغيل خلال ثوانٍ...",
                                  allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                pass
    _RESTART_AFTER_CLOSE = True
    await asyncio.sleep(1.5)
    await bot.close()


_LAST_UPDATER_ERR = ""


_GAMERPOWER_HOSTS = {"gamerpower.com"}
_STORE_HOSTS = {
    "store.steampowered.com": "Steam",
    "store.epicgames.com": "Epic Games Store",
    "www.epicgames.com": "Epic Games Store",
    "gog.com": "GOG",
    "www.gog.com": "GOG",
    "gaming.amazon.com": "Prime Gaming",
    "store.ubisoft.com": "Ubisoft Store",
    "www.humblebundle.com": "Humble Store",
    "store.humblebundle.com": "Humble Store",
    "itch.io": "itch.io",
    "www.itch.io": "itch.io",
    "shop.battle.net": "Battle.net",
    "www.xbox.com": "Xbox Store",
    "apps.microsoft.com": "Microsoft Store",
    "store.playstation.com": "PlayStation Store",
    "www.ea.com": "EA",
    "store.rockstargames.com": "Rockstar Store",
}


def _gamerpower_link(value: object) -> str | None:
    """يقبل روابط HTTPS التابعة لـGamerPower فقط كمصدر اكتشاف/تحويل."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urllib.parse.urlsplit(value.strip())
        host = (parsed.hostname or "").casefold().rstrip(".")
        if parsed.scheme.casefold() != "https" or parsed.username or parsed.password:
            return None
        if host not in _GAMERPOWER_HOSTS and not host.endswith(".gamerpower.com"):
            return None
        if parsed.port not in (None, 443):
            return None
        if not parsed.path or parsed.path.rstrip("/").casefold().endswith("/n-a"):
            return None
        return parsed.geturl()
    except (TypeError, ValueError):
        return None


def _storefront_link(value: object) -> str | None:
    """يقبل HTTPS لمتجر رسمي معروف، ويتحقق من مسار صفحة اللعبة للمتاجر ذات المسارات المعروفة."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urllib.parse.urlsplit(value.strip())
        host = (parsed.hostname or "").casefold().rstrip(".")
        if parsed.scheme.casefold() != "https" or parsed.username or parsed.password:
            return None
        if host not in _STORE_HOSTS or parsed.port not in (None, 443):
            return None
        path = parsed.path or ""
        if not path.strip("/"):
            return None
        if host == "store.steampowered.com" and not re.match(
            r"^/(?:agecheck/)?(?:app|sub|bundle)/[0-9]+(?:/|$)", path, flags=re.IGNORECASE
        ):
            return None
        if host in {"store.epicgames.com", "www.epicgames.com"} and not re.match(
            r"^/(?:store/)?(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:p|b)/[^/?#]+(?:/|$)",
            path,
            flags=re.IGNORECASE,
        ):
            return None
        if host in {"gog.com", "www.gog.com"} and not re.match(
            r"^/(?:[a-z]{2}/)?game/[^/?#]+(?:/|$)", path, flags=re.IGNORECASE
        ):
            return None
        return parsed.geturl()
    except (TypeError, ValueError):
        return None


def _storefront_name(url: str) -> str:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return "Official Store"
    return _STORE_HOSTS.get(host, "Official Store")


def _extract_storefront_link(raw: dict) -> str | None:
    """يستخرج رابط المتجر المباشر من الحقول أو تعليمات العرض، دون قبول رابط وسيط."""
    for key in ("store_url", "direct_url", "game_url", "url", "open_giveaway_url", "open_giveaway"):
        direct = _storefront_link(raw.get(key))
        if direct:
            return direct
    for key in ("instructions", "description"):
        text = str(raw.get(key, ""))
        for candidate in re.findall(r"https?://[^\s<>\"'`]+", text, flags=re.IGNORECASE):
            direct = _storefront_link(candidate.rstrip(".,;:!?)]}"))
            if direct:
                return direct
    return None


async def _resolve_gamerpower_store_url(session, value: object) -> str | None:
    """يتبع تحويلات GamerPower المحدودة ثم يرجع متجرًا رسميًا فقط؛ لا يتبع نطاقًا وسيطًا مجهولًا."""
    direct = _storefront_link(value)
    if direct:
        return direct
    current = _gamerpower_link(value)
    if current is None:
        return None
    try:
        for _, candidate in urllib.parse.parse_qsl(urllib.parse.urlsplit(current).query):
            direct = _storefront_link(candidate)
            if direct:
                return direct
    except ValueError:
        return None

    for _ in range(5):
        try:
            async with session.get(current, allow_redirects=False) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.headers.get("Location")
                    if not location:
                        return None
                    next_url = urllib.parse.urljoin(current, location)
                    direct = _storefront_link(next_url)
                    if direct:
                        return direct
                    next_gamerpower = _gamerpower_link(next_url)
                    if next_gamerpower:
                        current = next_gamerpower
                        continue
                    return None
                if response.status != 200:
                    return None
                body = (await response.text(errors="ignore"))[:200_000]
                candidates = re.findall(
                    r"""(?:href|url)\s*=\s*["']([^"']+)["']""",
                    body,
                    flags=re.IGNORECASE,
                )
                candidates.extend(
                    re.findall(r"""https?://[^\s<>'"`]+""", body, flags=re.IGNORECASE)
                )
                for candidate in candidates:
                    candidate = urllib.parse.urljoin(current, candidate.strip().rstrip(".,;:!?)]}"))
                    direct = _storefront_link(candidate)
                    if direct:
                        return direct
                return None
        except Exception as ex:
            log.debug("تعذر تحويل رابط GamerPower إلى صفحة متجر رسمية: %s", ex)
            return None
    return None


def _parse_gamerpower_date(value: object) -> float | None:
    if not isinstance(value, str) or value.strip().casefold() in {"", "n/a", "na", "none"}:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _normalize_gamerpower_offer(raw: object) -> dict | None:
    """يتحقق من عرض واحد ويطبّع روابطه وحقوله قبل تمريرها إلى Discord."""
    if not isinstance(raw, dict):
        return None
    try:
        offer_id = str(raw.get("id", "")).strip()
        if not re.fullmatch(r"[0-9]{1,32}", offer_id):
            return None
        raw_title = raw.get("title")
        if not isinstance(raw_title, str):
            return None
        title = re.sub(r"\s+", " ", raw_title.strip())
        if not title or str(raw.get("type", "")).strip().casefold() != "game":
            return None
        if str(raw.get("status", "active")).strip().casefold() != "active":
            return None

        source_url = _gamerpower_link(raw.get("gamerpower_url"))
        store_url = _extract_storefront_link(raw)
        if not source_url or not store_url:
            return None

        details_text = " ".join(
            str(raw.get(key, ""))
            for key in ("title", "description", "instructions")
        )
        non_claimable_pattern = (
            r"\bfree[- ]to[- ]play\b|\bfree\s+to\s+play\b|\btrial\b|\bdemo\b|"
            r"\bdownloadable\s+content\b|\bDLC\b|\badd[- ]on\b|"
            r"\bexpansion(?:\s+pack)?\b|"
            r"\bin[- ]game\s+(?:loot|items?|currency|content|cosmetics?|skins?)\b|"
            r"\b(?:free\s+)?(?:loot|cosmetic|skin|currency)\s+(?:drop|pack|bundle|items?)\b|"
            r"\bfree\s+(?:loot|cosmetics?|skins?|items?|currency)\b"
        )
        free_weekend = (
            re.search(r"\bfree\b", details_text, flags=re.IGNORECASE)
            and re.search(r"\bweekend\b", details_text, flags=re.IGNORECASE)
        )
        if free_weekend or re.search(
            non_claimable_pattern, details_text, flags=re.IGNORECASE
        ):
            return None

        end_ts = _parse_gamerpower_date(raw.get("end_date"))
        if end_ts is not None and end_ts <= time.time():
            return None
        image_url = _gamerpower_link(raw.get("image") or raw.get("thumbnail"))
        description = str(raw.get("description", "")).strip()
        # الروابط القابلة للنقر تقتصر على زرّي المطالبة والمصدر اللذين جرى التحقق منهما.
        description = re.sub(r"https?://\S+", "", description, flags=re.IGNORECASE)
        description = description.replace("@everyone", "@ everyone").replace("@here", "@ here")
        description = re.sub(r"\n{3,}", "\n\n", description)[:1400]
        platforms = re.sub(r"\s+", " ", str(raw.get("platforms", "")).strip())
        store_name = _storefront_name(store_url)
        if store_name.casefold() not in platforms.casefold():
            platforms = f"{platforms} • {store_name}" if platforms else store_name
        worth = str(raw.get("worth", "")).strip()
        if worth.casefold() in {"", "n/a", "na", "unknown"}:
            worth = ""
        return {
            "id": offer_id,
            "title": title[:256],
            "description": description[:1400],
            "platforms": platforms[:300],
            "store_name": store_name,
            "store_url": store_url,
            "worth": worth[:100],
            "image_url": image_url,
            "source_url": source_url,
            "published_ts": _parse_gamerpower_date(raw.get("published_date")),
            "end_ts": end_ts,
        }
    except (TypeError, ValueError, AttributeError):
        return None


async def _fetch_free_game_offers() -> list[dict]:
    """يستخدم GamerPower للاكتشاف فقط، ثم يحل روابط المتاجر الرسمية ويرفض غير القابل للتحقق."""
    timeout = aiohttp.ClientTimeout(total=25)
    headers = {
        "Accept": "application/json",
        "User-Agent": "ClanOfBrothers-FreeGames/1.0 (+https://www.gamerpower.com)",
    }
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(
            C.FREE_GAMES_API_URL,
            params={"type": "game", "sort-by": "date"},
        ) as response:
            if response.status == 201:  # بحسب توثيق GamerPower: لا توجد عروض نشطة حاليًا.
                return []
            if response.status != 200:
                body = (await response.text())[:300]
                raise RuntimeError(f"GamerPower returned HTTP {response.status}: {body}")
            payload = await response.json(content_type=None)
    if payload is None:
        return []
    if not isinstance(payload, list):
        raise RuntimeError("GamerPower API returned a non-list response")

    resolve_candidates = []
    for index, raw in enumerate(payload):
        if (
            isinstance(raw, dict)
            and str(raw.get("type", "")).casefold() == "game"
            and not _extract_storefront_link(raw)
        ):
            resolve_candidates.append((index, raw))
    resolve_candidates.sort(
        key=lambda item: _parse_gamerpower_date(item[1].get("published_date")) or 0,
        reverse=True,
    )
    resolve_limit = 25
    resolve_indices = {index for index, _ in resolve_candidates[:resolve_limit]}
    if len(resolve_candidates) > resolve_limit:
        log.info(
            "[Free Games] resolving direct storefront links for the %d newest of %d offers",
            resolve_limit,
            len(resolve_candidates),
        )

    semaphore = asyncio.Semaphore(5)

    async def _enrich_with_store_url(index, raw, resolver_session):
        if (
            not isinstance(raw, dict)
            or str(raw.get("type", "")).casefold() != "game"
            or _extract_storefront_link(raw)
            or index not in resolve_indices
        ):
            return raw
        open_url = raw.get("open_giveaway_url") or raw.get("open_giveaway")
        async with semaphore:
            store_url = await _resolve_gamerpower_store_url(resolver_session, open_url)
        if store_url:
            enriched = dict(raw)
            enriched["store_url"] = store_url
            return enriched
        return raw

    resolver_timeout = aiohttp.ClientTimeout(total=12)
    async with aiohttp.ClientSession(timeout=resolver_timeout, headers=headers) as resolver_session:
        return await asyncio.gather(
            *(
                _enrich_with_store_url(index, raw, resolver_session)
                for index, raw in enumerate(payload)
            )
        )


def _free_game_embed(offer: dict) -> discord.Embed:
    """إعلان ثنائي اللغة، صورة كبيرة، معلومات انتهاء مختصرة، وإسناد واضح للمصدر."""
    summary = offer.get("description") or "افتح صفحة المطالبة لمعرفة التفاصيل."
    description = (
        "🎁 **لعبة مجانية لفترة محدودة** — استخدم زر المطالبة بالأسفل.\n"
        "🎁 **Free game for a limited time** — use the Claim button below.\n\n"
        f"{summary}"
    )
    embed = discord.Embed(
        title=f"🎮 {offer['title']}"[:256],
        description=description[:4096],
        color=0x35C98A,
        timestamp=datetime.fromtimestamp(offer["published_ts"], timezone.utc)
        if offer.get("published_ts") else discord.utils.utcnow(),
    )
    embed.add_field(
        name="🕹️ المنصات | PLATFORMS",
        value=offer.get("platforms") or "PC",
        inline=True,
    )
    if offer.get("worth"):
        embed.add_field(name="💎 القيمة | VALUE", value=offer["worth"], inline=True)
    if offer.get("end_ts"):
        end_ts = int(offer["end_ts"])
        embed.add_field(
            name="⏳ ينتهي | ENDS",
            value=f"<t:{end_ts}:F> • <t:{end_ts}:R>",
            inline=False,
        )
    if offer.get("image_url"):
        embed.set_image(url=offer["image_url"])
    embed.set_footer(
        text=f"Powered by GamerPower • GP#{offer['id']} • {C.SERVER_NAME_PLAIN}"
    )
    return C.bidi_fix_embed(embed)


def _free_game_view(offer: dict) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(
        label=f"🎁 المطالبة عبر {offer.get('store_name', 'المتجر')} | Claim",
        style=discord.ButtonStyle.link,
        url=offer["store_url"],
    ))
    view.add_item(discord.ui.Button(
        label="🔎 المصدر | GamerPower",
        style=discord.ButtonStyle.link,
        url=offer["source_url"],
    ))
    _format_outgoing_view(view)
    return view


async def _find_posted_free_game(channel, offer_id: str):
    """استعادة حالة إرسال معلّقة بعد انقطاع بين Discord وحفظ SQLite، دون إعادة الإعلان."""
    own_id = getattr(getattr(bot, "user", None), "id", None)
    if own_id is None:
        return None
    marker_pattern = re.compile(rf"(?<![A-Za-z0-9])GP#{re.escape(offer_id)}(?![0-9])")
    async for message in channel.history(limit=100):
        if getattr(getattr(message, "author", None), "id", None) != own_id:
            continue
        for embed in getattr(message, "embeds", ()):
            footer = getattr(getattr(embed, "footer", None), "text", "") or ""
            if marker_pattern.search(footer):
                return message
    return None


async def _process_free_game_offers(guild: discord.Guild, channel, raw_offers: list) -> dict:
    """Legacy publisher; disabled until uncertain sends can be reconciled safely."""
    if not _LEGACY_FREE_GAME_PUBLISH_ENABLED:
        raise RuntimeError("نشر العروض القديم معطّل للمراجعة | Legacy offer publisher disabled")
    if not isinstance(raw_offers, list):
        raise ValueError("قائمة عروض GamerPower ليست قائمة")
    offers = []
    seen_ids = set()
    for raw in raw_offers:
        offer = _normalize_gamerpower_offer(raw)
        if offer is not None and offer["id"] not in seen_ids:
            offers.append(offer)
            seen_ids.add(offer["id"])
    offers.sort(key=lambda item: item.get("published_ts") or 0, reverse=True)
    result = {
        "baseline": 0,
        "posted": 0,
        "recovered": 0,
        "skipped": max(0, len(raw_offers) - len(offers)),
        "errors": [],
    }
    if raw_offers and not offers:
        # لا نثبت baseline على رد لا يحتوي أي رابط متجر رسمي؛ يمكن إعادة فحصه لاحقًا.
        return result

    initialized = _db.execute(
        "SELECT 1 FROM free_game_sync_state WHERE guild_id=?", (guild.id,)
    ).fetchone()
    max_posts = max(1, int(C.FREE_GAMES_MAX_POSTS_PER_PASS))
    if initialized is None:
        # أظهر حتى 3 من أحدث العروض الحالية عند أول تشغيل؛ سجّل الباقي بصمت حتى لا يُغرق الروم.
        now = time.time()
        initial_live = {offer["id"] for offer in offers[:max_posts]}
        _db.execute(
            "INSERT OR IGNORE INTO free_game_sync_state(guild_id, initial_scan_at) VALUES(?,?)",
            (guild.id, now),
        )
        _db.executemany(
            "INSERT OR IGNORE INTO free_game_posts(guild_id, offer_id, state, first_seen_at) "
            "VALUES(?, ?, ?, ?)",
            ((guild.id, offer["id"], "pending" if offer["id"] in initial_live else "baseline", now)
             for offer in offers),
        )
        _db.commit()
        result["baseline"] = max(0, len(offers) - len(initial_live))
    for offer in offers:
        row = _db.execute(
            "SELECT state FROM free_game_posts WHERE guild_id=? AND offer_id=?",
            (guild.id, offer["id"]),
        ).fetchone()
        if row is None:
            now = time.time()
            _db.execute(
                "INSERT OR IGNORE INTO free_game_posts(guild_id, offer_id, state, first_seen_at) "
                "VALUES(?, ?, 'pending', ?)",
                (guild.id, offer["id"], now),
            )
            _db.commit()
            state = "pending"
        else:
            state = row[0]
        if state in {"baseline", "posted"}:
            continue
        if state != "pending":
            result["errors"].append(f"حالة غير معروفة للعرض {offer['id']}: {state}")
            continue

        try:
            existing = await _find_posted_free_game(channel, offer["id"])
        except Exception as ex:
            result["errors"].append(f"تعذر فحص التكرار للعرض {offer['id']}: {ex}")
            continue
        if existing is not None:
            _db.execute(
                "UPDATE free_game_posts SET state='posted', message_id=?, posted_at=? "
                "WHERE guild_id=? AND offer_id=?",
                (existing.id, time.time(), guild.id, offer["id"]),
            )
            _db.commit()
            result["recovered"] += 1
            continue
        if result["posted"] >= max_posts:
            continue

        try:
            message = await channel.send(
                embed=_free_game_embed(offer),
                view=_free_game_view(offer),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            _db.execute(
                "UPDATE free_game_posts SET state='posted', message_id=?, posted_at=? "
                "WHERE guild_id=? AND offer_id=?",
                (message.id, time.time(), guild.id, offer["id"]),
            )
            _db.commit()
            result["posted"] += 1
        except Exception as ex:
            # يبقى السجل pending، وتتم المحاولة مجددًا في الدورة التالية؛ لا نسجّل نجاحًا وهميًا.
            result["errors"].append(f"تعذر نشر العرض {offer['id']} ({offer['title']}): {ex}")
    return result


@tasks.loop(seconds=C.FREE_GAMES_POLL_INTERVAL)
async def free_games_task():
    if not _LEGACY_FREE_GAME_PUBLISH_ENABLED:
        return
    try:
        offers = await _fetch_free_game_offers()
    except Exception as ex:
        log.warning("[Free Games] تعذر جلب عروض GamerPower؛ سيُعاد الفحص لاحقًا: %s", ex)
        return
    for guild in list(bot.guilds):
        channel = find_text_channel(guild, C.GAM_FREE_GAMES)
        if channel is None:
            continue
        try:
            result = await _process_free_game_offers(guild, channel, offers)
            if result["baseline"]:
                log.info("[Free Games] established initial baseline for guild %s (%d active games)",
                         guild.id, result["baseline"])
            if result["posted"] or result["recovered"]:
                log.info("[Free Games] guild %s: posted=%d recovered=%d",
                         guild.id, result["posted"], result["recovered"])
            if result["skipped"]:
                log.warning("[Free Games] guild %s: ignored %d unverified/malformed offers",
                            guild.id, result["skipped"])
            for err in result["errors"]:
                log.warning("[Free Games] guild %s: %s", guild.id, err)
        except Exception as ex:
            log.exception("[Free Games] failed while processing guild %s: %s", guild.id, ex)


@free_games_task.before_loop
async def _wait_free_games_task():
    await bot.wait_until_ready()
    await asyncio.sleep(10)


@tasks.loop(seconds=C.AUTO_UPDATE_INTERVAL)
async def auto_update_task():
    global _LAST_UPDATER_ERR
    try:
        updated, summary = await _check_and_apply_github_update(force=False)
        if updated:
            _LAST_UPDATER_ERR = ""
            await _trigger_clean_restart(summary)
        elif summary and not summary.startswith(("لا يوجد تحديث جديد", "البوت على أحدث نسخة", "كل الملفات مطابقة", "جاري فحص")):
            if summary != _LAST_UPDATER_ERR:
                _LAST_UPDATER_ERR = summary
                print(f"⚠️ [Auto-Updater] {summary}", flush=True)
        else:
            _LAST_UPDATER_ERR = ""
    except Exception as ex:
        print(f"[auto-updater] {ex}", flush=True)


@auto_update_task.before_loop
async def _wait_auto_update():
    await bot.wait_until_ready()
    await asyncio.sleep(15)


@bot.tree.command(name="selfupdate",
                  description="فحص وتحديث البوت تلقائيًا من مستودع GitHub فورًا (للمالك فقط)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@need_level(5)
async def selfupdate_cmd(interaction: discord.Interaction):
    if not _AUTO_UPDATER_ENABLED:
        return await interaction.response.send_message(
            "⚠️ التحديث الذاتي معطّل للمراجعة | Self-update disabled.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
    if not C.AUTO_UPDATE_TOKEN:
        return await interaction.response.send_message(
            "⚠️ حط التوكن في متغير **`AUTO_UPDATE_TOKEN`** في لوحة الاستضافة عشان يشتغل التحديث التلقائي.",
            ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    updated, summary = await _check_and_apply_github_update(force=True)
    if updated:
        await interaction.followup.send(f"✅ **{summary}**\n🔄 جاري إعادة تشغيل البوت الآن...", ephemeral=True)
        asyncio.create_task(_trigger_clean_restart(summary))
    else:
        await interaction.followup.send(f"ℹ️ {summary}", ephemeral=True)


@bot.tree.command(name="testwelcome",
                  description="معاينة بطاقة الترحيب السينمائية بكل ثيماتها (للإدارة)")
@app_commands.describe(
    member="اختار عضو لمعاينة بطاقته (اختياري — الافتراضي أنت)",
    style="اختار ثيم البطاقة للمعاينة (عادي / دعوة المؤسس / دعوة ستريمر / عضو عائد)",
)
@app_commands.choices(style=[
    app_commands.Choice(name="🔥 عادي | Normal", value="normal"),
    app_commands.Choice(name="👑 دعوة المؤسس VIP | Founder Invite", value="founder"),
    app_commands.Choice(name="🎬 دعوة ستريمر VIP | Streamer Invite", value="streamer"),
    app_commands.Choice(name="🔄 عضو عائد | Welcome Back", value="returning"),
])
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def testwelcome_cmd(interaction: discord.Interaction,
                          member: discord.Member | None = None,
                          style: app_commands.Choice[str] | None = None):
    if not isinstance(interaction.user, discord.Member) or interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    target = member or interaction.user
    st_val = style.value if style else "normal"
    theme = st_val if st_val in ("normal", "founder", "streamer") else "normal"
    returning = (st_val == "returning")
    inv_nm = interaction.user.display_name if st_val in ("founder", "streamer") else None
    await interaction.response.defer(ephemeral=True, thinking=True)
    wbuf = await make_welcome_card(
        target, inviter_name=inv_nm, returning=returning, theme=theme)
    if wbuf is None:
        return await interaction.followup.send("❌ قالب `welcome_card_bg.png` غير موجود في `assets/`.", ephemeral=True)
    e = discord.Embed(
        title="🎉 معاينة بطاقة الترحيب | Welcome Card Preview",
        description=f"كده بالظبط هيظهر الترحيب للعضو {target.mention} (ثيم: **{st_val}**) في **{C.SERVER_NAME}**!",
        color=0xFFD700 if theme == "founder" else (0xA855F7 if theme == "streamer" else 0xFF8C2A))
    e.set_image(url="attachment://welcome_card.png")
    await interaction.followup.send(
        embed=e,
        file=discord.File(wbuf, "welcome_card.png"),
        view=WelcomeGreetView(guild=interaction.guild, greet_count=0),
        ephemeral=True)


@bot.tree.command(name="mvp",
                  description="معاينة أو نشر بطاقة نجم الأسبوع/الشهر بهدوء بدون منشن جماعي (للإدارة)")
@app_commands.describe(
    period="اختار الفترة (أسبوعي / شهري)",
    publish="نشر فوري في روم الإعلانات بدون منشن؟ (الافتراضي: معاينة لك فقط)",
)
@app_commands.choices(period=[
    app_commands.Choice(name="⭐ نجم الأسبوع | Weekly MVP", value="weekly"),
    app_commands.Choice(name="♛ نجم الشهر | Monthly MVP", value="monthly"),
])
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def mvp_cmd(interaction: discord.Interaction,
                  period: app_commands.Choice[str] | None = None,
                  publish: bool = False):
    if interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    pkind = period.value if period else "weekly"
    now = C.now_cairo()
    if pkind == "weekly":
        pkey = now.strftime("%G-W%V")
        plabel = f"Week {now.isocalendar().week} • {now.year}"
    else:
        pkey = now.strftime("%Y-%m")
        plabel = now.strftime("%B %Y")
    res = await _build_mvp_payload(interaction.guild, pkind, pkey, plabel)
    if res is None:
        return await interaction.followup.send("ℹ️ لا توجد نقاط XP مسجلة لهذه الفترة بعد.", ephemeral=True)
    emb, card, winner = res
    if publish:
        target_ch = find_text_channel(interaction.guild, C.CH_ANNOUNCE) or find_text_channel(interaction.guild, C.CH_LEVELUP)
        if target_ch is None:
            return await interaction.followup.send("❌ روم الإعلانات غير موجود.", ephemeral=True)
        await target_ch.send(
            embed=emb, file=discord.File(card, "mvp_card.png"),
            allowed_mentions=discord.AllowedMentions.none())
        push_presence_alert(
            "mvp",
            f"🏆 {'نجم الشهر' if pkind == 'monthly' else 'نجم الأسبوع'}: {winner.display_name[:24]}",
            ttl_seconds=3 * 3600,
        )
        # I3: منح مكافأة MVP التلقائية عند النشر الحقيقي (لا عند المعاينة)
        reward_note = ""
        try:
            rtxt = F.grant_mvp_reward(interaction.guild.id, winner.id, pkind)
            reward_note = f"\n🎁 تم منح **{winner.display_name}** مكافأة: {rtxt}"
        except Exception:
            pass
        return await interaction.followup.send(
            f"✅ تم نشر بطاقة **{'نجم الشهر' if pkind == 'monthly' else 'نجم الأسبوع'}** بهدوء (بدون منشن) في {target_ch.mention}!{reward_note}",
            ephemeral=True)
    await interaction.followup.send(
        embed=emb, file=discord.File(card, "mvp_card.png"), ephemeral=True)


def _read_rss_mb() -> float:
    """يقرأ استهلاك الذاكرة الفعلي (RSS بالميجابايت) على Linux/Bothosting بدون أي مكتبات إضافية."""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.startswith("VmRSS:"):
                    kb = int(ln.split()[1])
                    return kb / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    # ru_maxrss is a historical peak, not current RSS; never label it as current.
    return 0.0


@bot.tree.command(name="health", description="فحص صحة البوت والاستضافة (RAM / المهام / DB / التحديث) — للإدارة العليا")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def health_cmd(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)

    def _collect_fs_stats():
        rss_mb = _read_rss_mb()
        db_bytes = os.path.getsize(C.DB_FILE) if os.path.isfile(C.DB_FILE) else 0
        sha = _read_saved_sha()
        group_used, group_limit = runtime_health.cgroup_memory()
        return rss_mb, db_bytes, sha, group_used, group_limit

    rss_mb, db_bytes, sha, group_used, group_limit = await asyncio.to_thread(_collect_fs_stats)
    up_sec = int(max(0, time.time() - _BOT_STARTED_AT))
    d, rem = divmod(up_sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    uptime_txt = f"{d}d {h}h {m}m" if d else (f"{h}h {m}m {s}s" if h else f"{m}m {s}s")

    n_tables = _db.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    ping_ms = round(bot.latency * 1000)

    all_tasks = [
        ("Lockdown", lockdown_watchdog),
        ("TempVoice", temp_voice_cleanup),
        ("SmartRooms", smart_room_cleanup),
        ("GameRooms", game_room_cleanup),
        ("VoiceXP", voice_xp_task),
        ("AutoUpdate", auto_update_task),
        ("Streams", stream_watch_task),
        ("Stats", stats_task),
        ("AutoSlow", auto_slow_task),
        ("Backup", daily_backup),
        ("MVP", mvp_spotlight_task),
        ("Janitor", memory_janitor_task),
        ("Presence", presence_rotator_task),
        ("Sessions", F.session_scheduler_task),
    ]
    disabled = set()
    if not _AUTO_UPDATER_ENABLED or not C.AUTO_UPDATE_TOKEN or not C.AUTO_UPDATE_REPO:
        disabled.add("AutoUpdate")
    if not _LEGACY_PLAINTEXT_BACKUP_ENABLED:
        disabled.add("Backup")
    if not _AUTO_ROOM_CLEANUP_ENABLED:
        disabled.update(("TempVoice", "SmartRooms", "GameRooms"))
    states = [(name, task.is_running()) for name, task in all_tasks]
    running_cnt = sum(running for _, running in states)
    task_lines = [f"{'🟢' if running else '🟡' if name in disabled else '🔴'} `{name}`"
                  for name, running in states]
    unexpected_stops = any(not running and name not in disabled for name, running in states)
    rss_text = f"{rss_mb:.1f} MiB" if rss_mb > 0 else "غير متاح | Unavailable"
    if group_used is None:
        group_text = "غير متاح | Unavailable"
    elif group_limit is None:
        group_text = f"{group_used / 1048576:.1f} MiB؛ الحد غير معروف | Limit unknown"
    else:
        percent = min(999, round(100 * group_used / group_limit))
        group_text = f"{group_used / 1048576:.1f} / {group_limit / 1048576:.1f} MiB ({percent}%)"
    color = 0xF1C40F if (unexpected_stops or group_used is None or group_limit is None
                          or group_used >= group_limit * 0.8) else 0x2ECC71

    e = discord.Embed(
        title="🩺 لوحة صحة البوت والاستضافة ｜ Bot Health",
        color=color, timestamp=discord.utils.utcnow())
    e.add_field(
        name="💾 الذاكرة | Memory",
        value=f"عملية البوت | Bot process RSS: **{rss_text}**\n"
              f"مجموعة النظام | cgroup: **{group_text}**\n"
              f"🖼️ Assets Cache: `{len(_IMG_ASSET_CACHE)}`\n"
              "قراءات تقريبية وقد لا تشمل كل الاستضافة | Best effort.",
        inline=True)
    e.add_field(
        name="⏱️ التشغيل | Uptime & Ping",
        value=f"🕒 **`{uptime_txt}`**\n📡 Ping: **`{ping_ms} ms`**",
        inline=True)
    e.add_field(
        name="🗄️ قاعدة البيانات | SQLite",
        value=f"📦 **`{db_bytes / 1024:.1f} KB`** (WAL)\n📊 الجداول: **`{n_tables}`**",
        inline=True)
    e.add_field(
        name=f"⚙️ المهام المجدولة ({running_cnt}/{len(all_tasks)})",
        value=" • ".join(task_lines),
        inline=False)
    upd_state = ("معطّل للمراجعة | Disabled for review" if not _AUTO_UPDATER_ENABLED else
                 f"`{sha[:7]}` (مفعّل 🔄)" if (C.AUTO_UPDATE_TOKEN and sha) else
                 "مفعّل 🔄 (بانتظار أول فحص)" if C.AUTO_UPDATE_TOKEN else
                 "غير مفعّل (`AUTO_UPDATE_TOKEN` فارغ)")
    lock_txt = f"🔒 مقفول على سيرفرك فقط (`{len(C.ALLOWED_GUILD_IDS)}`)" if C.STRICT_GUILD_LOCK else "🔓 مفتوح"
    e.add_field(
        name="🔄 Auto-Updater & 🔒 Security",
        value=f"GitHub: `{C.AUTO_UPDATE_REPO}` (`{C.AUTO_UPDATE_BRANCH}`)\nالحالة: {upd_state} • القفل: {lock_txt}",
        inline=False)
    e.set_footer(text=f"Python {sys.version.split()[0]} • discord.py {discord.__version__}")
    await interaction.followup.send(embed=e, ephemeral=True)


@bot.tree.command(name="fixperms", description="إرجاع أي صلاحية اتلخبطت في الرومات")
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def fixperms_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    fixed, errors = await run_fixperms(interaction.guild)
    msg = f"🔧 اتصلّحت **{fixed}** صلاحية/مواصفة."
    if errors:
        msg += "\n⚠️: " + " | ".join(errors[:5])
    await interaction.followup.send(msg)


@bot.tree.command(name="raidmode", description="وضع الطوارئ يدويًا (قفل/فتح الرومات)")
@app_commands.describe(mode="اختار الحالة")
@app_commands.choices(mode=[
    app_commands.Choice(name="🚨 تفعيل الطوارئ | Lockdown", value="on"),
    app_commands.Choice(name="🔓 إنهاء الطوارئ | Release", value="off"),
])
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def raidmode_cmd(interaction: discord.Interaction,
                       mode: app_commands.Choice[str]):
    await interaction.response.defer(ephemeral=True)
    if mode.value == "on":
        await start_lockdown(interaction.guild, "manual",
                             f"🚨 **طوارئ يدوي** | Manual lockdown بواسطة "
                             f"{interaction.user.mention}")
        await interaction.followup.send("🚨 تم تفعيل وضع الطوارئ.", ephemeral=True)
    else:
        ok = await end_lockdown(interaction.guild, str(interaction.user.mention))
        await interaction.followup.send(
            "🔓 تم فك الطوارئ." if ok else "مفيش طوارئ شغّال.", ephemeral=True)


@bot.tree.command(name="announce", description="إرسال إعلان رسمي + إيفنت ديسكورد اختياري (للإدارة العليا)")
@app_commands.guild_only()
@app_commands.describe(
    text="نص الإعلان",
    event_time="وقت الإيفنت بصيغة 2026-12-05 21:00 (بتوقيت مصر — يظهر لكل عضو بتوقيت بلده)")
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def announce_cmd(interaction: discord.Interaction, text: str,
                       event_time: str = None):
    guild = interaction.guild
    if guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    if len(text) > 3900:
        return await interaction.response.send_message(
            "❌ نص الإعلان طويل جدًا (الحد الأقصى 3900 حرف).", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    ch = discord.utils.get(guild.text_channels, name=C.CH_ANNOUNCE) \
        or interaction.channel
    # تحليل وقت الإيفنت بتوقيت مصر (Africa/Cairo) وإظهاره ديناميكيًا لكل عضو بتوقيت بلده
    vt = None
    evt_note = ""
    if event_time:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                vt = datetime.strptime(event_time.strip(), fmt).replace(tzinfo=C.BOT_TZ)
                break
            except ValueError:
                continue
        if vt is None:
            evt_note = ("\n⚠️ صيغة الوقت غلط — استخدم "
                        "`2026-12-05 21:00` بتوقيت مصر (Africa/Cairo).")
        elif vt.timestamp() < time.time() - 60:
            evt_note = "\n⚠️ الوقت ده فات — الإيفنت متعملش."
            vt = None
    e = discord.Embed(title="📢 إعلان رسمي | Official Announcement",
                      description=(f"╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n{text}"),
                      color=0xF1C40F, timestamp=discord.utils.utcnow())
    if vt is not None:
        e.add_field(name="🕒 الموعد (بتوقيت بلدك) | Time (Your Local Time)",
                    value=C.discord_ts_full(vt), inline=False)
    e.set_author(name=f"من {interaction.user.display_name}",
                 icon_url=interaction.user.display_avatar.url)
    e.set_footer(text="إعلان رسمي — تابع رتبة @الأخبار عشان ما يفوتكش | Follow announcements")
    ping = get_role(guild, C.NEWS_ROLE)
    await ch.send(
        content=ping.mention if ping else None,
        embed=e,
        allowed_mentions=discord.AllowedMentions(
            everyone=False, users=False, roles=[ping] if ping else False))
    push_presence_alert(
        "announce",
        "📢 إعلان رسمي جديد في #الأخبار • تفقّده الآن!",
        ttl_seconds=2 * 3600,
    )
    if vt is not None:
        try:
            vt_utc = vt.astimezone(timezone.utc)
            voice = discord.utils.get(guild.voice_channels,
                                      name=C.CH_VOICE_MAIN)
            kw = {"name": f"📢 {text[:80]}", "start_time": vt_utc,
                  "privacy_level": discord.PrivacyLevel.guild_only,
                  "reason": "announce event"}
            if voice is not None:
                kw["channel"] = voice
                kw["entity_type"] = discord.EntityType.voice
            else:
                kw["entity_type"] = discord.EntityType.external
                kw["location"] = "Discord Server"
                kw["end_time"] = vt_utc + timedelta(hours=2)  # إجباري للإيفنت الخارجي
            evt = await guild.create_scheduled_event(**kw)
            evt_note = (f"\n📅 اتعمل إيفنت: **{evt.name}** "
                        f"{C.discord_ts_full(vt)}")
        except Exception as ex:
            evt_note = f"\n⚠️ الإيفنت متعملش: {ex}"
    await interaction.followup.send(
        f"✅ اتنشر في {ch.mention}{evt_note}", ephemeral=True)


@bot.tree.command(name="wipe", description="مسح كل شيء + إبقاء روم واحد لكتابة /setup (خطر شديد)")
@app_commands.default_permissions(administrator=True)
@need_level(5)
async def wipe_cmd(interaction: discord.Interaction):
    v = WipeConfirmView(interaction.user.id)
    v.parent = interaction   # عشان نقدر نعدّل رسالة التأكيد بعدها (صالحة 15 دقيقة)
    await interaction.response.send_message(
        "⚠️ **متأكد؟** ده هيمسح كل حاجة ولا يمكن التراجع.",
        view=v, ephemeral=True)


class WipeConfirmView(_SafeView):
    def __init__(self, requester_id: int):
        super().__init__(timeout=120)
        self.requester_id = requester_id
        self.parent = None       # interaction بتاعة /wipe — بيتيح تعديل الرسالة 15 دقيقة
        self._started = False    # ضد الضغط المتكرر أثناء المسح
        self._cancelled = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message("❌ مش ليك.", ephemeral=True)
            return False
        return await super().interaction_check(interaction)

    async def on_timeout(self):
        """لو مفيش تأكيد في دقيقتين — نقفل الأزرار ونقول يكتب /wipe تاني."""
        self._cancelled = True
        for c in self.children:
            c.disabled = True
        try:
            if self.parent is not None:
                await self.parent.edit_original_response(
                    content="⏳ انتهت مدة التأكيد — اكتب `/wipe` تاني لو لسه عايز تمسح.",
                    view=self)
        except Exception:
            pass

    @discord.ui.button(label="✅ أيوه امسح كله", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button):
        if _stale_click(interaction):
            return
        if (interaction.guild is None or not isinstance(interaction.user, discord.Member)
                or interaction.user.id != self.requester_id or staff_level(interaction.user) < 5):
            return await interaction.response.send_message(
                "❌ مش مصرح | Not authorized.", ephemeral=True)
        if self._started:
            return await interaction.response.send_message(
                "⏳ المسح شغّال | Wipe in progress.", ephemeral=True)
        await interaction.response.send_modal(WipeNameModal(self, interaction.guild.id))

    async def _execute_wipe(self, interaction: discord.Interaction):
        guild = interaction.guild
        deleted, skipped = 0, 0

        # ── 1) روم الإبقاء اللي هتكتب فيه /setup ──
        kept = (interaction.channel
                if isinstance(interaction.channel, discord.TextChannel) else None)
        if kept is None:
            kept = discord.utils.get(guild.text_channels, name=C.SETUP_CHANNEL)
        if kept is None:
            try:
                kept = await guild.create_text_channel(C.SETUP_CHANNEL,
                                                       reason="wipe: setup channel")
            except Exception:
                kept = None
        if kept is None:
            return await interaction.followup.send(
                "❌ مقدرتش أسيب روم للإبقاء — اتأكد البوت عنده صلاحية إنشاء رومات "
                "وجرّب تاني. **(ممسحتش حاجة)**")
        try:
            await kept.edit(
                name=C.SETUP_CHANNEL, category=None, slowmode_delay=0,
                overwrites={guild.default_role: ov(view_channel=True,
                                                   send_messages=True,
                                                   read_message_history=True)},
                reason="wipe: keep one channel")
        except Exception:
            log.exception("تعذر تجهيز قناة الإبقاء أثناء wipe في السيرفر %s", guild.id)
            return await interaction.followup.send(
                "❌ مقدرتش أجهّز روم الإبقاء — اتأكد من صلاحيات البوت وجرّب تاني. "
                "**(ممسحتش حاجة)**")
        kept_id = kept.id
        try:
            await kept.send(
                f"🧨 **السيرفر اتمسح بالكامل.**\n"
                f"{interaction.user.mention} اكتب `/setup` هنا وأنا أبنيه من جديد "
                f"من الصفر: رتب + رومات + ألواح + حماية.\n"
                "───────────────\n"
                "Everything is wiped — type **/setup** here to rebuild from scratch.")
        except Exception:
            pass

        # ── 2) مسح كل الرومات بكل الأنواع ما عدا روم الإبقاء ──
        for ch in list(guild.channels):
            if ch.id == kept_id:
                continue
            try:
                await ch.delete(reason="wipe")
                deleted += 1
            except Exception:
                skipped += 1
        # الثريدز النشطة كمان (القديمة بتموت مع روماتها — دي اللي فاضلة)
        for th in list(getattr(guild, "threads", [])):
            try:
                await th.delete(reason="wipe")
                deleted += 1
            except Exception:
                pass

        # ── 3) الفعاليات وقواعد الفلتر التلقائي القديمة ──
        try:
            for ev in await guild.fetch_scheduled_events():
                try:
                    await ev.delete(reason="wipe")
                    deleted += 1
                except Exception:
                    skipped += 1
        except Exception:
            pass
        try:
            for rule in await guild.fetch_automod_rules():
                try:
                    await rule.delete(reason="wipe")
                    deleted += 1
                except Exception:
                    skipped += 1
        except Exception:
            pass

        # ── 4) الرتب: نحافظ على رتبتك ورتبة المالك ورتب البوت فقط ──
        keep_ids = set()
        owner_members = [guild.get_member(oid) for oid in C.OWNER_IDS]
        for member in [interaction.user, guild.get_member(guild.owner_id), guild.me, *owner_members]:
            try:
                if member:
                    keep_ids |= {r.id for r in member.roles}
            except Exception:
                pass
        me_top = guild.me.top_role
        for role in list(guild.roles):
            if role.is_default() or role.managed:
                continue                      # @everyone ورتب البوت/التكامل — ثابتة
            if role >= me_top or role.id in keep_ids:
                skipped += 1                  # فوق البوت أو رتب الإبقاء
                continue
            try:
                await role.delete(reason="wipe")
                deleted += 1
            except Exception:
                skipped += 1

        # ── 5) تفريغ كل جداول السيرفر (32 جدول: 21 أساسي + 11 ميزات V2 — استعلامات ثابتة) ──
        for sql in (
            "DELETE FROM guild_cfg WHERE guild_id=?",
            "DELETE FROM warnings WHERE guild_id=?",
            "DELETE FROM xp WHERE guild_id=?",
            "DELETE FROM xp_month WHERE guild_id=?",
            "DELETE FROM xp_week WHERE guild_id=?",
            "DELETE FROM member_history WHERE guild_id=?",
            "DELETE FROM welcome_greets WHERE guild_id=?",
            "DELETE FROM services WHERE guild_id=?",
            "DELETE FROM streamers WHERE guild_id=?",
            "DELETE FROM suggestions WHERE guild_id=?",
            "DELETE FROM temp_voices WHERE guild_id=?",
            "DELETE FROM smart_rooms WHERE guild_id=?",
            "DELETE FROM game_rooms WHERE guild_id=?",
            "DELETE FROM game_room_presets WHERE guild_id=?",
            "DELETE FROM invite_cache WHERE guild_id=?",
            "DELETE FROM invite_stats WHERE guild_id=?",
            "DELETE FROM intro_done WHERE guild_id=?",
            "DELETE FROM daily_streak WHERE guild_id=?",
            "DELETE FROM vouches WHERE guild_id=?",
            "DELETE FROM profanity_strikes WHERE guild_id=?",
            "DELETE FROM shop_deals WHERE guild_id=?",
            "DELETE FROM clip_marks WHERE guild_id=?",
            "DELETE FROM after_action_reports WHERE guild_id=?",
            "DELETE FROM after_action_gg_votes WHERE guild_id=?",
            "DELETE FROM daily_quests WHERE guild_id=?",
            "DELETE FROM gift_daily WHERE guild_id=?",
            "DELETE FROM salutes WHERE guild_id=?",
            "DELETE FROM scheduled_sessions WHERE guild_id=?",
            "DELETE FROM sticky_state WHERE guild_id=?",
            "DELETE FROM user_cosmetics WHERE guild_id=?",
            "DELETE FROM mvp_period_runs WHERE guild_id=?",
            "DELETE FROM voice_pairs WHERE guild_id=?",
        ):
            try:
                _db.execute(sql, (guild.id,))
            except Exception:
                pass
        _db.commit()

        # ── 6) الرد ──
        try:
            await interaction.followup.send(
                f"🧨 اتمسح **{deleted}** عنصر — فاضل روم واحد بس: "
                f"{kept.mention}\n"
                f"اكتب `/setup` فيه وأنا أبني السيرفر من جديد.\n"
                f"🛡️ اتحافظ على **{skipped}** (رتبتك + رتبة المالك + رتب البوت "
                f"+ أي حاجة فوق صلاحيات البوت).")
        except Exception:
            pass   # لو روم الأصل اتمسح — الرد الظاهر موجود في روم الإبقاء أصلًا
        try:   # نقفل رسالة التأكيد — الزر مايفضلش شغال بعد ما خلصنا
            if self.parent is not None:
                await self.parent.edit_original_response(
                    content="🧨 تم المسح — التفاصيل في الرد الظاهر.", view=None)
        except Exception:
            pass

    @discord.ui.button(label="❌ لأ استنى", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button):
        self._cancelled = True
        if _stale_click(interaction):
            try:
                if self.parent is not None:
                    await self.parent.edit_original_response(
                        content="تم الإلغاء.", view=None)
            except Exception:
                pass
            return
        await interaction.response.edit_message(content="تم الإلغاء.", view=None)
        self.stop()


class WipeNameModal(_SafeModal, title="⚠️ تأكيد المسح | Confirm wipe"):
    server_name = discord.ui.Label(
        text="اكتب اسم السيرفر بالضبط | Exact server name",
        component=discord.ui.TextInput(max_length=100))

    def __init__(self, view: WipeConfirmView, guild_id: int):
        super().__init__(timeout=120)
        self.wipe_view = view
        self.guild_id = guild_id

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        view = self.wipe_view
        if (guild is None or guild.id != self.guild_id
                or not isinstance(interaction.user, discord.Member)
                or interaction.user.id != view.requester_id or staff_level(interaction.user) < 5
                or view._cancelled or view.is_finished()):
            return await interaction.response.send_message(
                "❌ التأكيد غير صالح | Confirmation invalid.", ephemeral=True)
        if self.server_name.component.value != guild.name:
            view._cancelled = True
            view.stop()
            return await interaction.response.send_message(
                "❌ الاسم غلط؛ اتلغى | Name mismatch; cancelled.", ephemeral=True)
        if view._started:
            return await interaction.response.send_message(
                "⏳ المسح شغّال | Wipe in progress.", ephemeral=True)
        view._started = True
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            channel = await log_channel(guild, C.CH_SERVER_LOG)
            if channel is None:
                view._started = False
                return await interaction.followup.send(
                    "❌ سجل السيرفر مش متاح؛ اتلغى | Log unavailable; cancelled.", ephemeral=True)
            embed = discord.Embed(
                title="⚠️ تأكيد مسح السيرفر | Server wipe confirmed",
                description=f"<@{interaction.user.id}>", color=0xE74C3C,
                timestamp=discord.utils.utcnow())
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, OSError):
            view._started = False
            log.warning("Wipe cancelled because the confirmation log could not be sent")
            if interaction.response.is_done():
                return await interaction.followup.send(
                    "❌ تعذر التسجيل؛ اتلغى | Logging failed; cancelled.", ephemeral=True)
            raise
        if view._cancelled or view.is_finished() or staff_level(interaction.user) < 5:
            view._started = False
            return await interaction.followup.send(
                "❌ التأكيد انتهى؛ اتلغى | Confirmation expired; cancelled.", ephemeral=True)
        await view._execute_wipe(interaction)


# ── الإشراف ──
@bot.tree.command(name="warn", description="إنذار لعضو")
@app_commands.describe(member="العضو", reason="السبب")
@app_commands.default_permissions(moderate_members=True)
@need_level(2)
async def warn_cmd(interaction: discord.Interaction, member: discord.Member,
                   reason: str = "بدون سبب"):
    if member.bot or staff_level(member) >= staff_level(interaction.user):
        return await interaction.response.send_message(
            "❌ مقدرش تعاقب عضو بنفس مستواك أو أعلى.", ephemeral=True)
    reason = str(reason or "بدون سبب").strip() or "بدون سبب"
    _db.execute("INSERT INTO warnings (guild_id, user_id, reason, by_id, created_at) "
                "VALUES (?,?,?,?,?)",
                (interaction.guild_id, member.id, reason,
                 interaction.user.id, time.time()))
    _db.commit()
    n = _db.execute("SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
                    (interaction.guild_id, member.id)).fetchone()[0]
    dm_header = (f"⚠️ إنذار في **{interaction.guild.name}**\n"
                 f"Warning in **{interaction.guild.name}**\nالسبب / Reason: ")
    reason_limit = max(0, 2000 - len(dm_header))
    dm_reason = reason if len(reason) <= reason_limit else reason[:max(0, reason_limit - 1)] + "…"
    dm_sent = False
    try:
        await member.send(_format_outgoing_text(dm_header + dm_reason),
                          allowed_mentions=discord.AllowedMentions.none())
        dm_sent = True
    except (discord.Forbidden, discord.HTTPException):
        log.info("Warning recorded but DM could not be delivered to member %s", member.id)
    except Exception:
        log.exception("Warning recorded but DM delivery failed for member %s", member.id)
    delivery = ("✅ وصل إشعار الخاص | DM delivered."
                if dm_sent else
                "⚠️ تعذّر إرسال الخاص (قد تكون رسائل العضو مقفولة) | DM not delivered.")
    await interaction.response.send_message(
        f"✅ تم تسجيل الإنذار رقم **{n}** للعضو المحدد. {delivery}",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await log_action(interaction.guild, "⚠️ إنذار",
                     f"{member.mention} من {interaction.user.mention} — "
                     f"{reason[:3299] + '…' if len(reason) > 3300 else reason}",
                     0xE67E22)


@bot.tree.command(name="warnings", description="عرض إنذارات عضو")
@app_commands.describe(member="العضو")
@app_commands.default_permissions(moderate_members=True)
@need_level(2)
async def warnings_cmd(interaction: discord.Interaction, member: discord.Member):
    rows = _db.execute("SELECT id, reason, by_id FROM warnings WHERE guild_id=? "
                       "AND user_id=? ORDER BY id DESC LIMIT 15",
                       (interaction.guild_id, member.id)).fetchall()
    if not rows:
        return await interaction.response.send_message(
            f"🕊️ {member.mention} نظيف.", ephemeral=True)
    lines = []
    shortened = 0
    for i, reason, by_id in rows:
        reason = " ".join(str(reason or "بدون سبب").split())
        if len(reason) > 180:
            reason = reason[:179] + "…"
            shortened += 1
        lines.append(f"`#{i}` {reason} — بواسطة <@{by_id}>")
    if shortened:
        lines.append(f"… تم اختصار أسباب {shortened} إنذارًا لتناسب عرض Discord.")
    e = discord.Embed(title=f"⚠️ إنذارات {member.display_name} ({len(rows)})",
                      description="\n".join(lines), color=0xE67E22)
    await interaction.response.send_message(
        embed=e, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="clearwarn", description="حذف إنذار (بالرقم أو كله)")
@app_commands.describe(member="العضو", warn_id="رقم الإنذار (اتركه فارغًا لحذف الكل)")
@app_commands.default_permissions(kick_members=True)
@need_level(3)
async def clearwarn_cmd(interaction: discord.Interaction, member: discord.Member,
                        warn_id: int = 0):
    if member.bot or staff_level(member) >= staff_level(interaction.user):
        return await interaction.response.send_message(
            "❌ لا يمكنك تعديل سجل عضو بنفس رتبتك أو أعلى.", ephemeral=True)
    if warn_id:
        cur = _db.execute("DELETE FROM warnings WHERE guild_id=? AND user_id=? AND id=?",
                          (interaction.guild_id, member.id, warn_id))
    else:
        cur = _db.execute("DELETE FROM warnings WHERE guild_id=? AND user_id=?",
                          (interaction.guild_id, member.id))
        _db.execute("DELETE FROM profanity_strikes WHERE guild_id=? AND user_id=?",
                    (interaction.guild_id, member.id))
    _db.commit()
    await interaction.response.send_message(
        f"🧹 تم حذف {cur.rowcount} إنذار/إنذارات من سجل العضو المحدد.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await log_action(interaction.guild, "🧹 مسح إنذارات",
                     f"{member.mention} من {interaction.user.mention} — {cur.rowcount}",
                     0x2ECC71)


@bot.tree.command(name="mute", description="كتم عضو مؤقت")
@app_commands.describe(member="العضو", minutes="بالدقايق (1-40320)", reason="السبب")
@app_commands.default_permissions(moderate_members=True)
@need_level(2)
async def mute_cmd(interaction: discord.Interaction, member: discord.Member,
                   minutes: app_commands.Range[int, 1, 40320] = 10,
                   reason: str = "بدون سبب"):
    if member.bot or staff_level(member) >= staff_level(interaction.user):
        return await interaction.response.send_message("❌ ممنوع.", ephemeral=True)
    until = discord.utils.utcnow() + timedelta(minutes=minutes)
    try:
        await member.edit(timed_out_until=until,
                          reason=f"كتم من {interaction.user}: {reason}")
    except discord.Forbidden:
        return await interaction.response.send_message(
            "❌ البوت مش قادر يكتم العضو ده (رتبته أعلى من البوت).", ephemeral=True)
    try:
        await member.send(
            f"🔇 تم كتمك مؤقتًا في **{interaction.guild.name}** لمدة {minutes} دقيقة.\n"
            f"السبب: {reason}"
        )
    except (discord.Forbidden, discord.HTTPException):
        pass
    await interaction.response.send_message(
        f"🔇 تم كتم العضو المحدد لمدة {minutes} دقيقة (ينتهي {C.discord_ts_full(until)}).",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await log_action(interaction.guild, "🔇 كتم",
                     f"{member.mention} {minutes}د من {interaction.user.mention} — {reason}\n"
                     f"⏳ ينتهي: {C.discord_ts_full(until)}",
                     0xE67E22)


@bot.tree.command(name="unmute", description="فك الكتم")
@app_commands.describe(member="العضو")
@app_commands.default_permissions(moderate_members=True)
@need_level(2)
async def unmute_cmd(interaction: discord.Interaction, member: discord.Member):
    if member.bot or staff_level(member) >= staff_level(interaction.user):
        return await interaction.response.send_message(
            "❌ لا يمكنك فك كتم عضو بنفس رتبتك أو أعلى.", ephemeral=True)
    try:
        await member.edit(timed_out_until=None, reason=f"فك من {interaction.user}")
    except discord.Forbidden:
        return await interaction.response.send_message(
            "❌ البوت مش قادر يفك الكتم عن العضو ده.", ephemeral=True)
    await interaction.response.send_message(
        "🔊 تم فك الكتم عن العضو المحدد.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await log_action(interaction.guild, "🔊 فك كتم",
                     f"{member.mention} من {interaction.user.mention}", 0x2ECC71)


@bot.tree.command(name="kick", description="طرد عضو")
@app_commands.describe(member="العضو", reason="السبب")
@app_commands.default_permissions(kick_members=True)
@need_level(3)
async def kick_cmd(interaction: discord.Interaction, member: discord.Member,
                   reason: str = "بدون سبب"):
    if member.bot or staff_level(member) >= staff_level(interaction.user):
        return await interaction.response.send_message("❌ ممنوع.", ephemeral=True)
    try:
        await member.send(f"👢 اتطردت من **{interaction.guild.name}** — {reason}")
    except Exception:
        pass
    try:
        await member.kick(reason=f"{interaction.user}: {reason}")
    except discord.Forbidden:
        return await interaction.response.send_message(
            "❌ البوت مش قادر يطرد العضو ده (رتبته أعلى من البوت).", ephemeral=True)
    await interaction.response.send_message(
        "👢 تم تنفيذ الطرد وإرسال إشعار خاص للعضو إن أمكن.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await log_action(interaction.guild, "👢 طرد",
                     f"{member.mention} من {interaction.user.mention} — {reason}",
                     0xE74C3C)


@bot.tree.command(name="ban", description="حظر نهائي")
@app_commands.describe(member="العضو", reason="السبب")
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def ban_cmd(interaction: discord.Interaction, member: discord.Member,
                  reason: str = "بدون سبب"):
    if member.bot or staff_level(member) >= staff_level(interaction.user):
        return await interaction.response.send_message("❌ ممنوع.", ephemeral=True)
    try:
        await member.send(f"🔨 اتحظرت من **{interaction.guild.name}** — {reason}")
    except Exception:
        pass
    try:
        await member.ban(reason=f"{interaction.user}: {reason}")
    except discord.Forbidden:
        return await interaction.response.send_message(
            "❌ البوت مش قادر يحظر العضو ده (رتبته أعلى من البوت).", ephemeral=True)
    await interaction.response.send_message(
        "🔨 تم تنفيذ الحظر وإرسال إشعار خاص للعضو إن أمكن.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await log_action(interaction.guild, "🔨 حظر",
                     f"{member.mention} من {interaction.user.mention} — {reason}",
                     0xE74C3C)


@bot.tree.command(name="clear", description="مسح رسايل")
@app_commands.describe(count="العدد (1-100)")
@app_commands.default_permissions(manage_messages=True)
@need_level(3)
async def clear_cmd(interaction: discord.Interaction,
                    count: app_commands.Range[int, 1, 100] = 10):
    await interaction.response.defer(ephemeral=True)
    if not isinstance(interaction.channel, discord.TextChannel):
        return await interaction.followup.send("❌ في روم نصي.")
    deleted = await interaction.channel.purge(limit=count)
    await interaction.followup.send(f"🧹 اتمسحت {len(deleted)} رسالة.")


@bot.tree.command(name="lock", description="قفل الروم الحالي")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@need_level(2)
async def lock_cmd(interaction: discord.Interaction):
    ch = interaction.channel
    if not isinstance(ch, discord.TextChannel) or interaction.guild is None:
        return await interaction.response.send_message("❌ روم نصي فقط.", ephemeral=True)
    await interaction.response.defer()
    try:
        # قفل @everyone ورتبة Verified معًا لأن صلاحية الرتبة تغلب @everyone في ديسكورد
        await ch.set_permissions(interaction.guild.default_role, send_messages=False,
                                 reason=f"lock by {interaction.user}")
        vr = get_role(interaction.guild, C.VERIFIED_ROLE)
        if vr:
            await ch.set_permissions(vr, send_messages=False,
                                     reason=f"lock by {interaction.user}")
    except discord.Forbidden:
        return await interaction.followup.send(
            "❌ البوت مش معاه صلاحية تعديل الروم ده.", ephemeral=True)
    await interaction.followup.send(f"🔒 اتقفل {ch.mention}.")
    await log_action(interaction.guild, "🔒 قفل روم",
                     f"{ch.mention} من {interaction.user.mention}", 0xE67E22)


@bot.tree.command(name="unlock", description="فتح الروم الحالي")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@need_level(2)
async def unlock_cmd(interaction: discord.Interaction):
    ch = interaction.channel
    if not isinstance(ch, discord.TextChannel) or interaction.guild is None:
        return await interaction.response.send_message("❌ روم نصي فقط.", ephemeral=True)
    await interaction.response.defer()
    try:
        await ch.set_permissions(interaction.guild.default_role, send_messages=None,
                                 reason=f"unlock by {interaction.user}")
        vr = get_role(interaction.guild, C.VERIFIED_ROLE)
        if vr:
            custom_media = get_cfg(interaction.guild.id).get("media_channels", [])
            if ch.name in C.MEDIA_ONLY_CHANNELS or ch.id in custom_media:
                await ch.set_permissions(vr, send_messages=True,
                                         attach_files=True, embed_links=True,
                                         reason=f"unlock media by {interaction.user}")
            elif ch.name in C.INHERIT_CHANNELS:
                await ch.set_permissions(vr, overwrite=None,
                                         reason=f"unlock by {interaction.user}")
            else:
                await ch.set_permissions(vr, send_messages=None,
                                         reason=f"unlock by {interaction.user}")
    except discord.Forbidden:
        return await interaction.followup.send(
            "❌ البوت مش معاه صلاحية تعديل الروم ده.", ephemeral=True)
    await interaction.followup.send(f"🔓 اتفتح {ch.mention}.")
    await log_action(interaction.guild, "🔓 فتح روم",
                     f"{ch.mention} من {interaction.user.mention}", 0x2ECC71)


@bot.tree.command(name="slowmode", description="تحديد السلو مود")
@app_commands.guild_only()
@app_commands.describe(seconds="الثواني (0-21600)")
@app_commands.default_permissions(moderate_members=True)
@need_level(2)
async def slowmode_cmd(interaction: discord.Interaction,
                       seconds: app_commands.Range[int, 0, 21600] = 0):
    ch = interaction.channel
    if not isinstance(ch, discord.TextChannel):
        return await interaction.response.send_message("❌ روم نصي فقط.", ephemeral=True)
    try:
        await ch.edit(slowmode_delay=seconds, reason=f"slowmode by {interaction.user}")
    except discord.Forbidden:
        return await interaction.response.send_message(
            "❌ البوت مش معاه صلاحية تعديل السلو مود هنا.", ephemeral=True)
    await interaction.response.send_message(
        f"🐢 السلو مود في {ch.mention}: **{seconds}** ثانية.")


# ── الرتب (الرتب الموجودة والمدعومة فقط — بدون ENGLISH_ROLE الملغاة) ──
GRANTABLE = [C.CLAN_ROLE, C.VIP_ROLE, C.STREAMER_ROLE, C.PRINCESS_ROLE,
             C.INTERNATIONAL_ROLE]


@bot.tree.command(name="giverank", description="منح رتبة مميزة")
@app_commands.describe(member="العضو", rank="الرتبة")
@app_commands.choices(rank=[app_commands.Choice(name=x, value=x) for x in GRANTABLE])
@app_commands.default_permissions(kick_members=True)
@need_level(3)
async def giverank_cmd(interaction: discord.Interaction, member: discord.Member,
                       rank: app_commands.Choice[str]):
    r = get_role(interaction.guild, rank.value)
    if r is None:
        return await interaction.response.send_message("⚠️ الرتبة مش موجودة — `/setup`.",
                                                       ephemeral=True)
    actor = interaction.user
    top = actor.top_role if isinstance(actor, discord.Member) else None
    if top is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    is_real_owner = (actor.id in C.OWNER_IDS or (interaction.guild and actor.id == interaction.guild.owner_id))
    if (_is_trusted_staff_role(interaction.guild, r) or r.permissions.administrator) and not is_real_owner:
        return await interaction.response.send_message(
            "🔒 حماية ضد الغدر: منح الرتب الإدارية حصري لصاحب السيرفر فقط.", ephemeral=True)
    if r.position >= top.position and not is_real_owner:
        return await interaction.response.send_message(
            "❌ ثغرة هرمية محظورة: ممنوع منح رتبة بمستوى رتبتك أو أعلى.", ephemeral=True)
    if member.id == actor.id:
        return await interaction.response.send_message("❌ ممنوع تنفيذ الأمر على نفسك.",
                                                       ephemeral=True)
    if member.top_role.position >= top.position:
        return await interaction.response.send_message(
            "❌ ممنوع تعديل عضو برتبتك أو أعلى — الهرم محفوظ.", ephemeral=True)
    try:
        await member.add_roles(r, reason=f"منح من {interaction.user}")
    except discord.Forbidden:
        return await interaction.response.send_message(
            "❌ البوت مش قادر يضيف الرتبة دي (تأكد إن رتبة البوت أعلى منها).", ephemeral=True)
    await interaction.response.send_message(
        "✅ تم منح الرتبة المحددة للعضو.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await log_action(interaction.guild, "🎖️ منح رتبة",
                     f"الرتبة: {rank.value}\nالعضو: {member.mention}\nبواسطة: {interaction.user.mention}",
                     0x2ECC71)


@bot.tree.command(name="takerank", description="سحب رتبة مميزة")
@app_commands.describe(member="العضو", rank="الرتبة")
@app_commands.choices(rank=[app_commands.Choice(name=x, value=x) for x in GRANTABLE])
@app_commands.default_permissions(kick_members=True)
@need_level(3)
async def takerank_cmd(interaction: discord.Interaction, member: discord.Member,
                       rank: app_commands.Choice[str]):
    r = get_role(interaction.guild, rank.value)
    if r is None or r not in member.roles:
        return await interaction.response.send_message("❌ مش معاه الرتبة دي.",
                                                       ephemeral=True)
    actor = interaction.user
    top = actor.top_role if isinstance(actor, discord.Member) else None
    if top is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    is_real_owner = (actor.id in C.OWNER_IDS or (interaction.guild and actor.id == interaction.guild.owner_id))
    if (_is_trusted_staff_role(interaction.guild, r) or r.permissions.administrator) and not is_real_owner:
        return await interaction.response.send_message(
            "🔒 حماية ضد الغدر: سحب الرتب الإدارية حصري لصاحب السيرفر فقط.", ephemeral=True)
    if r.position >= top.position and not is_real_owner:
        return await interaction.response.send_message(
            "❌ ثغرة هرمية محظورة: ممنوع سحب رتبة بمستوى رتبتك أو أعلى.", ephemeral=True)
    if member.id == actor.id:
        return await interaction.response.send_message("❌ ممنوع تنفيذ الأمر على نفسك.",
                                                       ephemeral=True)
    if member.top_role.position >= top.position:
        return await interaction.response.send_message(
            "❌ ممنوع تعديل عضو برتبتك أو أعلى — الهرم محفوظ.", ephemeral=True)
    try:
        await member.remove_roles(r, reason=f"سحب من {interaction.user}")
    except discord.Forbidden:
        return await interaction.response.send_message(
            "❌ البوت مش قادر يسحب الرتبة دي (تأكد إن رتبة البوت أعلى منها).", ephemeral=True)
    await interaction.response.send_message(
        "✅ تم سحب الرتبة المحددة من العضو.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await log_action(interaction.guild, "🎖️ سحب رتبة",
                     f"الرتبة: {rank.value}\nالعضو: {member.mention}\nبواسطة: {interaction.user.mention}",
                     0xE67E22)


# ── الستريمرز ──
# إدارة أقسام صنّاع المحتوى فقط عبر Slash؛ أدوات كل صانع محتوى في قناته الخاصة.
streamer_admin_cmd = app_commands.Group(
    name="streamer-admin",
    description="إدارة أقسام صنّاع المحتوى — للمشرفين فما فوق",
    default_permissions=discord.Permissions(kick_members=True),
    guild_only=True,
)


@streamer_admin_cmd.command(name="add", description="إنشاء قسم لصانع محتوى معتمد")
@app_commands.describe(member="صانع المحتوى")
@need_level(3)
async def streamer_add_cmd(interaction: discord.Interaction, member: discord.Member):
    await interaction.response.defer(ephemeral=True, thinking=True)
    result = await create_streamer_hub(interaction.guild, member.id)
    await interaction.followup.send(result, ephemeral=True)


@streamer_admin_cmd.command(name="remove", description="إزالة قسم صانع محتوى معتمد")
@app_commands.describe(member="صانع المحتوى")
@need_level(3)
async def streamer_remove_cmd(interaction: discord.Interaction, member: discord.Member):
    await interaction.response.defer(ephemeral=True, thinking=True)
    result = await remove_streamer_hub(interaction.guild, member.id)
    await interaction.followup.send(result, ephemeral=True)


@bot.tree.command(name="creator", description="🎛️ إدارة حساباتك وقنواتك وقالب البث — لوحة خاصة")
@app_commands.guild_only()
async def creator_dashboard_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    if not _is_registered_streamer(interaction.guild_id, interaction.user.id):
        return await interaction.response.send_message(
            "🔒 اللوحة متاحة لصنّاع المحتوى المعتمدين فقط. قدّم من تذكرة الستريمر أولًا.",
            ephemeral=True,
        )
    embed = _build_streamer_status_embed(
        interaction.guild, interaction.user.id, interaction.user,
    )
    if embed is None:
        return await interaction.response.send_message(
            "⚠️ سجلّك غير جاهز؛ اطلب من الإدارة تشغيل `/update`.", ephemeral=True)
    embed.description = (
        (embed.description or "")
        + "\n\nاستخدم الأزرار لإدارة الحسابات، معاينة البطاقة، تغيير القالب، "
        "أو إعلان بث يدوي. كل ردود الإدارة خاصة بك."
    )
    await interaction.response.send_message(
        embed=embed,
        view=StreamerLiveButtonView(),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="creators", description="📺 قائمة قنوات صنّاع المحتوى حسب المنصة")
@app_commands.guild_only()
async def creators_cmd(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    streamers = _db.execute(
        "SELECT user_id FROM streamers WHERE guild_id=? ORDER BY user_id",
        (interaction.guild_id,),
    ).fetchall()
    if not streamers:
        return await interaction.response.send_message(
            "لا يوجد صنّاع محتوى معتمدون بعد.", ephemeral=True,
        )
    lines = []
    for (user_id,) in streamers:
        channels = _db.execute(
            "SELECT platform,kind,channel_id FROM streamer_channels "
            "WHERE guild_id=? AND user_id=? AND active=1 ORDER BY platform,kind",
            (interaction.guild_id, user_id),
        ).fetchall()
        lines.append(f"• <@{user_id}>")
        for platform, kind, channel_id in channels:
            platform_name = C.PLATFORM_META.get(platform, ("•", platform))[1]
            kind_name = "فيديوهات" if kind == "videos" else "بث مباشر"
            lines.append(f"  ↳ **{platform_name} / {kind_name}:** <#{channel_id}>")
        if not channels:
            lines.append("  ↳ لا توجد منصة مرتبطة بعد.")
    embed = discord.Embed(
        title="📺 قنوات صنّاع المحتوى حسب المنصة",
        description="\n".join(lines)[:4000],
        color=0x9B59B6,
    )
    embed.set_footer(text="كل قناة تخص صانعًا ومنصة محددين؛ لا توجد قنوات عامة ثابتة للمنصات.")
    await interaction.response.send_message(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
    )


bot.tree.add_command(streamer_admin_cmd)


# ── المستويات ──
@bot.tree.command(name="profile", description="عرض بطاقة الخبرة والبيانات الشخصية لك وحدك")
@app_commands.guild_only()
async def profile_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    target = interaction.user
    if target.bot:
        return await interaction.response.send_message("🤖 البوتات ليس لها بروفايل خبرة!", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    uid, gid = target.id, interaction.guild_id
    row = _db.execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?",
                      (gid, uid)).fetchone()
    xp = row[0] if row else 0
    lvl = level_of(xp)
    need, prev = next_level_xp(lvl), 50 * lvl * lvl
    rank_num = _db.execute("SELECT COUNT(*) FROM xp WHERE guild_id=? AND xp>?",
                           (gid, xp)).fetchone()[0] + 1
    warns = _db.execute("SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
                        (gid, uid)).fetchone()[0]
    st_row = _db.execute("SELECT last_claim, streak FROM daily_streak WHERE guild_id=? AND user_id=?",
                         (gid, uid)).fetchone()
    daily_streak = int(st_row[1]) if st_row else 0
    inv_row = _db.execute("SELECT uses FROM invite_stats WHERE guild_id=? AND user_id=?",
                          (gid, uid)).fetchone()
    invites_cnt = int(inv_row[0]) if inv_row else 0
    wing = F.get_top_wingman(gid, uid)
    wing_txt = f"<@{wing[0]}> (`{wing[1]}` د)" if wing else "—"

    ex = F.get_user_profile_extras(gid, uid, target)
    ttl_line = f"🏷️ **اللقب:** {ex['title']}\n" if ex["title"] else ""
    bars_txt = ("🎖️ " + "▰" * ex["service_bars"]) if ex["service_bars"] > 0 else "🌱 عضو جديد"
    # S6: تذكير هادئ بالستريك لصاحب البروفايل فقط إن لم يستلم /daily اليوم
    today_k = C.now_cairo().strftime("%Y-%m-%d")
    streak_tip = ""
    if target.id == interaction.user.id and daily_streak >= 3 and (not st_row or st_row[0] != today_k):
        streak_tip = f"\n> 🔥 ستريكك **{daily_streak} أيام** — لا تنسَ `/daily` قبل منتصف الليل!"

    e = discord.Embed(
        title=f"📈 بروفايل {target.display_name}",
        description=(f"{ttl_line}-# شرائط الخدمة: {bars_txt} • درع الستريك: 🛡️ `{ex['streak_shield']}`"
                     f"{streak_tip}"),
        color=0xFF8C2A, timestamp=discord.utils.utcnow())
    e.set_thumbnail(url=target.display_avatar.url)
    e.add_field(name="🌟 المستوى | Level", value=f"**{lvl}**", inline=True)
    e.add_field(name="✨ الخبرة | XP", value=f"**{xp:,}**", inline=True)
    e.add_field(name="🏁 الترتيب | Rank", value=f"**#{rank_num}**", inline=True)
    e.add_field(name="🫡 الشرف | Honor", value=f"**{ex['honor']}**", inline=True)
    e.add_field(name="❤️ GG | سهرات", value=f"**{ex['gg_points']}**", inline=True)
    invites_private = (f"**`{invites_cnt}`** دعوة" if target.id == interaction.user.id
                       else "🔒 خاص بصاحب الحساب")
    e.add_field(name="🔥 الستريك | 🎟️ الدعوات", value=f"**{daily_streak}** يوم • {invites_private}", inline=True)
    e.add_field(name="🤝 رفيق اللعب الأول", value=wing_txt, inline=True)
    # إخفاء عدد الإنذارات عن الغرباء — يظهر لصاحب البروفايل أو الإدارة (Level 2+) فقط
    if target.id == interaction.user.id or staff_level(interaction.user) >= 2:
        e.add_field(name="⚠️ الإنذارات | Warnings", value=str(warns), inline=True)
    e.set_footer(text="كمّل تتكلم وتلعب مع الإخوة • /cosmetics لتخصيص إطارك ولقبك")
    try:
        card = await make_rank_card(target, xp, lvl, rank_num,
                                    need, prev, extras=ex)

        def _encode_png(im):
            b = io.BytesIO()
            im.save(b, format="PNG")
            b.seek(0)
            return b

        buf = await asyncio.to_thread(_encode_png, card)
        file = discord.File(buf, filename="rank.png")
        e.set_image(url="attachment://rank.png")
        await interaction.followup.send(
            embed=e, file=file, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
    except Exception:
        await interaction.followup.send(
            embed=e, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())


def _build_leaderboard_embed(
    guild_id: int, period: str, user_id: int,
) -> discord.Embed:
    """يبني بطاقة ترتيب خاصة بصاحب الطلب فقط ولا يعرض أسماء الآخرين أو نقاطهم."""
    now = C.now_cairo()
    if period == "week":
        period_key = now.strftime("%G-W%V")
        row = _db.execute(
            "SELECT xp FROM xp_week WHERE guild_id=? AND user_id=? AND week=?",
            (guild_id, user_id, period_key),
        ).fetchone()
        total_row = _db.execute(
            "SELECT xp FROM xp WHERE guild_id=? AND user_id=?", (guild_id, user_id)
        ).fetchone()
        xp_amount = int(row[0]) if row else 0
        total_xp = int(total_row[0]) if total_row else 0
        higher_count = _db.execute(
            "SELECT COUNT(*) FROM xp_week WHERE guild_id=? AND week=? AND xp>?",
            (guild_id, period_key, xp_amount),
        ).fetchone()[0]
        title, xp_tag, color = "⚡ ترتيبك الأسبوعي الخاص", "خبرة هذا الأسبوع", 0xFF8228
        period_label = f"الأسبوع {now.isocalendar().week}"
    elif period == "month":
        period_key = now.strftime("%Y-%m")
        row = _db.execute(
            "SELECT xp FROM xp_month WHERE guild_id=? AND user_id=? AND month=?",
            (guild_id, user_id, period_key),
        ).fetchone()
        total_row = _db.execute(
            "SELECT xp FROM xp WHERE guild_id=? AND user_id=?", (guild_id, user_id)
        ).fetchone()
        xp_amount = int(row[0]) if row else 0
        total_xp = int(total_row[0]) if total_row else 0
        higher_count = _db.execute(
            "SELECT COUNT(*) FROM xp_month WHERE guild_id=? AND month=? AND xp>?",
            (guild_id, period_key, xp_amount),
        ).fetchone()[0]
        title, xp_tag, color = "🗓️ ترتيبك الشهري الخاص", "خبرة هذا الشهر", 0xF1C40F
        period_label = C.now_cairo().strftime("%B %Y")
    else:
        row = _db.execute(
            "SELECT xp FROM xp WHERE guild_id=? AND user_id=?", (guild_id, user_id)
        ).fetchone()
        xp_amount = int(row[0]) if row else 0
        total_xp = xp_amount
        higher_count = _db.execute(
            "SELECT COUNT(*) FROM xp WHERE guild_id=? AND xp>?",
            (guild_id, xp_amount),
        ).fetchone()[0]
        title, xp_tag, color = "🏆 ترتيبك الكلي الخاص", "إجمالي خبرتك", 0xFFC82D
        period_label = "كل الأوقات"

    rank = int(higher_count) + 1
    embed = discord.Embed(
        title=title,
        description=(
            "🔒 **هذه البيانات تخصك وحدك.** لا نعرض بيانات أو أسماء بقية الأعضاء.\n\n"
            f"**الفترة:** {period_label}\n"
            f"**ترتيبك:** `#{rank}`\n"
            f"**{xp_tag}:** `{xp_amount:,} XP`\n"
            f"**مستواك الحالي:** `{level_of(total_xp)}`"
        ),
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text="بدّل الفترة من الأزرار — تظهر النتيجة لصاحبها فقط")
    return C.bidi_fix_embed(embed)


class LeaderboardView(_SafeView):
    """تبديل الفترة في بطاقة ترتيب خاصة بصاحب الطلب فقط."""
    def __init__(self, guild_id: int, user_id: int, active: str = "all"):
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.user_id = user_id
        for key, label in (("all", "🏆 الكل"), ("month", "🗓️ الشهر"), ("week", "⚡ الأسبوع")):
            button = discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary if key == active else discord.ButtonStyle.secondary,
                disabled=(key == active),
            )

            async def _callback(interaction: discord.Interaction, _key=key):
                if getattr(interaction.user, "id", None) != self.user_id:
                    return await interaction.response.send_message(
                        "🔒 هذه البطاقة خاصة بصاحب الطلب فقط.", ephemeral=True
                    )
                await interaction.response.edit_message(
                    embed=_build_leaderboard_embed(self.guild_id, _key, self.user_id),
                    view=LeaderboardView(self.guild_id, self.user_id, active=_key),
                )

            button.callback = _callback
            self.add_item(button)


@bot.tree.command(name="leaderboard", description="عرض ترتيبك وخبرتك لك وحدك (كل الأوقات/الشهر/الأسبوع)")
@app_commands.guild_only()
@app_commands.describe(period="الفترة التي تريد مراجعة ترتيبك فيها")
@app_commands.choices(period=[
    app_commands.Choice(name="🏆 كل الأوقات | All time", value="all"),
    app_commands.Choice(name="🗓️ الشهر ده | This month", value="month"),
    app_commands.Choice(name="⚡ الأسبوع ده | This week", value="week"),
])
async def leaderboard_cmd(interaction: discord.Interaction,
                          period: app_commands.Choice[str] = None):
    if interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    p = period.value if period else "all"
    await interaction.response.send_message(
        embed=_build_leaderboard_embed(interaction.guild_id, p, interaction.user.id),
        view=LeaderboardView(interaction.guild_id, interaction.user.id, active=p),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none())


# ══════════════════════ كشف البث التلقائي (مجّاني) ══════════════════════
_HTTP_UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0 Safari/537.36")}
_TLS = ssl.create_default_context()
STREAM_DUE = {}        # (gid, uid, platform) -> موعد الفحص الجاي
STREAM_FAILS = {}      # (gid, uid, platform) -> عدد الفشل المتتالي
_LIVE_IN_FLIGHT = set()  # منع الإعلان المزدوج لنفس الستريمر
_TWT_WEB_CID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # client-id العام بتاع موقع تويتش (مش سر)


_MAX_HTTP_BYTES = 512 * 1024  # حد أقصى 512KB لكل استجابة HTTP لمنع استنزاف الذاكرة


async def _fetch_text(url, headers=None, data=None, req_timeout=12):
    def _go():
        req = urllib.request.Request(url, data=data,
                                     headers={**_HTTP_UA, **(headers or {})})
        with urllib.request.urlopen(req, timeout=req_timeout,
                                    context=_TLS) as r:
            return r.read(_MAX_HTTP_BYTES).decode("utf-8", "ignore")
    return await asyncio.to_thread(_go)


def parse_platforms(text: str) -> dict:
    """يستخرج روابط المنصات من أي نص → {"youtube": "@x", "twitch": "y", ...}"""
    out = {}
    if not text:
        return out
    m = re.search(r"youtube\.com/(channel/(UC[\w\-]{15,})|(@[\w.\-]+)|c/([\w.\-]+))", text, re.I)
    if m:
        out["youtube"] = m.group(2) or m.group(3) or m.group(4)
    else:
        m = re.search(r"\b(UC[\w\-]{20,})\b", text)
        if m:
            out["youtube"] = m.group(1)
    m = re.search(r"twitch\.tv/([\w\-]+)", text, re.I)
    if m and m.group(1).lower() not in ("tv", "videos", "directory", "settings"):
        out["twitch"] = m.group(1).lower()
    m = re.search(r"kick\.com/([\w\-]+)", text, re.I)
    if m and m.group(1).lower() not in ("categories", "category", "api", "login"):
        out["kick"] = m.group(1).lower()
    m = re.search(r"tiktok\.com/@([\w.]+)", text, re.I)
    if m:
        out["tiktok"] = "@" + m.group(1)
    m = re.search(r"(?:facebook\.com|fb\.com)/([\w.]+)", text, re.I)
    if m and m.group(1).lower() not in ("watch", "video", "people", "pages", "gaming", "login"):
        out["facebook"] = m.group(1)
    return out


_HANDLE_SAFE_RX = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def _bare_platform(plat: str, val: str):
    """قيمة باراميتر خام (اسم من غير رابط) → مفتاح موحّد مع تحقق صارم لمنع الحقن."""
    v = (val or "").strip().rstrip("/")
    if not v:
        return None
    if "/" in v or "." in v:
        return parse_platforms(v).get(plat)
    clean = v.lstrip("@")
    if not _HANDLE_SAFE_RX.match(clean):
        return None
    if plat == "youtube":
        return clean if clean.startswith("UC") else "@" + clean
    if plat == "tiktok":
        return "@" + clean
    if plat in ("twitch", "kick", "facebook"):
        return clean.lower()
    return None


_YT_ID_CACHE = {}


async def _yt_channel_id(key: str):
    """@handle أو UC-id → channel_id للاستعلام من RSS."""
    if key.startswith("UC") and len(key) > 20:
        return key
    if key in _YT_ID_CACHE:
        return _YT_ID_CACHE[key]
    handle = key if key.startswith("@") else "@" + key
    try:
        html = await _fetch_text(
            f"https://www.youtube.com/{urllib.parse.quote(handle, safe='@._-')}")
        m = re.search(r'"channelId":"(UC[\w\-]+)"', html)
        if m:
            if len(_YT_ID_CACHE) >= 500:
                _YT_ID_CACHE.clear()
            _YT_ID_CACHE[key] = m.group(1)
            return m.group(1)
    except Exception:
        pass
    return None


def _yt_feed_parse(xml: str) -> list:
    entries = []
    for block in re.findall(r"<entry>(.*?)</entry>", xml, re.S):
        vid = re.search(r"<yt:videoId>([^<]+)</yt:videoId>", block)
        title = re.search(r"<title>([^<]*)</title>", block)
        entries.append({
            "video_id": vid.group(1) if vid else None,
            "title": (title.group(1) if title else "بث/فيديو جديد")[:200],
        })
    return entries


def _yt_watch_live(html: str) -> bool:
    return '"isLiveBroadcast":true' in html or '"isLive":true' in html


async def _youtube_probe(key: str):
    """يوتيوب: RSS (أحدث دخول) + فحص صفحة الواتش = فيديو عادي أو لايف شغّال."""
    cid = await _yt_channel_id(key)
    if not cid:
        return None
    xml = await _fetch_text(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}")
    entries = _yt_feed_parse(xml)
    if not entries:
        return {"live": False}
    top = entries[0]
    probe = {"live": False, "video_id": top["video_id"], "title": top["title"],
             "url": f"https://www.youtube.com/watch?v={top['video_id']}"}
    if top["video_id"]:
        whtml = await _fetch_text(probe["url"])
        probe["live"] = _yt_watch_live(whtml)
    return probe


def _twitch_parse(j, login: str):
    """تحليل رد GQL — نقي وقابل للاختبار."""
    user = ((j[0].get("data") or {}).get("user")) if isinstance(j, list) and j else None
    if user is None:
        raise ValueError(f"twitch: {login} مش موجود")
    s = user.get("stream")
    if not s:
        return {"live": False}
    return {"live": True, "title": (s.get("title") or "")[:200],
            "viewers": s.get("viewersCount"),
            "url": f"https://www.twitch.tv/{login}"}


async def _twitch_probe(login: str):
    """تويتش: GQL بتاع موقعهم العام — باستخدام variables آمنة ضد GraphQL Injection."""
    q = "query($login: String!) { user(login: $login) { login stream { title createdAt viewersCount } } }"
    body = json.dumps([{"query": q, "variables": {"login": login}}]).encode()
    txt = await _fetch_text(
        "https://gql.twitch.tv/gql", data=body,
        headers={"Client-ID": _TWT_WEB_CID,
                 "Content-Type": "application/json"})
    return _twitch_parse(json.loads(txt), login)


def _kick_parse(j, slug: str):
    """تحليل رد Kick API — نقي وقابل للاختبار."""
    ls = j.get("livestream")
    if not ls or not ls.get("is_live"):
        return {"live": False}
    return {"live": True, "title": (ls.get("title") or "")[:200],
            "viewers": ls.get("viewer_count"),
            "url": f"https://kick.com/{slug}"}


async def _kick_probe(slug: str):
    """كيك: API العام بتاعهم (channels/{slug})."""
    safe = urllib.parse.quote(slug, safe="_-")
    txt = await _fetch_text(f"https://kick.com/api/v2/channels/{safe}")
    return _kick_parse(json.loads(txt), slug)


async def _tiktok_probe(handle: str):
    """تيك توك: فحص الصفحة — لو الحماية مانعتنا نرجع None (مش متأكد)."""
    safe = urllib.parse.quote(handle, safe="@._-")
    txt = await _fetch_text(f"https://www.tiktok.com/{safe}")
    return _tiktok_scan(txt, handle)


def _tiktok_scan(txt: str, handle: str):
    """فحص HTML تيك توك — نقي وقابل للاختبار."""
    if len(txt) < 50000 or "captcha" in txt[:8000].lower():
        return None
    if re.search(r'"isLiveRoom"\s*:\s*(1|true)', txt) or '"isLive":true' in txt:
        return {"live": True, "title": f"بث تيك توك {handle}",
                "url": f"https://www.tiktok.com/{handle}"}
    return {"live": False}


async def _fb_probe(page: str):
    """فيسبوك: أفضل مجهود — الجدار الغامق يرجّع None (مش متأكد)."""
    safe = urllib.parse.quote(page, safe="._-")
    for url in (f"https://m.facebook.com/{safe}",
                f"https://www.facebook.com/{safe}"):
        try:
            txt = await _fetch_text(url, req_timeout=10)
        except Exception:
            continue
        low = txt[:4000].lower()
        if "login" in low and "password" in low:
            return None
        if re.search(r'"is_live"\s*:\s*true|isLiveVideo|live_video_id', txt):
            return {"live": True, "title": f"بث فيسبوك {page}",
                    "url": f"https://www.facebook.com/{page}"}
        if len(txt) > 20000:
            return {"live": False}
    return None


async def _probe_platform(plat: str, key: str):
    if plat == "youtube":
        return await _youtube_probe(key)
    if plat == "twitch":
        return await _twitch_probe(key)
    if plat == "kick":
        return await _kick_probe(key)
    if plat == "tiktok":
        return await _tiktok_probe(key)
    if plat == "facebook":
        return await _fb_probe(key)
    return None


def _stream_decide(was_live: bool, last_video_id, probe: dict,
                   platform: str | None = None) -> list:
    """منطق حواف نقي: بث مستقل لكل منصة، وإشعار فيديو جديد ليوتيوب فقط."""
    actions = []
    video_id = probe.get("video_id")
    if probe.get("live"):
        if not was_live:
            actions.append("live_on")
    else:
        if was_live:
            actions.append("live_off")
        if video_id and video_id != last_video_id and platform in (None, "youtube"):
            actions.append("video")
    return actions


async def _post_live(guild, uid, fr_id, plat, probe) -> bool:
    channel_id = _streamer_channel_id(guild.id, uid, plat, "live")
    channel = guild.get_channel(channel_id) if channel_id else None
    if not isinstance(channel, discord.TextChannel):
        return False
    member = guild.get_member(uid)
    followers_role = guild.get_role(fr_id) if fr_id else None
    thumb = (f"https://i.ytimg.com/vi/{probe['video_id']}/hqdefault.jpg"
             if (plat == "youtube" and probe.get("video_id")) else None)
    safe_url = _safe_live_url(plat, str(probe.get("url") or ""))
    ok, _ = await _publish_live_alert(
        guild, member, channel, followers_role, plat,
        safe_url=safe_url,
        stream_title=probe.get("title") or "",
        viewers=probe.get("viewers"),
        auto_detected=True,
        extra_thumb=thumb,
    )
    return ok


async def _post_off(guild, uid, plat, last_video_id):
    channel_id = _streamer_channel_id(guild.id, uid, plat, "live")
    channel = guild.get_channel(channel_id) if channel_id else None
    if not isinstance(channel, discord.TextChannel):
        return False
    member = guild.get_member(uid)
    emoji, name = C.PLATFORM_META.get(plat, ("🔴", "Discord"))
    theme_row = _db.execute(
        "SELECT theme_key FROM streamers WHERE guild_id=? AND user_id=?",
        (guild.id, uid),
    ).fetchone()
    theme_key = theme_row[0] if theme_row and theme_row[0] in C.STREAMER_THEMES else "platform"
    theme = C.STREAMER_THEMES[theme_key]
    color = theme["color"] or C.PLATFORM_COLORS.get(plat, 0x95A5A6)
    embed = discord.Embed(
        title=f"{emoji} انتهى البث | Stream ended — {name}",
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    desc = "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\nلو فاتك — شوف الفيديو هنا 👇"
    if last_video_id and plat == "youtube":
        desc += f"\n📼 [مشاهدة الـ VOD](https://www.youtube.com/watch?v={last_video_id})"
    embed.description = desc
    if member:
        embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
    embed.set_footer(text=f"كشف تلقائي • {theme['label']} • Auto-detected")
    try:
        await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True
    except Exception:
        return False


async def _post_video(guild, uid, plat, probe) -> bool:
    channel_id = _streamer_channel_id(guild.id, uid, plat, "videos")
    channel = guild.get_channel(channel_id) if channel_id else None
    if not isinstance(channel, discord.TextChannel):
        return False
    member = guild.get_member(uid)
    emoji, name = C.PLATFORM_META.get(plat, ("🎬", "YouTube"))
    theme_row = _db.execute(
        "SELECT theme_key FROM streamers WHERE guild_id=? AND user_id=?",
        (guild.id, uid),
    ).fetchone()
    theme_key = theme_row[0] if theme_row and theme_row[0] in C.STREAMER_THEMES else "platform"
    theme = C.STREAMER_THEMES[theme_key]
    color = theme["color"] or C.PLATFORM_COLORS.get(plat, 0xFF0000)
    video_id = probe.get("video_id")
    embed = discord.Embed(
        title=f"{emoji} فيديو جديد | New Video — {name}",
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    embed.description = (
        f"🎬 **{(probe.get('title') or 'فيديو جديد')[:200]}**\n"
        f"▶️ [شوفه دلوقتي]({probe.get('url') or ''})"
    )
    if member:
        embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
    if video_id:
        embed.set_thumbnail(url=f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg")
    embed.set_footer(text=f"فيديوهات {name} • {theme['label']} • Auto-Posted")
    try:
        await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True
    except Exception:
        return False


_STREAM_PLATFORM_IN_FLIGHT: set[tuple[int, int, str]] = set()


@tasks.loop(seconds=C.STREAM_TICK)
async def stream_watch_task():
    """يراقب كل حساب على حدة؛ البث المتزامن في منصتين يُنشر في قناتيهما المستقلتين."""
    try:
        rows = _db.execute(
            "SELECT guild_id,user_id,platforms,followers_role_id "
            "FROM streamers WHERE platforms IS NOT NULL AND platforms != '{}'"
        ).fetchall()
    except Exception as ex:
        print(f"[stream-watch] db: {ex}")
        return
    now = time.time()
    for guild_id, user_id, platforms_json, followers_role_id in rows:
        try:
            platforms = json.loads(platforms_json or "{}")
        except Exception:
            continue
        guild = bot.get_guild(guild_id)
        if guild is None:
            continue
        for platform, key in platforms.items():
            if platform not in C.PLATFORM_META or not key:
                continue
            is_live, auto_live, live_until, last_video_id = _streamer_platform_state(
                guild_id, user_id, platform,
            )
            if auto_live and is_live and live_until and now > live_until:
                _db.execute(
                    "UPDATE streamer_platform_state SET is_live=0,auto_live=0,live_until=0 "
                    "WHERE guild_id=? AND user_id=? AND platform=?",
                    (guild_id, user_id, platform),
                )
                _refresh_streamer_live_summary(guild_id, user_id)
                _db.commit()
                is_live, auto_live, live_until = 0, 0, 0

            every = C.POLL_EVERY.get(platform, 120)
            due_key = (guild_id, user_id, platform)
            if now < STREAM_DUE.get(due_key, 0):
                continue
            fails = STREAM_FAILS.get(due_key, 0)
            if fails >= C.STREAM_FAIL_LIMIT:
                STREAM_DUE[due_key] = now + C.STREAM_FAIL_COOLDOWN
                continue
            try:
                probe = await _probe_platform(platform, key)
                if probe is None:
                    raise ValueError("مش متأكد — الجدار الحماية مانع")
                STREAM_FAILS[due_key] = 0
            except Exception as ex:
                STREAM_FAILS[due_key] = fails + 1
                STREAM_DUE[due_key] = now + every * 2
                if STREAM_FAILS[due_key] == C.STREAM_FAIL_LIMIT:
                    print(
                        f"⚠️ stream-watch {platform}:{key} — {ex} "
                        f"(هدوء {C.STREAM_FAIL_COOLDOWN // 60} دقايق)"
                    )
                continue
            STREAM_DUE[due_key] = now + every
            actions = _stream_decide(bool(is_live), last_video_id, probe, platform)
            flight_key = (guild_id, user_id, platform)
            if not actions or flight_key in _STREAM_PLATFORM_IN_FLIGHT:
                continue
            _STREAM_PLATFORM_IN_FLIGHT.add(flight_key)
            try:
                for action in actions:
                    if action == "live_on":
                        if _streamer_channel_id(guild_id, user_id, platform, "live") is None:
                            print(f"⚠️ قناة {platform} للصانع {user_id} غير مهيأة؛ شغّل /update")
                            continue
                        ok = await _post_live(
                            guild, user_id, followers_role_id, platform, probe,
                        )
                        if ok:
                            _db.execute(
                                "INSERT INTO streamer_platform_state "
                                "(guild_id,user_id,platform,is_live,auto_live,live_until,last_video_id) "
                                "VALUES(?,?,?,1,1,?,?) "
                                "ON CONFLICT(guild_id,user_id,platform) DO UPDATE SET "
                                "is_live=1,auto_live=1,live_until=excluded.live_until, "
                                "last_video_id=COALESCE(excluded.last_video_id,streamer_platform_state.last_video_id)",
                                (guild_id, user_id, platform, now + 12 * 3600,
                                 probe.get("video_id")),
                            )
                            _refresh_streamer_live_summary(guild_id, user_id)
                            _db.commit()
                            is_live, auto_live = 1, 1
                    elif action == "live_off":
                        if auto_live:
                            await _post_off(guild, user_id, platform, last_video_id)
                        # manual announcements have no end notice, but stale status is cleared too.
                        _db.execute(
                            "UPDATE streamer_platform_state SET is_live=0,auto_live=0, "
                            "live_until=CASE WHEN auto_live=1 THEN 0 ELSE live_until END "
                            "WHERE guild_id=? AND user_id=? AND platform=?",
                            (guild_id, user_id, platform),
                        )
                        _refresh_streamer_live_summary(guild_id, user_id)
                        _db.commit()
                        is_live, auto_live = 0, 0
                    elif action == "video" and platform == "youtube":
                        if _streamer_channel_id(guild_id, user_id, platform, "videos") is None:
                            print(f"⚠️ قناة فيديوهات YouTube للصانع {user_id} غير مهيأة؛ شغّل /update")
                            continue
                        ok = await _post_video(guild, user_id, platform, probe)
                        if ok:
                            _db.execute(
                                "INSERT INTO streamer_platform_state "
                                "(guild_id,user_id,platform,last_video_id) VALUES(?,?,?,?) "
                                "ON CONFLICT(guild_id,user_id,platform) DO UPDATE SET "
                                "last_video_id=excluded.last_video_id",
                                (guild_id, user_id, platform, probe.get("video_id")),
                            )
                            _refresh_streamer_live_summary(guild_id, user_id)
                            _db.commit()
                            last_video_id = probe.get("video_id")
            except Exception as ex:
                print(f"[stream-watch] action {guild_id}/{user_id}/{platform}: {ex}")
            finally:
                _STREAM_PLATFORM_IN_FLIGHT.discard(flight_key)


@stream_watch_task.before_loop
async def _before_stream_watch():
    await bot.wait_until_ready()


@bot.tree.command(name="backup", description="نسخة احتياطية يدوية من قاعدة البيانات")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@need_level(4)
async def backup_cmd(interaction: discord.Interaction):
    if not _LEGACY_PLAINTEXT_BACKUP_ENABLED:
        return await interaction.response.send_message(
            "⚠️ النسخ غير المشفّر معطّل؛ جهّز نسخة مشفّرة قابلة للاستعادة خارج البوت | "
            "Plaintext backup disabled; use a verified encrypted backup.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    await interaction.response.defer(ephemeral=True)
    try:
        stamp = C.now_cairo().strftime("%Y%m%d_%H%M%S")
        dest = os.path.join(C.BACKUP_DIR, f"manual_{stamp}.db")

        def _manual_backup_sync(p: str) -> int:
            os.makedirs(C.BACKUP_DIR, exist_ok=True)
            _sqlite_backup_sync(p)
            return os.path.getsize(p)

        size = await asyncio.to_thread(_manual_backup_sync, dest)
        await interaction.followup.send(
            f"✅ نسخة احتياطية جاهزة: `{dest}`\n💾 الحجم: {size:,} بايت\n"
            f"🕒 {C.discord_ts_full(time.time())}",
            ephemeral=True)
    except Exception as ex:
        await interaction.followup.send(f"❌ {ex}", ephemeral=True)


# (تم نقل أمر /invites المطوّر إلى نظام الدعوات الشخصية المخصّص بالأسفل لمنع تكرار CommandAlreadyRegistered)


# ══════════════════════ نظام الدليل الذكي حسب الرتبة + بطاقة مستواي السريعة ══════════════════════
def _is_member_streamer(member: discord.Member | None) -> bool:
    """يتحقق هل العضو صانع محتوى معتمد (برتبة الستريمر أو مسجّل في جدول streamers)."""
    if member is None or member.guild is None:
        return False
    st_r = get_role(member.guild, C.STREAMER_ROLE)
    if st_r and st_r in member.roles:
        return True
    try:
        row = _db.execute(
            "SELECT 1 FROM streamers WHERE guild_id=? AND user_id=?",
            (member.guild.id, member.id)).fetchone()
        return bool(row)
    except Exception:
        return False


def _detect_member_rank_info(member: discord.abc.User | None) -> tuple[int, bool, str, int]:
    """يرجع (staff_level, is_streamer, اسم الرتبة الفعلي بالعربي والإنجليزي, لون مميز للرتبة)."""
    if not isinstance(member, discord.Member):
        return 1, False, "✅ عضو موثّق ｜ Verified Member", 0x2ECC71
    lvl = staff_level(member)
    is_st = _is_member_streamer(member)
    if lvl >= 5:
        return lvl, is_st, "👑 المؤسس ｜ Founder (Level 5)", 0xF1C40F
    if lvl == 4:
        # نفرّق بين النائب ورئيس الإدارة للعرض الدقيق
        co_r = _trusted_staff_role(member.guild, C.CO_FOUNDER_ROLE)
        if co_r and co_r in member.roles:
            return lvl, is_st, "⚜️ النائب ｜ Co-Founder (Level 4)", 0xE67E22
        return lvl, is_st, "🛡️ رئيس الإدارة ｜ Head Admin (Level 4)", 0xE74C3C
    if lvl == 3:
        return lvl, is_st, "⚔️ مشرف ｜ Moderator (Level 3)", 0x3498DB
    if lvl == 2:
        return lvl, is_st, "🎧 الدعم الفني ｜ Support (Level 2)", 0x9B59B6
    if is_st:
        return 1, True, "🎥 صانع محتوى ｜ Streamer", 0x9146FF
    ver_r = get_role(member.guild, C.VERIFIED_ROLE)
    if ver_r and ver_r in member.roles:
        return 1, False, "✅ عضو موثّق ｜ Verified Member", 0x2ECC71
    return 1, False, "🌱 عضو في السيرفر ｜ Member", 0x00D4FF


def _allowed_help_sections(member: discord.abc.User | None) -> list[tuple]:
    """يرجع فقط أقسام الأوامر التي تفتحها رتبة هذا العضو (لا يظهر أوامر الإدارة للأعضاء العاديين!)."""
    lvl, is_st, _, _ = _detect_member_rank_info(member)
    out = []
    for key, title, items in C.HELP_SECTIONS:
        if key == "streamer":
            if is_st or lvl >= 4:
                out.append((str(key), title, items))
        elif isinstance(key, int) and lvl >= key:
            out.append((str(key), title, items))
    return out


def _build_quick_level_embed(guild: discord.Guild, member: discord.Member) -> discord.Embed:
    """يبني بطاقة مستواي السريعة (Ephemeral) لكل شخص لوحده — صفر سبام في الشات."""
    gid, uid = guild.id, member.id
    row = _db.execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?", (gid, uid)).fetchone()
    xp = int(row[0]) if row else 0
    lvl = level_of(xp)
    prev_xp = 50 * lvl * lvl
    need_xp = next_level_xp(lvl)
    span = max(1, need_xp - prev_xp)
    cur_in = max(0, xp - prev_xp)
    pct = min(100, int((cur_in / span) * 100))
    filled = round(pct / 10)
    bar = "🟧" * filled + "⬛" * (10 - filled)
    rank_num = _db.execute("SELECT COUNT(*) FROM xp WHERE guild_id=? AND xp>?", (gid, xp)).fetchone()[0] + 1
    st_row = _db.execute("SELECT streak FROM daily_streak WHERE guild_id=? AND user_id=?", (gid, uid)).fetchone()
    streak = int(st_row[0]) if st_row else 0
    ex = F.get_user_profile_extras(gid, uid, member)

    next_role_txt = "👑 وصلت لأعلى رتبة تفاعل (**أسطورة**)!"
    for min_l, fast_l, min_d, min_st, rname in C.LEVEL_PROGRESSION:
        if min_l == 0:
            continue
        if lvl < min_l:
            next_role_txt = (
                f"الرتبة التالية: {rname}.\n"
                f"تتحقق عند المستوى **{min_l}** (باقٍ لك `{min_l - lvl}` مستويات).\n"
                f"ومسار الاستمرارية: **`L{fast_l}`** مع `{min_d}` يومًا في السيرفر أو ستريك `{min_st}`."
            )
            break

    e = discord.Embed(
        title=f"📈 مستواك الآن يا {member.display_name}",
        description=(
            f"{bar} **`{pct}%`** نحو المستوى **{lvl + 1}**\n"
            f"> ✨ الخبرة: **`{xp:,} XP`** (متبقي `{max(0, need_xp - xp):,} XP`)\n"
            f"> 🏁 ترتيبك بالسيرفر: **`#{rank_num}`** • 🔥 ستريك `/daily`: **`{streak}` يوم**\n"
            f"> 🫡 الشرف: **`{ex['honor']}`** • ❤️ GG: **`{ex['gg_points']}`** • 🛡️ حرس الستريك: **`{ex['streak_shield']}`**\n"
            f"╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
            f"🎯 **الترقية القادمة:** {next_role_txt}\n"
            "-# 💡 للكارت البصري الكامل اكتب `/profile` • استلم مكافأتك اليومية بـ `/daily`"
        ),
        color=0xFF8C2A,
        timestamp=discord.utils.utcnow())
    e.set_thumbnail(url=member.display_avatar.url)
    return e


async def send_quick_level_ephemeral(interaction: discord.Interaction):
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    emb = _build_quick_level_embed(interaction.guild, interaction.user)
    await interaction.response.send_message(embed=emb, ephemeral=True)


def _build_rank_help_embed(member: discord.abc.User | None, selected_key: str = "all") -> discord.Embed:
    """يبني إيمبد دليل الأوامر الذكي المُخصّص لرتبة العضو فقط."""
    _lvl, _is_st, rank_label, rank_col = _detect_member_rank_info(member)
    sections = _allowed_help_sections(member)
    total_cmds = sum(len(items) for _, _, items in sections)
    e = discord.Embed(
        title=f"🧭 دليل أوامرك الذكي — {C.SERVER_NAME}",
        color=rank_col,
        timestamp=discord.utils.utcnow())
    e.description = (
        f"🏷️ **رتبتك الحالية:** {rank_label}\n"
        f"🔓 **الأقسام المفتوحة لرتبتك:** `{len(sections)}` أقسام (`{total_cmds}` مجموعة أوامر)\n"
        "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
        "-# ✦ تظهر لك هنا فقط الأوامر والاختصارات المتاحة لرتبتك — بدّل من القائمة تحت!"
    )
    if selected_key == "all":
        for _k, title, items in sections:
            body = "\n".join(f"`{c}` — {d}" for c, d in items)
            e.add_field(name=title, value=body[:1024], inline=False)
    else:
        for k, title, items in sections:
            if k == selected_key:
                body = "\n".join(f"◈ `{c}`\n> {d}" for c, d in items)
                e.add_field(name=title, value=body[:1024], inline=False)
                break
    e.set_footer(text="كلما ارتقت رتبتك تُفتح لك أوامر جديدة تلقائيًا • ظاهر لك فقط (Ephemeral)")
    return e


class RankHelpView(_SafeView):
    """واجهة Pro تفاعلية لدليل الأوامر حسب الرتبة — تعرض للعضو أقسام رتبته فقط."""
    def __init__(self, member: discord.abc.User | None, selected_key: str = "all"):
        super().__init__(timeout=180)
        self.member = member
        sections = _allowed_help_sections(member)
        if len(sections) > 1:
            opts = [
                discord.SelectOption(
                    label="📋 عرض كل أوامري المتاحة",
                    value="all",
                    description="جميع الأوامر المفتوحة لرتبتك في شاشة واحدة",
                    default=(selected_key == "all"),
                )
            ]
            for k, title, items in sections:
                opts.append(discord.SelectOption(
                    label=title[:95],
                    value=k,
                    description=f"{len(items)} أوامر واختصارات متاحة لرتبتك",
                    default=(selected_key == k),
                ))
            sel = discord.ui.Select(placeholder="🗂️ اختر قسم الأوامر...", options=opts)

            async def _on_sel(interaction: discord.Interaction):
                val = sel.values[0]
                await interaction.response.edit_message(
                    embed=_build_rank_help_embed(interaction.user, val),
                    view=RankHelpView(interaction.user, val))

            sel.callback = _on_sel
            self.add_item(sel)

        lvl_btn = discord.ui.Button(label="📈 مستواي الآن", style=discord.ButtonStyle.success)

        async def _on_lvl(interaction: discord.Interaction):
            await send_quick_level_ephemeral(interaction)

        lvl_btn.callback = _on_lvl
        self.add_item(lvl_btn)

        q_btn = discord.ui.Button(label="🎁 مهامي اليومية", style=discord.ButtonStyle.primary)

        async def _on_q(interaction: discord.Interaction):
            await F.send_quests_ephemeral(interaction)

        q_btn.callback = _on_q
        self.add_item(q_btn)


async def send_rank_help_ephemeral(interaction: discord.Interaction):
    """يرسل دليل الأوامر الذكي حسب رتبة المستخدم في رسالة مخفية له لوحده."""
    emb = _build_rank_help_embed(interaction.user, "all")
    await interaction.response.send_message(
        embed=emb, view=RankHelpView(interaction.user, "all"), ephemeral=True)


class MemberQuickGuideView(_SafeView):
    """أزرار دليل الأعضاء الدائمة المثبّتة في رومات الأخبار والترقيات وأخبار الألعاب (صفر سبام)."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🧭 أوامري حسب رتبتي", style=discord.ButtonStyle.primary, custom_id="mqg_rank_help")
    async def btn_help(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_rank_help_ephemeral(interaction)

    @discord.ui.button(label="📈 مستواي الآن", style=discord.ButtonStyle.success, custom_id="mqg_my_level")
    async def btn_level(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_quick_level_ephemeral(interaction)

    @discord.ui.button(label="📈 ترتيبي الخاص", style=discord.ButtonStyle.secondary, custom_id="mqg_top")
    async def btn_top(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        await interaction.response.send_message(
            embed=_build_leaderboard_embed(interaction.guild_id, "all", interaction.user.id),
            view=LeaderboardView(interaction.guild_id, interaction.user.id, active="all"),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="🎁 مهامي اليومية", style=discord.ButtonStyle.secondary, custom_id="mqg_quests")
    async def btn_quests(self, interaction: discord.Interaction, button: discord.ui.Button):
        await F.send_quests_ephemeral(interaction)


class LevelUpQuickView(_SafeView):
    """أزرار مختصرة ومخصّصة لروم الترقيات فقط (بدون زر أوامري)."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="📈 مستواي الآن", style=discord.ButtonStyle.success, custom_id="lvl_my_level")
    async def btn_level(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_quick_level_ephemeral(interaction)

    @discord.ui.button(label="📈 ترتيبي الخاص", style=discord.ButtonStyle.secondary, custom_id="lvl_top")
    async def btn_top(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        await interaction.response.send_message(
            embed=_build_leaderboard_embed(interaction.guild_id, "all", interaction.user.id),
            view=LeaderboardView(interaction.guild_id, interaction.user.id, active="all"),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())


def _commands_guide_embed() -> discord.Embed:
    """الدليل الثابت لأوامر الأعضاء في قناة الأوامر."""
    return discord.Embed(
        title="⌨️ دليل أوامر الأعضاء",
        description=C.bilingual_text(
            "**طريقة الاستخدام**\n"
            "استخدم أوامر البوت في هذه القناة، أو اضغط **أوامري حسب رتبتي** لعرض المتاح لك فقط.\n\n"
            "**الحساب والتقدّم**\n"
            "• `/profile` — بطاقة بياناتك الخاصة ومستواك.\n"
            "• `/daily` — مكافأتك اليومية وسلسلة الحضور (خاص).\n"
            "• `/quests` — مهامك اليومية (خاص).\n"
            "• `/leaderboard` — ترتيبك الشخصي فقط (خاص).\n"
            "• `/invites` — رابط الدعوة وإحصاءاتها لك وحدك (خاص).\n"
            "• `/cosmetics` — إطارات الملف الشخصي والألقاب (خاص).\n"
            "• `/gift` — إهداء نقاط برسالة خاصة.\n\n"
            "**الألعاب والتواصل**\n"
            "• `/when` — تنظيم موعد لعب عام بمشاركة اختيارية.\n"
            "• `/whenis` — تحويل وقت مصر إلى توقيتك المحلي (خاص).\n"
            "• `/squad` — سجل لعبك الصوتي الخاص.\n"
            "• `/salute` — تزكية شرف عامة ترسلها باختيارك.\n"
            "• `/creators` — قائمة قنوات البث والفيديو حسب الصانع والمنصة.\n"
            "• `/creator` — لوحة خاصة لصانع المحتوى المعتمد لإدارة حساباته وقوالبه.\n"
            "• `/gameroom` — التحكم في روم اللعب الذكي.",
            "Use slash commands in this channel. Press the button below to see the commands available to your role; results are private to you.",
        ),
        color=0x00D4FF)


def _staff_security_matrix_embed() -> discord.Embed:
    """دليل موجز لصلاحيات الإدارة والحماية، مع فصل الشرح عن أسماء الأوامر."""
    return discord.Embed(
        title="🛡️ صلاحيات الإدارة والحماية",
        description=C.bilingual_text(
            "**المؤسس — المستوى 5**\n"
            "صلاحيات المالك وأوامر الإعداد والصيانة الكاملة.\n"
            "`/setup` • `/wipe` • `/selfupdate` • `/fixperms` • `/backup`\n\n"
            "**الإدارة العليا — المستوى 4**\n"
            "أوامر الإدارة المسجّلة فقط؛ لا يمكن حذف السيرفر أو تعديل الرتب الأعلى.\n"
            "`/update` • `/announce` • `/ban` • `/raidmode` • `/mvp` • `/health` • `/backup`\n\n"
            "**المشرف — المستوى 3**\n"
            "إدارة يومية محدودة، مثل التحذير والكتم والطرد وإدارة رومات اللعب والستريمرز.\n"
            "`/kick` • `/mute` • `/warn` • `/clearwarn` • `/clear` • `/lock` • `/slowmode` • `/streamer-admin`\n\n"
            "**الدعم الفني — المستوى 2**\n"
            "مساعدة الأعضاء وإدارة التذاكر، دون صلاحية الحظر أو تعديل القنوات والرتب.\n\n"
            "**الحماية التلقائية**\n"
            f"• تغييرات البنية: تنبيه عند {C.ANTINUKE_OPS} عمليات خلال {C.ANTINUKE_WINDOW} ثانية.\n"
            f"• الطرد أو الحظر الجماعي: تنبيه عند {C.ANTINUKE_MOD_OPS} عمليات خلال {C.ANTINUKE_MOD_WINDOW} ثانية.\n"
            f"• عند تجاوز الحد، تُسحب رتب الفاعل ويُطبّق كتم {C.NUKE_TIMEOUT_DAYS} أيام ويُنبّه المالك.",
            "Staff permissions are limited by rank. The founder has full control. Automated anti-nuke protection alerts the owner and removes roles when activity exceeds its configured thresholds.",
        ),
        color=0xE74C3C)


class StaffOpsGuideView(_SafeView):
    """لوحة غرفة العمليات الدائمة (مخصّصة للإدارة فقط داخل شات الإدارة)."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🧭 أوامري الإدارية", style=discord.ButtonStyle.primary, custom_id="ops_my_cmds")
    async def btn_ops_cmds(self, interaction: discord.Interaction, button: discord.ui.Button):
        if staff_level(interaction.user) < 2:
            return await interaction.response.send_message("❌ اللوحة دي لفريق الإدارة فقط.", ephemeral=True)
        await send_rank_help_ephemeral(interaction)

    @discord.ui.button(label="🛡️ مصفوفة الصلاحيات والحماية", style=discord.ButtonStyle.danger, custom_id="ops_matrix")
    async def btn_ops_matrix(self, interaction: discord.Interaction, button: discord.ui.Button):
        if staff_level(interaction.user) < 2:
            return await interaction.response.send_message("❌ اللوحة دي لفريق الإدارة فقط.", ephemeral=True)
        await interaction.response.send_message(embed=_staff_security_matrix_embed(), ephemeral=True)

    @discord.ui.button(label="📋 دليل رتب الإدارة السريع", style=discord.ButtonStyle.secondary, custom_id="ops_ranks")
    async def btn_ops_ranks(self, interaction: discord.Interaction, button: discord.ui.Button):
        if staff_level(interaction.user) < 2:
            return await interaction.response.send_message("❌ اللوحة دي لفريق الإدارة فقط.", ephemeral=True)
        e = discord.Embed(
            title="📋 أوامر كل رتبة إدارية بالتفصيل",
            description=(
                "**🎧 الدعم الفني (L2):**\n"
                "`/warn` • `/warnings` • `/mute` • `/unmute` • `/lock` • `/unlock` • `/slowmode` • `/clear`\n\n"
                "**🛡️ المشرف (L3):**\n"
                "كل أوامر الدعم + `/clearwarn` • `/kick` • `/giverank` • `/takerank` • `/streamer-admin add/remove` • `/managerooms`\n\n"
                "**⚔️ رئيس الإدارة والنائب (L4):**\n"
                "كل أوامر المشرف + `/ban` • `/announce` • `/mvp` • `/raidmode` • `/update` • `/fixperms` • `/health` • `/backup` • `/testwelcome`\n\n"
                "**👑 المؤسس / المالك (L5):**\n"
                "كل الأوامر + `/setup` • `/wipe` • `/selfupdate`"
            ),
            color=0xF1C40F)
        await interaction.response.send_message(embed=e, ephemeral=True)


def _staff_ops_guide_embed() -> discord.Embed:
    """لوحة غرفة العمليات: ملخص واضح للأوامر حسب مستوى الصلاحية."""
    return discord.Embed(
        title="🔐 دليل الإدارة",
        description=C.bilingual_text(
            "**الصلاحيات حسب المستوى**\n"
            "• **الدعم الفني:** التذاكر، التحذير، الكتم، ومسح الرسائل.\n"
            "• **المشرف:** صلاحيات الدعم، إضافة إلى الطرد وإدارة رومات اللعب.\n"
            "• **الإدارة العليا:** الحظر والإعلانات وأدوات إدارة السيرفر المتاحة عبر البوت.\n"
            "• **المؤسس:** الإعداد والصيانة الكاملة.\n\n"
            "**طريقة العرض**\n"
            "اضغط **أوامري الإدارية** لعرض أوامر رتبتك، أو **مصفوفة الصلاحيات** لمراجعة الحدود الأمنية.\n"
            "كل عملية إدارية حساسة تُسجّل تلقائيًا.",
            "Staff commands depend on your rank. Use the buttons below to view available commands and security limits. Sensitive actions are logged.",
        ),
        color=0xF1C40F)


def _levelup_guide_embed() -> discord.Embed:
    """دليل ثابت ومختصر للمستويات والترقيات."""
    return discord.Embed(
        title="⭐ المستويات والترقيات",
        description=C.bilingual_text(
            "**كيف تكسب الخبرة؟**\n"
            "تفاعل في القنوات، شارك في الأنشطة، واستخدم المكافآت والمهام اليومية.\n\n"
            "**سلّم الترقية**\n"
            "• تبدأ بعد التحقق برتبة اللاعب.\n"
            f"{_progression_thresholds_text()}\n\n"
            "استخدم أزرار اللوحة لمعرفة مستواك وترتيبك. وللأوامر، راجع قناة الأوامر.",
            "Earn XP through participation, activities, daily rewards, and quests. Activity ranks unlock at levels 5, 10, 18, and 30; consistent participation may qualify you earlier.",
        ),
        color=0xFF8C2A)


@bot.tree.command(name="help", description="🧭 دليل أوامرك الذكي — يعرض فقط الأوامر والاختصارات المتاحة لرتبتك")
async def help_cmd(interaction: discord.Interaction):
    await send_rank_help_ephemeral(interaction)


# ══════════════════════ فلاتر الرسايل + التحويلات ══════════════════════
MEDIA_RX = re.compile(r"https?://[^\s<>()]+", re.I)


def _is_allowed_media_url(content: str) -> bool:
    """يتحقق عبر urlparse(url).hostname الفعلي أن كل الروابط في الرسالة تنتمي
    لدومينات الصور/الفيديو/اللقطات الموثوقة فقط (لا يمكن تمرير youtube.com داخل رابط مشبوه
    ولا تهريب رابط سبام بجانب رابط يوتيوب في نفس الرسالة)."""
    from urllib.parse import urlparse
    urls = MEDIA_RX.findall(content or "")
    if not urls:
        return False
    for raw in urls:
        try:
            u = urlparse(raw)
            if u.scheme.lower() not in ("http", "https"):
                return False
            host = (u.hostname or "").lower().strip(".")
            if not host:
                return False
            if not any(host == d or host.endswith("." + d) for d in C.MEDIA_ALLOWED_DOMAINS):
                return False
        except Exception:
            return False
    return True


async def handle_suggestions(message: discord.Message) -> bool:
    """أي رسالة في الاقتراحات → كارت تصويت + ثريد نقاش تلقائي."""
    if C.normalize_discord_name(message.channel.name) != C.normalize_discord_name(C.SUGGESTIONS_CHANNEL):
        return False
    if not message.content or message.author.bot:
        return True  # متجاهَلة
    card = suggest_card_embed(message)
    try:
        await message.delete()
    except Exception:
        pass
    try:
        sent = await message.channel.send(embed=card, view=SuggestionView())
    except Exception:
        return True
    _db.execute("INSERT OR REPLACE INTO suggestions (guild_id, message_id, author_id) "
                "VALUES (?,?,?)", (message.guild.id, sent.id, message.author.id))
    _db.commit()
    # فتح ثريد نقاش أوتوماتيك
    try:
        th = await sent.create_thread(
            name=f"نقاش: {message.content[:40]}", auto_archive_duration=1440)
        await th.send(f"💬 اتناقشوا في الاقتراح ده — صاحبه {message.author.mention} "
                      "| Discuss the suggestion here!")
    except Exception:
        pass
    return True


async def handle_gentle_filters(message: discord.Message) -> bool:
    """حروف كبيرة زائدة أو إيموجي سبام → مسح فقط بدون كتم (إدارة مستثناة)."""
    content = message.content or ""
    if not content or message.author.bot:
        return False
    if staff_level(message.author) >= 2:
        return False
    # إيموجي سبام: أكتر من الحد
    emoji_count = len(re.findall(
        r"<a?:\w+:\d+>|[\U0001F000-\U001FAFF\u2600-\u27BF\uFE0F\u2B50]",
        content))
    if emoji_count > C.EMOJI_MAX:
        try:
            await message.delete()
        except Exception:
            pass
        return True
    # حروف كبيرة زائدة (إنجليزي بس — العربي مالوش حالة كبيرة)
    ascii_letters = [c for c in content if c.isalpha() and c.isascii()]
    if len(ascii_letters) >= C.CAPS_MIN_LEN:
        caps = sum(1 for c in ascii_letters if c.isupper())
        if caps / len(ascii_letters) > C.CAPS_MAX_RATIO:
            try:
                await message.delete()
            except Exception:
                pass
            return True
    return False


async def handle_media_filter(message: discord.Message) -> bool:
    """يمسح أي كلام نصي فاضي أو روابط غريبة غير موثوقة في ميديا ولقطات وأي قناة ميديا أضافتها الإدارة.
    يسمح فقط بالمرفقات الفعلية (صور/فيديو) أو روابط الميديا الموثوقة (YouTube/Twitch/Kick/TikTok/Medal/Imgur/Tenor...)."""
    custom_media = get_cfg(message.guild.id).get("media_channels", []) if message.guild else []
    media_norms = {C.normalize_discord_name(n) for n in C.MEDIA_ONLY_CHANNELS}
    if (message.channel.name not in C.MEDIA_ONLY_CHANNELS
            and C.normalize_discord_name(message.channel.name) not in media_norms
            and message.channel.id not in custom_media):
        return False
    if message.author.bot or staff_level(message.author) >= 2:
        return False
    has_attachment = bool(message.attachments)
    has_media_embed = any(
        getattr(e, "type", None) in ("image", "video", "gifv")
        or bool(getattr(e, "image", None))
        or bool(getattr(e, "video", None))
        for e in (message.embeds or [])
    )
    has_allowed_link = _is_allowed_media_url(message.content or "")
    if has_attachment or has_media_embed or has_allowed_link:
        return False
    try:
        await message.delete()
    except Exception:
        pass
    return True
# ══════════════════════ روم الإحصائيات الحيّ ══════════════════════
@tasks.loop(seconds=C.STATS_INTERVAL)
async def stats_task():
    """بيحدّث روم الإحصائيات (أعضاء + متصلين) — بيتلاقيها بالـ ID المسجّل
    فمش بيتأثر إن اسم الروم بيتغير مع كل تحديث."""
    for guild in bot.guilds:
        try:
            ch = None
            cid = get_cfg(guild.id).get("stats_channel_id")
            if cid:
                ch = guild.get_channel(cid)
            if ch is None:
                # بحث احتياطي بالبادئة (الاسم بيتغير مع التحديثات)
                ch = next((v for v in guild.voice_channels
                           if v.name.startswith("👥・الأعضاء")), None)
                if ch is not None:
                    cfg_update(guild.id,
                               lambda d, _cid=ch.id: d.__setitem__("stats_channel_id", _cid))
            if ch is None:
                continue
            online = sum(1 for m in guild.members
                         if not m.bot and str(m.status) != "offline")
            name = f"👥・الأعضاء: {guild.member_count} ┇ متصلين: {online}"
            if ch.name != name:
                await ch.edit(name=name, reason="stats: members + online")
        except Exception:
            pass


@stats_task.before_loop
async def _before_stats():
    await bot.wait_until_ready()


# ══════════════════════ السلو مود التلقائي ══════════════════════
AUTO_SLOW_BUF = {}   # channel_id -> [timestamps]


def _track_auto_slow(message: discord.Message):
    """يسجّل وقت كل رسالة في الرومات المراقبة (بيتستدعى من on_message)."""
    if message.channel.name not in C.AUTO_SLOW_NAMES:
        return
    now = time.time()
    lst = AUTO_SLOW_BUF.setdefault(message.channel.id, [])
    lst.append(now)
    if len(lst) > 150:
        del lst[:-150]


@tasks.loop(seconds=C.AUTO_SLOW_INTERVAL)
async def auto_slow_task():
    """يضبط السلو مود حسب ضغط الشات — ويرجّعه صفر أول ما يهدى."""
    now = time.time()
    slow_names = set(C.AUTO_SLOW_NAMES)
    for guild in bot.guilds:
        for ch in guild.text_channels:
            if ch.name not in slow_names:
                continue
            lst = AUTO_SLOW_BUF.get(ch.id)
            base_slow = (C.CHANNEL_SPECS.get(ch.name, (None, 0))[1] or 0)
            target = base_slow
            if lst:
                lst[:] = [t for t in lst if now - t <= 60]
                count = len(lst)
                for threshold, secs in C.AUTO_SLOW_RULES:  # تنازلي
                    if count >= threshold:
                        target = max(base_slow, secs)
                        break
            try:
                if ch.slowmode_delay != target:
                    await ch.edit(slowmode_delay=target,
                                  reason=f"auto slowmode → {target}s")
            except Exception:
                pass


@auto_slow_task.before_loop
async def _before_auto_slow():
    await bot.wait_until_ready()


# ══════════════════════ نظام الدعوات الشخصي المخصّص حسب الرتب (🎟️・𝗜𝗻𝘃𝗶𝘁𝗲𝘀-الدعوات) ══════════════════════
_INV_BTN_CD: dict[tuple[int, int, str], float] = {}


def _invite_btn_cd(guild_id: int, user_id: int, sec: float = 5.0, action: str = "any") -> float:
    now = time.time()
    key = (guild_id, user_id, action)
    last = _INV_BTN_CD.get(key, 0.0)
    if now - last < sec:
        return round(sec - (now - last), 1)
    _INV_BTN_CD[key] = now
    return 0.0


def _invite_tier_for_member(guild: discord.Guild, member: discord.Member | discord.abc.User | None) -> str:
    """يحدد فئة وتصميم بطاقة الدعوة حسب أعلى رتبة يملكها العضو في السيرفر."""
    if member is None or getattr(member, "bot", False):
        return "member"
    if member.id in C.OWNER_IDS or member.id == guild.owner_id:
        return "founder"
    m = member if isinstance(member, discord.Member) else guild.get_member(member.id)
    if m is None:
        return "member"
    fr = _trusted_staff_role(guild, C.FOUNDER_ROLE)
    if fr and fr in m.roles:
        return "founder"
    if staff_level(m) >= 2:
        return "staff"
    is_st = _db.execute(
        "SELECT 1 FROM streamers WHERE guild_id=? AND user_id=?",
        (guild.id, m.id)).fetchone()
    sr = get_role(guild, C.STREAMER_ROLE)
    if is_st or (sr and sr in m.roles):
        return "streamer"
    for r_const, t_key in (
        (C.VIP_ROLE, "vip"),
        (C.PRINCESS_ROLE, "ladies"),
        (C.CLAN_ROLE, "clan"),
        (C.LEGEND_ROLE, "legend"),
        (C.BROTHER_ROLE, "brother"),
        (C.VETERAN_ROLE, "brother"),
        (C.ACTIVE_ROLE, "brother"),
    ):
        r = get_role(guild, r_const)
        if r and r in m.roles:
            return t_key
    return "member"


def _get_personal_invite_row(guild_id: int, user_id: int) -> dict | None:
    row = _db.execute(
        "SELECT guild_id, user_id, code, message_id, channel_id, tier, "
        "total_joins, real_joins, left_joins, fake_joins, milestone_awarded, created_at, updated_at "
        "FROM personal_invites WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)).fetchone()
    if not row:
        return None
    keys = ("guild_id", "user_id", "code", "message_id", "channel_id", "tier",
            "total_joins", "real_joins", "left_joins", "fake_joins",
            "milestone_awarded", "created_at", "updated_at")
    return dict(zip(keys, row, strict=False))


def _invite_target_channel(guild: discord.Guild) -> discord.TextChannel | None:
    # توجيه الداخلين من رابط الدعوة مباشرة إلى القوانين/التفعيل (القناتين الوحيدتين الظاهرتين للغرباء!)
    for nm in (C.CH_RULES, C.CH_VERIFY, C.CH_WELCOME, C.CH_CHAT):
        ch = find_text_channel(guild, nm)
        if ch is not None and ch.permissions_for(guild.me).create_instant_invite:
            return ch
    for ch in guild.text_channels:
        if ch.permissions_for(guild.me).create_instant_invite:
            return ch
    return None


async def _ensure_personal_invite(guild: discord.Guild, member: discord.Member) -> tuple[dict | None, str | None]:
    """يجلب أو ينشئ رابط دعوة دائم خاص بالعضو ويحفظه في SQLite و invite_cache."""
    tier = _invite_tier_for_member(guild, member)
    existing = _get_personal_invite_row(guild.id, member.id)
    now = time.time()

    # التحقق من صلاحية الرابط المحفوظ حاليًا في ديسكورد
    active_codes: dict[str, discord.Invite] = {}
    try:
        for inv in await guild.invites():
            active_codes[inv.code] = inv
    except Exception:
        pass

    if existing and existing["code"] in active_codes:
        cur_inv = active_codes[existing["code"]]
        # نتحقق أن الرابط الشخصي المحفوظ دائم فعلًا (لا ينتهي وبلا حد استخدامات)؛
        # لو كان رابطًا قديمًا مؤقتًا أو محدودًا، نجدّده تلقائيًا برابط دائم لا ينتهي!
        is_permanent = (getattr(cur_inv, "max_age", 0) == 0 and getattr(cur_inv, "max_uses", 0) == 0)
        if is_permanent:
            if existing["tier"] != tier:
                _db.execute(
                    "UPDATE personal_invites SET tier=?, updated_at=? WHERE guild_id=? AND user_id=?",
                    (tier, now, guild.id, member.id))
                _db.commit()
                existing["tier"] = tier
                existing["updated_at"] = now
            return existing, None

    target = _invite_target_channel(guild)
    if target is None:
        return None, "❌ لا توجد قناة متاحة لصلاحية إنشاء رابط الدعوة — تأكد من صلاحية `Create Invite` للبوت."
    try:
        inv = await target.create_invite(
            max_age=0, max_uses=0, temporary=False, unique=True,
            reason=f"Personal permanent invite for {member} ({member.id})")
    except Exception as ex:
        return None, f"❌ تعذر إنشاء رابط الدعوة الشخصي: {ex}"

    old_total = existing["total_joins"] if existing else 0
    old_real = existing["real_joins"] if existing else 0
    old_left = existing["left_joins"] if existing else 0
    old_fake = existing["fake_joins"] if existing else 0
    old_msg = existing["message_id"] if existing else 0
    old_ch = existing["channel_id"] if existing else 0
    old_ms = existing["milestone_awarded"] if existing else 0
    old_cr = existing["created_at"] if (existing and existing["created_at"]) else now

    # استيراد أي دعوات سابقة مسجلة في invite_stats لأول مرة
    if existing is None:
        prev = _db.execute(
            "SELECT uses FROM invite_stats WHERE guild_id=? AND user_id=?",
            (guild.id, member.id)).fetchone()
        if prev and prev[0] > 0:
            old_total = old_real = int(prev[0])

    _db.execute(
        "INSERT OR REPLACE INTO personal_invites "
        "(guild_id, user_id, code, message_id, channel_id, tier, "
        "total_joins, real_joins, left_joins, fake_joins, milestone_awarded, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (guild.id, member.id, inv.code, old_msg, old_ch, tier,
         old_total, old_real, old_left, old_fake, old_ms, old_cr, now))
    _db.execute(
        "INSERT OR REPLACE INTO invite_cache (guild_id, code, uses, inviter_id) VALUES (?,?,?,?)",
        (guild.id, inv.code, inv.uses or 0, member.id))
    _db.commit()
    return _get_personal_invite_row(guild.id, member.id), None


async def _create_timed_personal_invite(
    guild: discord.Guild, member: discord.Member, duration_key: str = "permanent"
) -> tuple[str | None, str | None]:
    """ينشئ رابط دعوة بالمدة المختارة (والافتراضي دائمًا الرابط الشخصي الدائم لا ينتهي) ويسجّله باسم العضو في التتبع."""
    if duration_key == "permanent" or duration_key not in C.INVITE_DURATION_OPTIONS:
        row, err = await _ensure_personal_invite(guild, member)
        return (row["code"], None) if (row and not err) else (None, err)
    max_age, max_uses, _, _, _ = C.INVITE_DURATION_OPTIONS[duration_key]
    target = _invite_target_channel(guild)
    if target is None:
        return None, "❌ لا توجد قناة متاحة لصلاحية إنشاء رابط الدعوة."
    try:
        inv = await target.create_invite(
            max_age=max_age, max_uses=max_uses, temporary=False, unique=True,
            reason=f"Timed invite ({duration_key}) for {member} ({member.id})")
    except Exception as ex:
        return None, f"❌ تعذر إنشاء رابط الدعوة المؤقت: {ex}"
    _db.execute(
        "INSERT OR REPLACE INTO invite_cache (guild_id, code, uses, inviter_id) VALUES (?,?,?,?)",
        (guild.id, inv.code, inv.uses or 0, member.id))
    _db.commit()
    return inv.code, None


def _invite_share_text(
    member: discord.Member, code: str, tier_key: str, *,
    lang: str = "ar", duration_key: str = "permanent"
) -> str:
    """رسالة دعوة احترافية جاهزة للنسخ والمشاركة تحترم اتجاه الكتابة بدقة 100%:
    - lang='ar'   : عربي خالص RTL (كل سطر مثبّت بـ RLM والمقاطع الإنجليزية معزولة بـ LRI..PDI)
    - lang='en'   : إنجليزي خالص LTR (كل سطر مثبّت بـ LRM وأي اسم عربي معزول بـ RLI..PDI)
    - lang='both' : قسمان منفصلان تمامًا (عربي RTL فوق + فاصل + إنجليزي LTR تحت)
    مع ذكر صلاحية الرابط بوضوح صريح (دائم لا ينتهي ♾️ افتراضيًا أو المدة المختارة)."""
    meta = C.INVITE_TIERS.get(tier_key, C.INVITE_TIERS["member"])
    dur = C.INVITE_DURATION_OPTIONS.get(duration_key, C.INVITE_DURATION_OPTIONS["permanent"])
    _, _, dur_ar, dur_en, _ = dur
    name = member.display_name
    msg_ar = meta["msg_ar"].format(name=name)
    msg_en = meta["msg_en"].format(name=name)
    url = f"https://discord.gg/{code}"

    cta_ar = (
        "🔗 **انضم مباشرة من الرابط ده (مخصّص لدعوة شخص واحد فقط):**"
        if duration_key == "1use"
        else ("🔗 **انضم في أي وقت وابعته لأصحابك كمان:**"
              if duration_key == "permanent"
              else "🔗 **انضم مباشرة قبل انتهاء صلاحية الرابط:**")
    )
    cta_en = (
        "🔗 **Join directly (single-use personal link):**"
        if duration_key == "1use"
        else ("🔗 **Join anytime & share with your friends:**"
              if duration_key == "permanent"
              else "🔗 **Join directly before it expires:**")
    )

    ar_block = C.bidi_fix(
        f"{meta['emoji']} **━━━ دعوة خاصة إلى سيرفر {C.SERVER_NAME_PLAIN} ━━━** {meta['emoji']}\n"
        f"✦ **من:** {name}  •  **الفئة:** {meta['label_ar']}\n\n"
        f"💬 {msg_ar}\n\n"
        f"🎯 **إيه اللي مستنيك جوّه السيرفر؟**\n"
        f"◈ مجتمع عربي وعالمي راقٍ ومحمي بالكامل 24/7\n"
        f"◈ رومات صوتية ذكية للألعاب والسكوادات بضغطة زر\n"
        f"◈ سلّم ترقيات تلقائي ومكافآت يومية وفعاليات مستمرة\n\n"
        f"⏳ **صلاحية الرابط:** {dur_ar}\n"
        f"{cta_ar}",
        force_dir="rtl",
    )

    en_block = C.bidi_fix(
        f"{meta['emoji']} **━━━ {meta['badge_en']} ━━━** {meta['emoji']}\n"
        f"✦ **From:** {name}  •  **Server:** {C.SERVER_NAME_PLAIN}\n\n"
        f"💬 {msg_en}\n\n"
        f"🎯 **What awaits you inside?**\n"
        f"• Active, friendly & 24/7 protected AR/EN community\n"
        f"• One-click smart voice & gaming rooms for your squad\n"
        f"• Auto-leveling ladder (Gamer → Legend), daily rewards & events\n\n"
        f"⏳ **Link Validity:** {dur_en}\n"
        f"{cta_en}",
        force_dir="ltr",
    )

    # Keep the raw URL on its own line with no invisible bidi control, so it can be selected and copied cleanly.
    link_ar = f"🔗 **رابط الدعوة المباشر للنسخ:**\n{url}"
    link_en = f"🔗 **Direct invite link (copy this):**\n{url}"
    if lang == "en":
        return f"{en_block}\n\n{link_en}"
    if lang == "both":
        return f"{ar_block}\n\n━━━━━━━━━━━━━━━━━━━━\n\n{en_block}\n\n{link_ar}"
    return f"{ar_block}\n\n{link_ar}"


def _invite_card_embed(member: discord.Member, row: dict, tier_key: str,
                        duration_key: str = "permanent") -> discord.Embed:
    """بطاقة الدعوة الشخصية بتقسيم واضح للرسالة والرابط والإحصاءات."""
    meta = C.INVITE_TIERS.get(tier_key, C.INVITE_TIERS["member"])
    duration = C.INVITE_DURATION_OPTIONS.get(
        duration_key, C.INVITE_DURATION_OPTIONS["permanent"])
    code = row["code"]
    url = f"https://discord.gg/{code}"
    title = meta["title_tpl"].format(name=member.display_name)[:256]
    msg_ar = meta["msg_ar"].format(name=member.display_name)
    msg_en = meta["msg_en"].format(name=member.display_name)
    fake_part = f"\n⚠️ دعوات مشبوهة: **`{row['fake_joins']}`**" if row.get("fake_joins", 0) > 0 else ""

    e = discord.Embed(
        title=title,
        description=C.bilingual_text(msg_ar, msg_en),
        color=meta["color"],
        timestamp=discord.utils.utcnow(),
    )
    e.add_field(
        name="🔗 رابطك | YOUR INVITE LINK",
        value=(
            f"[افتح الرابط | Open link]({url})\n"
            f"نسخ مباشر | Copy: `{url}`\n"
            f"⏳ الصلاحية: {duration[2]}\n"
            f"⏳ Validity: {duration[3]}"
        ),
        inline=False,
    )
    e.add_field(
        name="📊 الإحصاءات | INVITE STATS",
        value=(
            f"✅ دعوات حقيقية: **`{row['real_joins']}`**\n"
            f"📥 إجمالي الانضمامات: **`{row['total_joins']}`**\n"
            f"🚪 غادروا السيرفر: **`{row['left_joins']}`**{fake_part}"
        ),
        inline=False,
    )
    e.add_field(
        name="🎁 مكافأة الفئة | TIER PERK",
        value=(
            f"{meta['perks_ar']}\n"
            f"*{meta['label_en']} • +{meta['xp']} XP per eligible invite.*"
        ),
        inline=False,
    )
    e.set_footer(text=f"{C.SERVER_NAME} • يتحدّث تلقائيًا مع كل دعوة أو ترقية رتبة | Auto-updated")
    return C.bidi_fix_embed(e)


def _sync_personal_invite_tier(
    guild: discord.Guild, member: discord.Member, row: dict,
) -> str:
    """يحدّث ثيم البطاقة في قاعدة البيانات فقط؛ لا ينشر أي بيانات شخصية في قناة عامة."""
    tier_key = _invite_tier_for_member(guild, member)
    if tier_key != row.get("tier"):
        _db.execute(
            "UPDATE personal_invites SET tier=?, updated_at=? WHERE guild_id=? AND user_id=?",
            (tier_key, time.time(), guild.id, member.id))
        _db.commit()
        row["tier"] = tier_key
    return tier_key


def invite_hub_panel_embed() -> discord.Embed:
    """لوحة مختصرة وواضحة: تعليمات، مكافآت، وقواعد العدّ في أقسام منفصلة."""
    e = discord.Embed(
        title="🎟️ بوابة الدعوات | INVITE HUB",
        description=C.bilingual_text(
            "أنشئ بطاقة دعوة مخصّصة لرتبتك. رابطك وصورتك وإحصاءاتك تظهر لك وحدك في رد خاص؛ الرابط الافتراضي دائم وبلا حد استخدامات.",
            "Create a tier-styled invite card. Your link, image, and stats are private to you in an ephemeral reply; the default link never expires and has unlimited uses.",
        ),
        color=0xFFB830,
    )
    e.add_field(
        name="🎁 مكافآت الدعوات | INVITE MILESTONES",
        value=(
            "**5 دعوات**  →  `+300 XP`\n"
            "**15 دعوة** →  `+900 XP`\n"
            "**30 دعوة** →  `+2,000 XP`"
        ),
        inline=False,
    )
    e.add_field(
        name="🛡️ احتساب عادل | FAIR COUNTING",
        value=(
            "الحسابات الأحدث من 3 أيام وإعادة الانضمام لا تُحتسب.\n"
            "Accounts under 3 days and re-joins are excluded."
        ),
        inline=False,
    )
    e.set_footer(text="🎟️ اضغط «بطاقتي» للبدء • Press “My Card” to begin")
    return C.bidi_fix_embed(e)


class _InviteDurationSelect(discord.ui.Select):
    """قائمة اختيار مدة رابط الدعوة — الافتراضي والمرجّح دائمًا ♾️ دائم لا ينتهي."""
    def __init__(self, current_key: str = "permanent"):
        opts = []
        for k, (_age, _uses, lbl_ar, lbl_en, _) in C.INVITE_DURATION_OPTIONS.items():
            opts.append(discord.SelectOption(
                label=lbl_ar[:100],
                value=k,
                description=lbl_en[:100],
                default=(k == current_key),
            ))
        super().__init__(
            placeholder="♾️ اختر مدة الرابط (المرجّح: دائم لا ينتهي) | Link Duration",
            options=opts, min_values=1, max_values=1, row=1,
        )

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if not isinstance(view, InviteShareToolsView):
            return
        await view.switch_duration(interaction, self.values[0])


class InviteShareToolsView(_SafeView):
    """أدوات تخصيص الرسالة الجاهزة للدعوة: تبديل اللغة/الاتجاه (عربي RTL / إنجليزي LTR / ثنائي) + اختيار المدة (الافتراضي دائم ∞)."""
    def __init__(self, owner_id: int, code: str, tier_key: str,
                 lang: str = "ar", duration_key: str = "permanent",
                 header_note: str = "", invite_stats: dict | None = None):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.code = code
        self.tier_key = tier_key
        self.lang = lang
        self.duration_key = duration_key
        self.header_note = header_note
        self.invite_stats = dict(invite_stats or {})
        self._refresh_styles()
        self.add_item(_InviteDurationSelect(current_key=duration_key))

    def _refresh_styles(self):
        for item in self.children:
            cid = getattr(item, "custom_id", "")
            if cid == "inv_lang_ar":
                item.style = discord.ButtonStyle.success if self.lang == "ar" else discord.ButtonStyle.secondary
            elif cid == "inv_lang_en":
                item.style = discord.ButtonStyle.success if self.lang == "en" else discord.ButtonStyle.secondary
            elif cid == "inv_lang_both":
                item.style = discord.ButtonStyle.success if self.lang == "both" else discord.ButtonStyle.secondary

    def _build_content(self, member: discord.Member) -> str:
        share = _invite_share_text(
            member, self.code, self.tier_key,
            lang=self.lang, duration_key=self.duration_key)
        lang_hint = {
            "ar": "🇸🇦 **نسخة عربية جاهزة للنسخ (اتجاه RTL من اليمين لليسار):**",
            "en": "🇬🇧 **Ready-to-Copy English Message (LTR Left-to-Right):**",
            "both": "🌍 **نسخة ثنائية مفصولة الاتجاه (عربي RTL + إنجليزي LTR):**",
        }.get(self.lang, "📋 **الرسالة الجاهزة للنسخ:**")
        top = (self.header_note + "\n\n") if self.header_note else ""
        return C.bidi_fix(f"{top}{lang_hint}") + "\n\n" + share

    async def _update_view(self, interaction: discord.Interaction):
        member = interaction.user
        if getattr(member, "id", None) != self.owner_id:
            return await interaction.response.send_message("❌ هذه الأداة خاصة بصاحب الطلب فقط.", ephemeral=True)
        new_view = InviteShareToolsView(
            self.owner_id, self.code, self.tier_key,
            lang=self.lang, duration_key=self.duration_key,
            header_note=self.header_note, invite_stats=self.invite_stats)
        await interaction.response.edit_message(content=new_view._build_content(member), view=new_view)

    async def switch_duration(self, interaction: discord.Interaction, new_dur: str):
        member = interaction.user
        if interaction.guild is None or getattr(member, "id", None) != self.owner_id:
            return await interaction.response.send_message("❌ هذه الأداة خاصة بصاحب الطلب فقط.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        code, err = await _create_timed_personal_invite(interaction.guild, member, new_dur)
        if err or not code:
            return await interaction.followup.send(err or "❌ تعذر تحديث مدة الرابط.", ephemeral=True)

        self.code = code
        self.duration_key = new_dur
        stats = {
            "code": code,
            "real_joins": int(self.invite_stats.get("real_joins", 0)),
            "total_joins": int(self.invite_stats.get("total_joins", 0)),
            "left_joins": int(self.invite_stats.get("left_joins", 0)),
            "fake_joins": int(self.invite_stats.get("fake_joins", 0)),
        }
        new_view = InviteShareToolsView(
            self.owner_id, code, self.tier_key,
            lang=self.lang, duration_key=new_dur,
            header_note=self.header_note, invite_stats=self.invite_stats)
        embed = _invite_card_embed(member, stats, self.tier_key, duration_key=new_dur)
        filename = f"my_invite_{member.id}.png"
        image_bytes = None
        try:
            image = await make_invite_card(
                member, self.tier_key, code,
                real_joins=stats["real_joins"], total_joins=stats["total_joins"],
                duration_key=new_dur,
            )
            if image is not None:
                image_bytes = image.getvalue()
        except Exception as ex:
            log.warning("تعذّر تحديث صورة الدعوة المؤقتة للعضو %s: %s", member.id, ex)
        if image_bytes is not None:
            embed.set_image(url=f"attachment://{filename}")
        attachments = [discord.File(io.BytesIO(image_bytes), filename=filename)] if image_bytes else []
        try:
            await interaction.edit_original_response(
                content=new_view._build_content(member), embed=embed,
                attachments=attachments, view=new_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as ex:
            log.warning("تعذّر تحديث رسالة الدعوة الخاصة للعضو %s: %s", member.id, ex)
            fallback_file = discord.File(io.BytesIO(image_bytes), filename=filename) if image_bytes else None
            await interaction.followup.send(
                content=new_view._build_content(member), embed=embed,
                file=fallback_file, view=new_view, ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @discord.ui.button(label="🇸🇦 عربي (RTL)", style=discord.ButtonStyle.success,
                       custom_id="inv_lang_ar", row=0)
    async def btn_ar(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.lang = "ar"
        await self._update_view(interaction)

    @discord.ui.button(label="🇬🇧 English (LTR)", style=discord.ButtonStyle.secondary,
                       custom_id="inv_lang_en", row=0)
    async def btn_en(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.lang = "en"
        await self._update_view(interaction)

    @discord.ui.button(label="🌍 ثنائي (AR + EN)", style=discord.ButtonStyle.secondary,
                       custom_id="inv_lang_both", row=0)
    async def btn_both(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.lang = "both"
        await self._update_view(interaction)

    @discord.ui.button(label="🔗 الرابط فقط للنسخ | Copy Link", style=discord.ButtonStyle.primary,
                       custom_id="inv_copy_link", row=2)
    async def copy_link_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        member_id = getattr(interaction.user, "id", None)
        if member_id != self.owner_id:
            return await interaction.response.send_message(
                "❌ رابط الدعوة خاص بصاحب البطاقة فقط.", ephemeral=True)
        url = f"https://discord.gg/{self.code}"
        await interaction.response.send_message(
            f"🔗 **رابط دعوتك فقط — اضغط مطولًا أو حدّده لنسخه:**\n```{url}```",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def _send_private_invite_card(
    interaction: discord.Interaction, row: dict, *, header_note: str = "",
    lang: str = "ar", duration_key: str = "permanent",
):
    """يرسل بطاقة الصورة والرابط والإحصاءات لصاحبها فقط عبر رد ephemeral."""
    member = interaction.user
    if interaction.guild is None or not isinstance(getattr(member, "id", None), int):
        return
    tier_key = _sync_personal_invite_tier(interaction.guild, member, row)
    embed = _invite_card_embed(member, row, tier_key, duration_key=duration_key)
    filename = f"my_invite_{member.id}.png"
    file = None
    try:
        image = await make_invite_card(
            member, tier_key, row["code"],
            real_joins=row["real_joins"], total_joins=row["total_joins"],
            duration_key=duration_key,
        )
    except Exception as ex:
        log.warning("تعذر رسم بطاقة الدعوة الخاصة للعضو %s: %s", member.id, ex)
        image = None
    if image is not None:
        image.seek(0)
        embed.set_image(url=f"attachment://{filename}")
        file = discord.File(image, filename=filename)

    tools = InviteShareToolsView(
        member.id, row["code"], tier_key,
        lang=lang, duration_key=duration_key, header_note=header_note,
        invite_stats=row,
    )
    await interaction.followup.send(
        content=tools._build_content(member),
        embed=embed,
        file=file,
        view=tools,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


class InviteHubView(_SafeView):
    """لوحة أزرار بوابة الدعوات الدائمة (4 أزرار نظيفة)."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🎟️ بطاقة ورابط دعوتي | My Card",
                       style=discord.ButtonStyle.success, custom_id="inv_hub_mine")
    async def my_card_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        wait = _invite_btn_cd(interaction.guild.id, interaction.user.id, 5.0, action="mine")
        if wait > 0:
            return await interaction.response.send_message(
                f"⏳ انتظر {wait}ث قبل المحاولة مرة أخرى.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        row, err = await _ensure_personal_invite(interaction.guild, interaction.user)
        if err or row is None:
            return await interaction.followup.send(err or "❌ تعذر إنشاء رابط الدعوة.", ephemeral=True)
        tier = _invite_tier_for_member(interaction.guild, interaction.user)
        meta = C.INVITE_TIERS.get(tier, C.INVITE_TIERS["member"])
        header = (
            f"🔒 **هذه بطاقتك الخاصة — لا تظهر لبقية الأعضاء.** ({meta['emoji']} {meta['label_ar']})\n"
            "♾️ رابط دائم بلا انتهاء واستخدامات غير محدودة؛ يمكنك تغيير اللغة أو المدة من الأزرار.\n"
            f"📊 إحصاءاتك: ✅ فعلي `{row['real_joins']}` • 📥 إجمالي `{row['total_joins']}` • 🚪 غادر `{row['left_joins']}`"
        )
        await _send_private_invite_card(interaction, row, header_note=header)

    @discord.ui.button(label="📋 شارك بطاقتي | Share Copy",
                       style=discord.ButtonStyle.primary, custom_id="inv_hub_copy")
    async def share_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        wait = _invite_btn_cd(interaction.guild.id, interaction.user.id, 4.0, action="copy")
        if wait > 0:
            return await interaction.response.send_message(
                f"⏳ انتظر {wait}ث قبل المحاولة مرة أخرى.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        row, err = await _ensure_personal_invite(interaction.guild, interaction.user)
        if err or row is None:
            return await interaction.followup.send(err or "❌ تعذر جلب رابط الدعوة.", ephemeral=True)
        header = (
            "🔒 **كل ما يلي ظاهر لك وحدك.** الرسالة الكاملة والرابط جاهزان للنسخ؛ "
            "استخدم زر «الرابط فقط» أو اضغط مطولًا على النص لنسخه."
        )
        await _send_private_invite_card(interaction, row, header_note=header)

    @discord.ui.button(label="🔄 حدّث رتبتي وعدّادي | Sync",
                       style=discord.ButtonStyle.secondary, custom_id="inv_hub_refresh")
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        wait = _invite_btn_cd(interaction.guild.id, interaction.user.id, 5.0, action="refresh")
        if wait > 0:
            return await interaction.response.send_message(
                f"⏳ انتظر {wait}ث قبل التحديث مرة أخرى.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        row, err = await _ensure_personal_invite(interaction.guild, interaction.user)
        if err or row is None:
            return await interaction.followup.send(err or "❌ تعذر تحديث البطاقة.", ephemeral=True)
        tier = _invite_tier_for_member(interaction.guild, interaction.user)
        meta = C.INVITE_TIERS.get(tier, C.INVITE_TIERS["member"])
        header = (
            f"🔄 **بيانات بطاقتك الخاصة محدّثة.** الثيم: {meta['emoji']} {meta['label_ar']} "
            f"(`{meta['label_en']}`). الإحصاءات أدناه لك وحدك."
        )
        await _send_private_invite_card(interaction, row, header_note=header)

    @discord.ui.button(label="🏆 ترتيبي | My Rank",
                       style=discord.ButtonStyle.secondary, custom_id="inv_hub_top")
    async def top_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        gid, uid = interaction.guild.id, interaction.user.id
        own = _db.execute(
            "SELECT real_joins, total_joins, left_joins, fake_joins, tier "
            "FROM personal_invites WHERE guild_id=? AND user_id=?",
            (gid, uid),
        ).fetchone()
        if own is not None:
            real_n, total_n, left_n, fake_n, tier_key = own
            rank_n = _db.execute(
                "SELECT COUNT(*) FROM personal_invites WHERE guild_id=? "
                "AND (real_joins > 0 OR total_joins > 0) AND ("
                "real_joins > ? OR (real_joins=? AND total_joins>?) OR "
                "(real_joins=? AND total_joins=? AND user_id<?))",
                (gid, real_n, real_n, total_n, real_n, total_n, uid),
            ).fetchone()[0] + 1
        else:
            old = _db.execute(
                "SELECT uses FROM invite_stats WHERE guild_id=? AND user_id=?",
                (gid, uid),
            ).fetchone()
            real_n = total_n = int(old[0]) if old else 0
            left_n = fake_n = 0
            tier_key = _invite_tier_for_member(interaction.guild, interaction.user)
            if real_n:
                rank_n = _db.execute(
                    "SELECT COUNT(*) FROM invite_stats WHERE guild_id=? AND "
                    "(uses>? OR (uses=? AND user_id<?))",
                    (gid, real_n, real_n, uid),
                ).fetchone()[0] + 1
            else:
                rank_n = 0
        if not real_n and not total_n:
            return await interaction.response.send_message(
                "🔒 لا توجد دعوات مسجلة لك حتى الآن. اضغط «بطاقتي» للحصول على رابطك الخاص.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        meta = C.INVITE_TIERS.get(tier_key, C.INVITE_TIERS["member"])
        embed = C.bidi_fix_embed(discord.Embed(
            title="🏆 ترتيب دعواتك الخاص | Your Private Invite Rank",
            description=(
                f"🔒 هذه النتيجة تخصك أنت فقط.\n"
                f"**ترتيبك:** #{rank_n}\n"
                f"**دعوات حقيقية:** `{real_n}` • **إجمالي:** `{total_n}`\n"
                f"**غادروا:** `{left_n}` • **مشبوهة:** `{fake_n}`\n"
                f"**ثيم بطاقتك:** {meta['emoji']} {meta['label_ar']}"
            ),
            color=meta["color"],
            timestamp=discord.utils.utcnow(),
        ))
        await interaction.response.send_message(
            embed=embed, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


@bot.tree.command(name="invites", description="🎟️ عرض رابطك وإحصاءات دعوتك الخاصة بك وحدك")
@app_commands.guild_only()
async def invites_cmd(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    target = interaction.user
    if not isinstance(target, discord.Member):
        return await interaction.response.send_message("العضو غير موجود.", ephemeral=True)
    row = _get_personal_invite_row(interaction.guild.id, target.id)
    tier = (_sync_personal_invite_tier(interaction.guild, target, row)
            if row is not None else _invite_tier_for_member(interaction.guild, target))
    meta = C.INVITE_TIERS.get(tier, C.INVITE_TIERS["member"])

    if row is None:
        old = _db.execute(
            "SELECT uses FROM invite_stats WHERE guild_id=? AND user_id=?",
            (interaction.guild.id, target.id)).fetchone()
        cnt = int(old[0]) if old else 0
        e = C.bidi_fix_embed(discord.Embed(
            title=f"🎟️ إحصائيات دعوات {target.display_name}",
            description=(
                f"🎨 **فئة البطاقة:** {meta['emoji']} {meta['label_ar']} (`{meta['label_en']}`)\n"
                f"📊 **إجمالي الدعوات المسجّلة:** **`{cnt}`**\n"
                f"💡 لم يتم إصدار بطاقة دعوة شخصية بعد — اذهب إلى روم **`{C.CH_INVITES}`** واضغط **«🎟️ بطاقة ورابط دعوتي»**!"
            ),
            color=meta["color"],
        ))
        return await interaction.response.send_message(
            embed=e, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    await interaction.response.defer(ephemeral=True, thinking=True)
    invited_by = _db.execute(
        "SELECT inviter_id FROM invite_members WHERE guild_id=? AND member_id=?",
        (interaction.guild.id, target.id)).fetchone()
    by_line = f"\n🤝 **دخل السيرفر بدعوة من:** <@{invited_by[0]}>" if invited_by else ""
    recent = _db.execute(
        "SELECT member_id, is_left, is_fake FROM invite_members "
        "WHERE guild_id=? AND inviter_id=? ORDER BY joined_at DESC LIMIT 8",
        (interaction.guild.id, target.id)).fetchall()
    rec_txt = ""
    if recent:
        parts = []
        for mid, lf, fk in recent:
            st = "🚪" if lf else ("⚠️" if fk else "✅")
            parts.append(f"{st} <@{mid}>")
        rec_txt = "\n\n**آخر من انضموا عبر رابطه:**\n" + " • ".join(parts)

    invite_url = f"https://discord.gg/{row['code']}"
    e = C.bidi_fix_embed(discord.Embed(
        title="🎟️ سجل دعواتك الخاصة",
        description=(
            f"🔗 **افتح رابط دعوتك:** [discord.gg/{row['code']}]({invite_url})\n"
            f"📋 **الرابط الكامل للنسخ:** `{invite_url}`\n"
            f"♾️ **صلاحية الرابط:** دائم لا ينتهي • استخدامات بلا حدود (`Never Expires • Unlimited`)\n"
            f"📊 **الدعوات:** ✅ فعلي **`{row['real_joins']}`** • 📥 إجمالي **`{row['total_joins']}`** • "
            f"🚪 غادر **`{row['left_joins']}`** • ⚠️ مشبوه **`{row['fake_joins']}`**\n"
            f"🎁 **مميزات رتبتك:** {meta['perks_ar']}"
            f"{by_line}{rec_txt}"
        ),
        color=meta["color"],
        timestamp=discord.utils.utcnow(),
    ))
    image_file = None
    try:
        image = await make_invite_card(
            target, tier, row["code"],
            real_joins=row["real_joins"], total_joins=row["total_joins"],
        )
    except Exception as ex:
        log.warning("تعذّر رسم بطاقة الدعوة الخاصة للعضو %s: %s", target.id, ex)
        image = None
    if image is not None:
        filename = f"my_invite_{target.id}.png"
        image.seek(0)
        e.set_image(url=f"attachment://{filename}")
        image_file = discord.File(image, filename=filename)
    tools = InviteShareToolsView(
        interaction.user.id, row["code"], tier,
        lang="ar", duration_key="permanent",
        header_note="🔒 **هذه بياناتك الخاصة.** الرسالة الكاملة والرابط جاهزان للنسخ من الأزرار.",
        invite_stats=row)
    return await interaction.followup.send(
        content=tools._build_content(interaction.user),
        embed=e, file=image_file, view=tools, ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none())


# ══════════════════════ تتبع الدعوات ══════════════════════
async def _refresh_invites(guild: discord.Guild):
    """يخزّن حالة كل الروابط (لحساب الدعوات عند الدخول) ويحفظ ملكية الروابط الشخصية والمؤقتة وينظّف المنتهي."""
    try:
        invites = await guild.invites()
    except Exception:
        return
    personal_map = dict(_db.execute(
        "SELECT code, user_id FROM personal_invites WHERE guild_id=?", (guild.id,)))
    cached_owners = dict(_db.execute(
        "SELECT code, inviter_id FROM invite_cache WHERE guild_id=?", (guild.id,)))
    active_set = {inv.code for inv in invites}
    bot_uid = bot.user.id if bot.user else 0
    for inv in invites:
        prev_owner = cached_owners.get(inv.code, 0)
        if prev_owner == bot_uid:
            prev_owner = 0
        owner_uid = personal_map.get(inv.code) or prev_owner or (inv.inviter.id if inv.inviter else 0)
        _db.execute("INSERT OR REPLACE INTO invite_cache "
                    "(guild_id, code, uses, inviter_id) VALUES (?,?,?,?)",
                    (guild.id, inv.code, inv.uses, owner_uid))
    # تنظيف الأكواد التي انتهت صلاحيتها أو تم حذفها من السيرفر
    for stale_c in list(cached_owners):
        if stale_c not in active_set:
            _db.execute("DELETE FROM invite_cache WHERE guild_id=? AND code=?", (guild.id, stale_c))
    _db.commit()


@bot.event
async def on_invite_create(invite: discord.Invite):
    """تحديث فوري لكاش الدعوات عند إنشاء أي رابط جديد (دائم أو مؤقت) لضمان دقة التتبع 100%."""
    if invite.guild is None:
        return
    try:
        # لا تستبدل صاحب الرابط لو كان محفوظًا بالفعل كرابط شخصي/مؤقت عبر البوت
        existing = _db.execute(
            "SELECT inviter_id FROM invite_cache WHERE guild_id=? AND code=?",
            (invite.guild.id, invite.code)).fetchone()
        if existing and existing[0]:
            return
        owner_uid = invite.inviter.id if invite.inviter else 0
        _db.execute(
            "INSERT OR REPLACE INTO invite_cache (guild_id, code, uses, inviter_id) VALUES (?,?,?,?)",
            (invite.guild.id, invite.code, invite.uses or 0, owner_uid))
        _db.commit()
    except Exception:
        pass


@bot.event
async def on_invite_delete(invite: discord.Invite):
    """إزالة فورية للروابط المحذوفة أو المنتهية من كاش الدعوات."""
    if invite.guild is None:
        return
    try:
        _db.execute("DELETE FROM invite_cache WHERE guild_id=? AND code=?",
                    (invite.guild.id, invite.code))
        _db.commit()
    except Exception:
        pass


async def _track_invite(member: discord.Member) -> tuple[discord.abc.User | None, str | None]:
    """يحدد أي رابط دعوة اتستخدم في دخول العضو (بما فيها الروابط الشخصية المنشأة عبر البوت)،
    يحدّث عدّاد الداعي وبطاقته المحفوظة ويمنح مكافآت الـ XP والـ Milestones مع حماية ضد الغش."""
    guild = member.guild
    try:
        fresh = await guild.invites()
    except Exception:
        return None, None
    cached_rows = _db.execute(
        "SELECT code, uses, inviter_id FROM invite_cache WHERE guild_id=?", (guild.id,)).fetchall()
    cached = {c: u for c, u, _ in cached_rows}
    cached_owners = {c: o for c, _, o in cached_rows}
    personal_map = dict(_db.execute(
        "SELECT code, user_id FROM personal_invites WHERE guild_id=?", (guild.id,)))
    bot_uid = bot.user.id if bot.user else 0

    best_code = None
    best_inv = None
    for inv in fresh:
        old = cached.get(inv.code)
        if old is not None and inv.uses > old:
            best_inv = inv
            best_code = inv.code
            break
        if old is None and inv.created_at and inv.uses > 0 and \
                (time.time() - inv.created_at.timestamp()) < 3600:
            best_inv = inv
            best_code = inv.code
            break

    fresh_codes = {inv.code for inv in fresh}
    # دعم الروابط ذات الاستخدام الواحد (1use) التي يحذفها ديسكورد فور دخول العضو
    if best_code is None:
        vanished = [c for c in cached if c not in fresh_codes and cached_owners.get(c, 0) not in (0, bot_uid)]
        if len(vanished) == 1:
            best_code = vanished[0]

    for inv in fresh:
        prev_o = cached_owners.get(inv.code, 0)
        if prev_o == bot_uid:
            prev_o = 0
        owner_uid_c = personal_map.get(inv.code) or prev_o or (inv.inviter.id if inv.inviter else 0)
        _db.execute("INSERT OR REPLACE INTO invite_cache "
                    "(guild_id, code, uses, inviter_id) VALUES (?,?,?,?)",
                    (guild.id, inv.code, inv.uses, owner_uid_c))
    for stale_c in list(cached):
        if stale_c not in fresh_codes:
            _db.execute("DELETE FROM invite_cache WHERE guild_id=? AND code=?", (guild.id, stale_c))
    _db.commit()

    if best_code is None:
        return None, None

    # تحديد صاحب الرابط الحقيقي: أولوية لجدول الروابط الشخصية ← ثم كاش الروابط المؤقتة ← ثم المنشئ المباشر
    prev_best_o = cached_owners.get(best_code, 0)
    if prev_best_o == bot_uid:
        prev_best_o = 0
    owner_uid = personal_map.get(best_code) or prev_best_o
    if not owner_uid and best_inv is not None and best_inv.inviter and not getattr(best_inv.inviter, "bot", False):
        owner_uid = best_inv.inviter.id
    if not owner_uid or owner_uid == member.id:
        return None, None

    inviter_obj: discord.abc.User | None = guild.get_member(owner_uid) or (best_inv.inviter if best_inv else None)
    if inviter_obj is None or (getattr(inviter_obj, "bot", False) and owner_uid != getattr(inviter_obj, "id", 0)):
        try:
            inviter_obj = await bot.fetch_user(owner_uid)
        except Exception:
            inviter_obj = None

    # حماية Anti-Cheat (rejoin / حساب جديد جدًا < 3 أيام)
    now = time.time()
    age_days = (discord.utils.utcnow() - member.created_at).days if member.created_at else 999
    is_fake = 1 if age_days < C.INVITE_MIN_ACCOUNT_AGE_DAYS else 0
    prev_join = _db.execute(
        "SELECT inviter_id, is_left, is_fake FROM invite_members WHERE guild_id=? AND member_id=?",
        (guild.id, member.id)).fetchone()

    award_bonus = False
    if prev_join is not None:
        # عضو عائد: لو كان غادر من قبل، نرجّعه للفعلي بدون تكرار مكافأة XP
        prev_inv_id, was_left, was_fake = prev_join
        if was_left:
            _db.execute(
                "UPDATE invite_members SET is_left=0, joined_at=? WHERE guild_id=? AND member_id=?",
                (now, guild.id, member.id))
            if not was_fake:
                _db.execute(
                    "UPDATE personal_invites SET real_joins=real_joins+1, left_joins=MAX(left_joins-1, 0), updated_at=? "
                    "WHERE guild_id=? AND user_id=?",
                    (now, guild.id, prev_inv_id))
            _db.commit()
    else:
        _db.execute(
            "INSERT INTO invite_members (guild_id, member_id, inviter_id, code, joined_at, is_left, is_fake) "
            "VALUES (?,?,?,?,?,0,?)",
            (guild.id, member.id, owner_uid, best_code, now, is_fake))
        _db.execute(
            "INSERT INTO invite_stats (guild_id, user_id, uses) VALUES (?,?,1) "
            "ON CONFLICT(guild_id, user_id) DO UPDATE SET uses=uses+1",
            (guild.id, owner_uid))
        if is_fake:
            _db.execute(
                "UPDATE personal_invites SET total_joins=total_joins+1, fake_joins=fake_joins+1, updated_at=? "
                "WHERE guild_id=? AND user_id=?",
                (now, guild.id, owner_uid))
        else:
            _db.execute(
                "UPDATE personal_invites SET total_joins=total_joins+1, real_joins=real_joins+1, updated_at=? "
                "WHERE guild_id=? AND user_id=?",
                (now, guild.id, owner_uid))
            award_bonus = True
        _db.commit()

    # منح مكافأة XP حسب رتبة الداعي مع إبقاء بيانات الرابط والإنجازات الخاصة في قاعدة البيانات/DM فقط
    inv_member = guild.get_member(owner_uid)
    tier_key = _invite_tier_for_member(guild, inv_member or inviter_obj)
    if inv_member is not None:
        if award_bonus:
            meta = C.INVITE_TIERS.get(tier_key, C.INVITE_TIERS["member"])
            try:
                await award_xp_async(guild, inv_member, int(meta.get("xp", 50)))
            except Exception:
                pass
            # فحص أهداف الدعوات (Milestones: 5 / 15 / 30)
            prow = _get_personal_invite_row(guild.id, owner_uid)
            if prow is not None:
                for target_n, bonus_xp, title_lbl in C.INVITE_MILESTONES:
                    if prow["real_joins"] >= target_n and prow["milestone_awarded"] < target_n:
                        _db.execute(
                            "UPDATE personal_invites SET milestone_awarded=? WHERE guild_id=? AND user_id=?",
                            (target_n, guild.id, owner_uid))
                        _db.commit()
                        try:
                            await award_xp_async(guild, inv_member, bonus_xp)
                            me_emb = C.bidi_fix_embed(discord.Embed(
                                title=f"🏆 إنجاز دعوات جديد — {title_lbl}",
                                description=(
                                    "🔒 إشعار خاص بصاحب البطاقة.\n"
                                    f"وصلت إلى **`{target_n}` دعوة حقيقية** وحصلت على مكافأة **`+{bonus_xp} XP`**!"
                                ),
                                color=meta["color"],
                            ))
                            await inv_member.send(
                                embed=me_emb,
                                allowed_mentions=discord.AllowedMentions.none(),
                            )
                        except Exception:
                            pass
    return inviter_obj, tier_key


# ══════════════════════ النسخ الاحتياطي اليومي + الصيانة الأسبوعية (M7 + S4) ══════════════════════
def _run_backup_and_compress_sync(dest: str, compress_gz: bool) -> bytes | None:
    """المسار القديم غير مشفّر؛ يبقى معطّلًا حتى تتوافر استعادة مشفّرة متحقق منها."""
    if not _LEGACY_PLAINTEXT_BACKUP_ENABLED:
        raise RuntimeError("Plaintext backup and retention cleanup are disabled")
    os.makedirs(C.BACKUP_DIR, exist_ok=True)
    _sqlite_backup_sync(dest)
    files = sorted(f for f in os.listdir(C.BACKUP_DIR) if f.endswith(".db"))
    for f in files[:-C.BACKUP_KEEP]:
        try:
            os.remove(os.path.join(C.BACKUP_DIR, f))
        except Exception:
            pass
    if not compress_gz:
        return None
    try:
        with open(dest, "rb") as fh:
            raw = fh.read()
        gz = gzip.compress(raw, compresslevel=6)
        return gz if len(gz) <= 7_500_000 else None
    except Exception:
        return None


@tasks.loop(hours=24)
async def daily_backup():
    """المسار القديم معطّل إلى حين وجود نسخة مشفّرة قابلة للاستعادة."""
    if not _LEGACY_PLAINTEXT_BACKUP_ENABLED:
        return
    try:
        now = C.now_cairo()
        stamp = now.strftime("%Y%m%d_%H%M%S")
        dest = os.path.join(C.BACKUP_DIR, f"clan_brothers_{stamp}.db")
        # S4: تنظيف السجلات المؤقتة الأقدم من 30 يومًا + تحسين فهارس SQLite بدون حظر
        cutoff_day = (now - timedelta(days=30)).strftime("%Y-%m-%d")
        try:
            _db.execute("DELETE FROM welcome_greets WHERE day_key < ?", (cutoff_day,))
            _db.execute("DELETE FROM gift_daily WHERE day_key < ?", (cutoff_day,))
            _db.execute("PRAGMA optimize")
            _db.commit()
        except Exception:
            pass

        # M7: تحديد هل أي سيرفر يحتاج النسخة الأسبوعية المضغوطة (.db.gz) اليوم
        wkey = now.strftime("%G-W%V")
        need_weekly = any(get_cfg(g.id).get("last_db_gz_week") != wkey for g in bot.guilds)
        gz_bytes = await asyncio.to_thread(_run_backup_and_compress_sync, dest, need_weekly)

        if need_weekly and gz_bytes:
            fname = f"clan_brothers_{stamp}.db.gz"
            for g in bot.guilds:
                if get_cfg(g.id).get("last_db_gz_week") == wkey:
                    continue
                log_ch = find_text_channel(g, C.CH_SERVER_LOG)
                if log_ch is None:
                    continue
                try:
                    await log_ch.send(
                        content=(f"🗄️ **نسخة احتياطية أسبوعية مضغوطة غير مشفّرة لقاعدة البيانات (`{wkey}`)**\n"
                                 f"-# الحجم المضغوط: `{len(gz_bytes) / 1024:.1f} KB` • احتفظ بها للاستعادة في أي وقت"),
                        file=discord.File(io.BytesIO(gz_bytes), filename=fname),
                        allowed_mentions=discord.AllowedMentions.none())
                    cfg_update(g.id, lambda d, _k=wkey: d.__setitem__("last_db_gz_week", _k))
                except Exception:
                    pass
    except Exception:
        pass


@daily_backup.before_loop
async def _before_backup():
    await bot.wait_until_ready()


# ══════════════════════ نجم الأسبوع / الشهر (MVP Card — هادئ بدون منشن جماعي) ══════════════════════
def _resolve_mvp_winner(guild: discord.Guild, period_kind: str, period_key: str) -> tuple[discord.Member | None, int]:
    """يرجع أعلى عضو (غير بوت) في الأسبوع أو الشهر المطلوب مع نقاطه."""
    if period_kind == "weekly":
        rows = _db.execute(
            "SELECT user_id, xp FROM xp_week WHERE guild_id=? AND week=? ORDER BY xp DESC LIMIT 15",
            (guild.id, period_key)).fetchall()
        # رجوع تلقائي لـ xp_month لو لم تتجمع بيانات xp_week بعد (مثلاً أول أسبوع بعد التحديث)
        if not rows:
            mkey = C.now_cairo().strftime("%Y-%m")
            rows = _db.execute(
                "SELECT user_id, xp FROM xp_month WHERE guild_id=? AND month=? ORDER BY xp DESC LIMIT 15",
                (guild.id, mkey)).fetchall()
    else:
        rows = _db.execute(
            "SELECT user_id, xp FROM xp_month WHERE guild_id=? AND month=? ORDER BY xp DESC LIMIT 15",
            (guild.id, period_key)).fetchall()
    if not rows:
        rows = _db.execute(
            "SELECT user_id, xp FROM xp WHERE guild_id=? ORDER BY xp DESC LIMIT 15",
            (guild.id,)).fetchall()
    for uid, pts in rows:
        if pts <= 0:
            continue
        m = guild.get_member(uid)
        if m is not None and not m.bot:
            return m, int(pts)
    return None, 0


_MVP_SEND_LEASE_SECONDS = 5 * 60
_MVP_HISTORY_SCAN_LIMIT = 1000


def _mvp_cfg_field(period_kind: str) -> str:
    return "last_monthly_mvp" if period_kind == "monthly" else "last_weekly_mvp"


def _mvp_period_label(period_kind: str, period_key: str) -> str:
    if period_kind == "weekly":
        week_start = datetime.strptime(f"{period_key}-1", "%G-W%V-%u")
        iso_year, iso_week, _ = week_start.isocalendar()
        return f"Week {iso_week} • {iso_year}"
    return datetime.strptime(period_key, "%Y-%m").strftime("%B %Y")


def _load_mvp_period_run(guild_id: int, period_kind: str, period_key: str):
    return _db.execute(
        "SELECT winner_id, points, status, announcement_channel_id, message_id, send_attempted_at, "
        "lease_until, reward_applied, legacy_reward_unknown, channel_resolution_required "
        "FROM mvp_period_runs "
        "WHERE guild_id=? AND period_kind=? AND period_key=?",
        (guild_id, period_kind, period_key),
    ).fetchone()


def _create_mvp_period_run(guild, channel, period_kind: str, period_key: str):
    row = _load_mvp_period_run(guild.id, period_kind, period_key)
    if row is not None:
        return row
    cfg_field = _mvp_cfg_field(period_kind)
    if get_cfg(guild.id).get(cfg_field) == period_key:
        return None
    winner, points = _resolve_mvp_winner(guild, period_kind, period_key)
    if winner is None:
        return None
    now_ts = time.time()
    _db.execute(
        "INSERT OR IGNORE INTO mvp_period_runs "
        "(guild_id, period_kind, period_key, winner_id, points, announcement_channel_id, "
        "status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (guild.id, period_kind, period_key, winner.id, int(points), int(channel.id), now_ts, now_ts),
    )
    _db.commit()
    return _load_mvp_period_run(guild.id, period_kind, period_key)


async def _find_mvp_period_message(
    guild, channel, marker: str, send_attempted_at,
    period_kind: str, period_key: str, period_label: str, *, allow_legacy: bool = False,
):
    history = getattr(channel, "history", None)
    if not callable(history):
        raise RuntimeError("announcement channel does not support history reconciliation")
    if send_attempted_at:
        after_ts = float(send_attempted_at) - 60
    elif period_kind == "weekly":
        period_start = datetime.strptime(f"{period_key}-1", "%G-W%V-%u").replace(tzinfo=C.BOT_TZ)
        after_ts = period_start.timestamp() - 60
    else:
        period_start = datetime.strptime(period_key, "%Y-%m").replace(tzinfo=C.BOT_TZ)
        after_ts = period_start.timestamp() - 60
    after = datetime.fromtimestamp(max(0, after_ts), tz=timezone.utc)
    expected_bot_id = getattr(getattr(guild, "me", None), "id", None)
    if expected_bot_id is None:
        expected_bot_id = getattr(getattr(bot, "user", None), "id", None)
    legacy_title = ("♛ نجم الشهر في كلان الأخوة ｜ Monthly MVP" if period_kind == "monthly"
                    else "⭐ نجم الأسبوع في كلان الأخوة ｜ Weekly MVP")
    scanned = 0
    async for message in history(limit=_MVP_HISTORY_SCAN_LIMIT, after=after):
        scanned += 1
        author_id = getattr(getattr(message, "author", None), "id", None)
        if expected_bot_id is not None and author_id != expected_bot_id:
            continue
        for embed in getattr(message, "embeds", ()) or ():
            footer = getattr(getattr(embed, "footer", None), "text", "") or ""
            if marker in footer:
                return message
            description = getattr(embed, "description", "") or ""
            title = getattr(embed, "title", "") or ""
            if (allow_legacy and "MVP Spotlight" in footer
                    and title == legacy_title and period_label in description
                    and "MVPREF:" not in footer):
                return message
    if scanned >= _MVP_HISTORY_SCAN_LIMIT:
        raise RuntimeError(
            "MVP history scan safety limit reached; refusing to assume no prior announcement")
    return None


async def _process_mvp_period(guild, channel, period_kind: str, period_key: str, period_label: str):
    row = _create_mvp_period_run(guild, channel, period_kind, period_key)
    if row is None:
        return
    (winner_id, points, status, announcement_channel_id, message_id,
     send_attempted_at, lease_until, reward_applied, legacy_reward_unknown,
     channel_resolution_required) = row
    cfg_field = _mvp_cfg_field(period_kind)
    if status == "done":
        if get_cfg(guild.id).get(cfg_field) != period_key:
            cfg_update(guild.id, lambda data: data.__setitem__(cfg_field, period_key))
        return

    if status in ("pending", "sending"):
        stored_channel_id = int(announcement_channel_id or 0)
        if stored_channel_id <= 0:
            if status == "pending" and send_attempted_at is None:
                current_channel_id = getattr(channel, "id", None)
                if not current_channel_id:
                    log.error(
                        "MVP cannot bind an unattempted legacy run without a current channel "
                        "guild=%s kind=%s key=%s; refusing send",
                        guild.id, period_kind, period_key)
                    return
                now_ts = time.time()
                bound = _db.execute(
                    "UPDATE mvp_period_runs SET announcement_channel_id=?, "
                    "channel_resolution_required=0, updated_at=? "
                    "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='pending' "
                    "AND send_attempted_at IS NULL AND COALESCE(announcement_channel_id, 0)<=0",
                    (int(current_channel_id), now_ts, guild.id, period_kind, period_key),
                )
                _db.commit()
                if bound.rowcount != 1:
                    return
                stored_channel_id = int(current_channel_id)
                announcement_channel_id = stored_channel_id
                channel_resolution_required = 0
            else:
                log.error(
                    "MVP manual reconciliation required: legacy run has no known announcement "
                    "channel and may already have been sent guild=%s kind=%s key=%s status=%s "
                    "send_attempted_at=%s; refusing fetch or resend",
                    guild.id, period_kind, period_key, status, send_attempted_at)
                return
        if getattr(channel, "id", None) != stored_channel_id:
            original_channel = guild.get_channel(stored_channel_id)
            if original_channel is None:
                original_channel = bot.get_channel(stored_channel_id)
            if original_channel is None:
                try:
                    original_channel = await bot.fetch_channel(stored_channel_id)
                except Exception:
                    log.exception(
                        "MVP original announcement channel unavailable guild=%s channel=%s; refusing reroute",
                        guild.id, stored_channel_id)
                    return
            channel = original_channel
        if channel_resolution_required:
            _db.execute(
                "UPDATE mvp_period_runs SET channel_resolution_required=0, updated_at=? "
                "WHERE guild_id=? AND period_kind=? AND period_key=? "
                "AND status IN ('pending', 'sending') AND channel_resolution_required=1 "
                "AND announcement_channel_id=?",
                (time.time(), guild.id, period_kind, period_key, stored_channel_id),
            )
            _db.commit()
        try:
            permissions = channel.permissions_for(guild.me)
        except Exception:
            log.exception("MVP channel permissions unavailable guild=%s channel=%s",
                          guild.id, stored_channel_id)
            return
        history_permissions = ("view_channel", "read_message_history")
        if not all(getattr(permissions, name, False) for name in history_permissions):
            log.error("MVP channel lacks history permissions guild=%s channel=%s; refusing blind send",
                      guild.id, stored_channel_id)
            return

    winner = None
    marker = f"MVPREF:{guild.id}:{period_kind}:{period_key}"

    if status == "sending":
        if float(lease_until or 0) > time.time():
            return
        try:
            existing = await _find_mvp_period_message(
                guild, channel, marker, send_attempted_at,
                period_kind, period_key, period_label)
        except Exception:
            # Never blindly resend when Discord history cannot be checked.
            log.exception("MVP history reconciliation failed; refusing resend guild=%s marker=%s",
                          guild.id, marker)
            return
        if existing is not None:
            message_id = getattr(existing, "id", None)
            reconciled = _db.execute(
                "UPDATE mvp_period_runs SET status='sent', message_id=?, lease_until=0, updated_at=? "
                "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='sending' "
                "AND send_attempted_at=? AND lease_until=?",
                (message_id, time.time(), guild.id, period_kind, period_key,
                 send_attempted_at, lease_until),
            )
            _db.commit()
            if reconciled.rowcount != 1:
                return
            status = "sent"
        else:
            now_ts = time.time()
            reopened = _db.execute(
                "UPDATE mvp_period_runs SET status='pending', lease_until=0, updated_at=? "
                "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='sending' "
                "AND send_attempted_at=? AND lease_until=? AND lease_until<=?",
                (now_ts, guild.id, period_kind, period_key,
                 send_attempted_at, lease_until, now_ts),
            )
            _db.commit()
            if reopened.rowcount != 1:
                return
            status = "pending"

    if status == "pending":
        if not send_attempted_at:
            try:
                legacy = await _find_mvp_period_message(
                    guild, channel, marker, None, period_kind, period_key,
                    period_label, allow_legacy=True)
            except Exception:
                log.exception("MVP pre-send history check failed; refusing blind send guild=%s marker=%s",
                              guild.id, marker)
                return
            if legacy is not None:
                message_id = getattr(legacy, "id", None)
                _db.execute(
                    "UPDATE mvp_period_runs SET status='done', message_id=?, lease_until=0, "
                    "reward_applied=0, legacy_reward_unknown=1, updated_at=? "
                "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='pending'",
                (message_id, time.time(), guild.id, period_kind, period_key),
            )
                _db.commit()
                if get_cfg(guild.id).get(cfg_field) != period_key:
                    cfg_update(guild.id, lambda data: data.__setitem__(cfg_field, period_key))
                log.warning("MVP legacy announcement recovered; historical reward is ambiguous and will not be repeated guild=%s marker=%s",
                            guild.id, marker)
                return

        winner = guild.get_member(int(winner_id))
        if winner is None:
            try:
                winner = await guild.fetch_member(int(winner_id))
            except Exception:
                log.warning("MVP winner lookup failed before pending announcement guild=%s user=%s",
                            guild.id, winner_id, exc_info=True)
                return
        try:
            send_permissions = channel.permissions_for(guild.me)
        except Exception:
            log.exception("MVP send permissions unavailable guild=%s channel=%s",
                          guild.id, announcement_channel_id)
            return
        if not all(getattr(send_permissions, name, False)
                   for name in ("send_messages", "attach_files")):
            log.error("MVP channel lacks send/attach permissions guild=%s channel=%s; refusing send",
                      guild.id, announcement_channel_id)
            return

        try:
            payload = await _build_mvp_payload(
                guild, period_kind, period_key, period_label,
                winner_override=winner, points_override=int(points), issue_marker=marker)
            if payload is None:
                raise RuntimeError("stored MVP winner could not be rendered")
        except Exception:
            log.exception("MVP card build failed guild=%s marker=%s", guild.id, marker)
            return
        embed, card, _ = payload

        # Claim only immediately before the remote side effect: rendering cannot expire a lease.
        now_ts = time.time()
        claimed = _db.execute(
            "UPDATE mvp_period_runs SET status='sending', send_attempted_at=?, lease_until=?, updated_at=? "
            "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='pending'",
            (now_ts, now_ts + _MVP_SEND_LEASE_SECONDS, now_ts,
             guild.id, period_kind, period_key),
        )
        _db.commit()
        if claimed.rowcount != 1:
            return
        send_attempted_at = now_ts
        try:
            sent_message = await channel.send(
                embed=embed, file=discord.File(card, "mvp_card.png"),
                allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            # The remote send may have succeeded; leave the lease for history reconciliation.
            log.exception("MVP announcement send outcome is uncertain guild=%s marker=%s",
                          guild.id, marker)
            return
        message_id = getattr(sent_message, "id", None)
        finalized_send = _db.execute(
            "UPDATE mvp_period_runs SET status='sent', message_id=?, lease_until=0, updated_at=? "
            "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='sending' "
            "AND send_attempted_at=?",
            (message_id, time.time(), guild.id, period_kind, period_key, send_attempted_at),
        )
        _db.commit()
        if finalized_send.rowcount != 1:
            log.warning("MVP send completed after its lease was superseded guild=%s marker=%s",
                        guild.id, marker)
            return
        status = "sent"

    if status != "sent":
        return
    if not reward_applied:
        try:
            F.grant_mvp_reward(guild.id, int(winner_id), period_kind, period_key=period_key)
        except Exception:
            log.exception("MVP reward failed and remains retryable guild=%s marker=%s",
                          guild.id, marker)
            return
    run = _load_mvp_period_run(guild.id, period_kind, period_key)
    if run is None or not run[7]:
        log.error("MVP period reward was not committed guild=%s marker=%s", guild.id, marker)
        return

    # Persist completion before the best-effort transient alert and config mirror.
    _db.execute(
        "UPDATE mvp_period_runs SET status='done', updated_at=? "
        "WHERE guild_id=? AND period_kind=? AND period_key=? AND reward_applied=1",
        (time.time(), guild.id, period_kind, period_key),
    )
    _db.commit()
    award_title = "♛ نجم الشهر" if period_kind == "monthly" else "⭐ نجم الأسبوع"
    if winner is None:
        winner = guild.get_member(int(winner_id))
        if winner is None:
            try:
                winner = await guild.fetch_member(int(winner_id))
            except Exception:
                winner = None
    if winner is not None:
        try:
            push_presence_alert(
                "mvp", f"{award_title}: {winner.display_name[:24]}", ttl_seconds=3 * 3600)
        except Exception:
            log.warning("MVP presence alert failed guild=%s marker=%s", guild.id, marker, exc_info=True)
    if get_cfg(guild.id).get(cfg_field) != period_key:
        cfg_update(guild.id, lambda data: data.__setitem__(cfg_field, period_key))


async def _build_mvp_payload(
    guild: discord.Guild, period_kind: str, period_key: str, period_label: str,
    *, winner_override: discord.Member | None = None, points_override: int | None = None,
    issue_marker: str | None = None,
) -> tuple[discord.Embed, io.BytesIO, discord.Member] | None:
    if winner_override is None:
        winner, pts = _resolve_mvp_winner(guild, period_kind, period_key)
    else:
        winner, pts = winner_override, int(points_override or 0)
    if winner is None:
        return None
    card = await make_mvp_card(winner, period_kind, period_label, pts)
    is_m = (period_kind == "monthly")
    title = "♛ نجم الشهر في كلان الأخوة ｜ Monthly MVP" if is_m else "⭐ نجم الأسبوع في كلان الأخوة ｜ Weekly MVP"
    reward_line = ("> 🎁 **المكافأة:** 🛡️ `+2` درع ستريك + ❤️ `+100` GG + 🖼️ فتح إطار مميز"
                   if is_m else "> 🎁 **المكافأة:** 🛡️ `+1` درع ستريك + ❤️ `+35` GG")
    e = discord.Embed(
        title=title,
        description=(
            f"### 🏆 تهانينا للأخ {winner.mention}!\n"
            f"> ⚡ إجمالي نشاط الفترة: **`+{pts:,} XP`**\n"
            f"> 📅 الفترة: **{period_label}**\n"
            f"{reward_line}\n"
            "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
            "-# ✦ بطاقة تقدير هادئة لأكثر عضو تفاعلاً — شكرًا لحضورك الدائم في Clan of Brothers!"),
        color=0xFFC82D if is_m else 0xFF8228,
        timestamp=discord.utils.utcnow())
    e.set_image(url="attachment://mvp_card.png")
    footer = f"{C.SERVER_NAME} • MVP Spotlight"
    if issue_marker:
        footer += f" • {issue_marker}"
    e.set_footer(text=footer)
    return e, card, winner


@tasks.loop(hours=1)
async def mvp_spotlight_task():
    """ينشر تلقائيًا وبهدوء (صفر منشن جماعي) نجم الأسبوع (الجمعة 9م → السبت) ونجم الشهر (يوم 1 أو 2) — B7+I3."""
    now = C.now_cairo()
    in_weekly_window = (now.weekday() == 4 and now.hour >= 21) or (now.weekday() == 5)
    in_monthly_window = (now.day == 1 and now.hour >= 21) or (now.day == 2)
    for guild in bot.guilds:
        periods = {
            (kind, key): _mvp_period_label(kind, key)
            for kind, key in _db.execute(
                "SELECT period_kind, period_key FROM mvp_period_runs "
                "WHERE guild_id=? AND status IN ('pending', 'sending', 'sent') "
                "ORDER BY created_at",
                (guild.id,),
            ).fetchall()
        }
        if in_weekly_window:
            wkey = now.strftime("%G-W%V")
            periods.setdefault(("weekly", wkey), _mvp_period_label("weekly", wkey))
        if in_monthly_window:
            prev_dt = now.replace(day=1) - timedelta(days=1)
            mkey = prev_dt.strftime("%Y-%m")
            periods.setdefault(("monthly", mkey), _mvp_period_label("monthly", mkey))
        if not periods:
            continue

        target_ch = None
        try:
            target_ch = find_text_channel(guild, C.CH_ANNOUNCE) or find_text_channel(guild, C.CH_LEVELUP)
        except Exception:
            log.exception("MVP announcement channel lookup failed guild=%s", guild.id)

        for (period_kind, period_key), period_label in periods.items():
            try:
                channel = target_ch
                if channel is None:
                    row = _load_mvp_period_run(guild.id, period_kind, period_key)
                    if row is None:
                        continue
                    if row[2] == "sent":
                        await _process_mvp_period(
                            guild, None, period_kind, period_key, period_label)
                        continue
                    channel_id = int(row[3] or 0)
                    if channel_id <= 0:
                        if row[2] == "pending" and row[5] is None:
                            log.error(
                                "MVP pending legacy run has no current or stored announcement "
                                "channel guild=%s kind=%s key=%s; refusing send",
                                guild.id, period_kind, period_key)
                        else:
                            log.error(
                                "MVP manual reconciliation required: no announcement channel "
                                "recorded guild=%s kind=%s key=%s status=%s",
                                guild.id, period_kind, period_key, row[2])
                        continue
                    channel = guild.get_channel(channel_id) or bot.get_channel(channel_id)
                    if channel is None:
                        channel = await bot.fetch_channel(channel_id)
                if channel is None:
                    log.error("MVP has no recoverable announcement channel guild=%s kind=%s key=%s",
                              guild.id, period_kind, period_key)
                    continue
                await _process_mvp_period(
                    guild, channel, period_kind, period_key, period_label)
            except Exception:
                log.exception("MVP period processing failed guild=%s kind=%s key=%s",
                              guild.id, period_kind, period_key)


@mvp_spotlight_task.before_loop
async def _before_mvp():
    await bot.wait_until_ready()


# ══════════════════════ منظّف الذاكرة الدوري (منع تسريب الذاكرة) ══════════════════════
def prune_memory_caches(now: float = None) -> int:
    """ينظّف القواميس المؤقتة في الذاكرة من السجلات المنتهية للحفاظ على استقرار البوت 24/7."""
    now = time.time() if now is None else now
    removed = 0
    for cache, ttl in (
        (XP_COOLDOWN, max(CHAT_XP_COOLDOWN * 4, 300)),
        (VOICE_XP, 3600),
        (SR_COOLDOWN, max(C.SMART_COOLDOWN * 4, 600)),
        (SR_CARD_DEBOUNCE, 600),
        (TEMP_VOICE_COOLDOWN, 300),
        (_last_presence_announce, 3600),
        (_GR_BTN_CD, 120),
        (_INV_BTN_CD, 120),
    ):
        stale = [k for k, ts in list(cache.items()) if now - ts > ttl]
        for k in stale:
            cache.pop(k, None)
            removed += 1
    # B4: تنظيف طلبات الانضمام المعلقة في Smart-Rooms الأقدم من ساعة
    for k, val in list(SR_PENDING.items()):
        ts_p = val.get("ts", 0) if isinstance(val, dict) else 0
        if ts_p and now - ts_p > 3600:
            SR_PENDING.pop(k, None)
            removed += 1
    # B4: تنظيف كاشات الستريمرز غير النشطين في قاعدة البيانات
    active_st = {(r[0], r[1]) for r in _db.execute("SELECT guild_id, user_id FROM streamers")}
    for sd in (STREAM_DUE, STREAM_FAILS):
        for k in list(sd.keys()):
            if (k[0], k[1]) not in active_st:
                sd.pop(k, None)
                removed += 1
    # SPAM_BUF / SPAM_MARKS / NUKE_AUDIT (guild -> user -> ...)
    for gid, users in list(SPAM_BUF.items()):
        for uid, lst in list(users.items()):
            lst[:] = [x for x in lst if now - x[0] < C.SPAM_RATE_WINDOW * 2]
            if not lst:
                users.pop(uid, None)
                removed += 1
        if not users:
            SPAM_BUF.pop(gid, None)
    for gid, users in list(_CROSS_CH_SPAM.items()):
        for uid, lst in list(users.items()):
            lst[:] = [x for x in lst if now - x[0] < C.CROSS_CH_SPAM_WINDOW * 2]
            if not lst:
                users.pop(uid, None)
                removed += 1
        if not users:
            _CROSS_CH_SPAM.pop(gid, None)
    for gid, marks in list(SPAM_MARKS.items()):
        for uid, ts in list(marks.items()):
            if now - ts > C.SPAM_REPEAT_HOURS * 3600:
                marks.pop(uid, None)
                removed += 1
        if not marks:
            SPAM_MARKS.pop(gid, None)
    for gid, users in list(NUKE_AUDIT.items()):
        for uid, lst in list(users.items()):
            lst[:] = [t for t in lst if now - t <= C.ANTINUKE_WINDOW * 2]
            if not lst:
                users.pop(uid, None)
                removed += 1
        if not users:
            NUKE_AUDIT.pop(gid, None)
    for gid, lst in list(RAID_BUF.items()):
        lst[:] = [(t, m) for t, m in lst if now - t <= C.JOIN_RAID_WINDOW * 2]
        if not lst:
            RAID_BUF.pop(gid, None)
            removed += 1
    for gid, lst in list(LOCKDOWN_ATTACKERS.items()):
        lst[:] = [(t, u) for t, u in lst if now - t <= C.MASS_SPAM_WINDOW * 2]
        if not lst:
            LOCKDOWN_ATTACKERS.pop(gid, None)
            removed += 1
    for cid, lst in list(AUTO_SLOW_BUF.items()):
        lst[:] = [t for t in lst if now - t <= 120]
        if not lst:
            AUTO_SLOW_BUF.pop(cid, None)
            removed += 1
    if len(_YT_ID_CACHE) > 500:
        _YT_ID_CACHE.clear()
        removed += 1
    # تصفية SR_JOINED و SR_OWNER_GONE مقابل الغرف النشطة فعليًا
    active_cats = {r[0] for r in _db.execute("SELECT category_id FROM smart_rooms")}
    for s in (SR_JOINED, SR_OWNER_GONE):
        dead = s - active_cats
        if dead:
            s.difference_update(dead)
            removed += len(dead)
    # تنظيف كاشات روومات الألعاب الذكية
    for cache, ttl in (
        (_GR_COOLDOWN, max(C.GAME_ROOM_COOLDOWN * 4, 300)),
        (_GR_KNOCK_CD, max(C.GAME_ROOM_KNOCK_COOLDOWN * 4, 300)),
        (_GR_CALL_CD, max(C.GAME_ROOM_CALL_COOLDOWN * 2, 600)),
    ):
        stale = [k for k, ts in list(cache.items()) if now - ts > ttl]
        for k in stale:
            cache.pop(k, None)
            removed += 1
    active_gr = {r[0] for r in _db.execute("SELECT channel_id FROM game_rooms")}
    for cid in [c for c in list(_GR_JOIN_ORDER) if c not in active_gr]:
        _GR_JOIN_ORDER.pop(cid, None)
        removed += 1
    for cid, lst in list(_GR_RENAME_TS.items()):
        lst[:] = [t for t in lst if now - t < C.GAME_ROOM_RENAME_WINDOW]
        if not lst or cid not in active_gr:
            _GR_RENAME_TS.pop(cid, None)
            removed += 1
    # B4: تنظيف كاشات features.py المؤقتة أيضًا
    try:
        removed += F.prune_feature_caches(now)
    except Exception:
        pass
    return removed


@tasks.loop(minutes=30)
async def memory_janitor_task():
    try:
        prune_memory_caches()
    except Exception:
        log.exception("Memory cache maintenance failed")


@memory_janitor_task.before_loop
async def _before_janitor():
    await bot.wait_until_ready()


# ══════════════════════ أحداث الرسايل (كل الطبقات) ══════════════════════
@bot.event
async def on_message(message: discord.Message):
    if message.author is None or message.guild is None:
        return
    # 🔒 حماية ضد اختراق/سبام الويب هوك (Webhooks): حذف فوري لأي رسالة Webhook تحمل @everyone/@here أو رابط احتيالي
    if message.webhook_id is not None and (bot.user is None or message.author.id != bot.user.id):
        wh_txt = message.content or ""
        if message.mention_everyone or _EVERYONE_HERE_RX.search(wh_txt) or _has_blocked_link(wh_txt):
            try:
                await message.delete()
            except Exception:
                pass
            await log_action(
                message.guild, "🛡️ حظر سبام Webhook",
                f"تم حذف رسالة Webhook مشبوهة في {message.channel.mention} (`webhook_id={message.webhook_id}`):\n`{wh_txt[:120]}`",
                0xE74C3C)
        return
    if message.author.bot:
        return
    await bot.process_commands(message)
    member = message.author if isinstance(message.author, discord.Member) else None
    if member is None:
        return

    # 1) المصيدة الأمنية
    if await handle_trap(message, member):
        return
    # 1.5) سياسة «صفر إزعاج»: حذف فوري لـ @everyone و @here من غير الإدارة العليا
    if await handle_everyone_here_guard(message, member):
        return
    # 1.8) روم الأوامر (⌨️・الأوامر-cmd): مفتوح لأوامر السلاش (/) والأزرار فقط — مسح الدردشة النصية العادية تلقائيًا
    if (isinstance(message.channel, discord.TextChannel)
            and C.normalize_discord_name(message.channel.name) == C.normalize_discord_name(C.CH_COMMANDS)
            and staff_level(member) < 2):
        try:
            await message.delete()
        except Exception:
            pass
        try:
            chat_ch = find_text_channel(message.guild, C.CH_CHAT)
            chat_ref = chat_ch.mention if chat_ch else f"`{C.CH_CHAT}`"
            await message.channel.send(
                f"⌨️ {member.mention} الروم دي **لأوامر البوت (`/`) والأزرار فقط** — للدردشة استخدم {chat_ref}!",
                delete_after=5,
                allowed_mentions=discord.AllowedMentions(users=True))
        except Exception:
            pass
        return
    # عدّاد ضغط الشات (للسلو مود التلقائي)
    _track_auto_slow(message)
    # 2) فلتر الشتائم — حذف + كتم دقيقتين
    if await handle_profanity(message, member):
        return
    # 3) فلاتر لطيفة — إيموجي سبام أو حروف كبيرة (مسح فقط)
    if await handle_gentle_filters(message):
        return
    # 4) صيد الروابط الاحتيالية والدعوات
    if await handle_links(message, member):
        return
    # 5) صائد السبام + الكتلة الجماعية
    if await handle_spam(message, member):
        return
    # 6) فلتر الميديا
    if await handle_media_filter(message):
        return
    # 7) الاقتراحات → كارت تصويت
    if await handle_suggestions(message):
        return
    # 8) روم كسر الجليد — مكافأة أول تعريف (مرة واحدة)
    await handle_intro_xp(message, member)
    # 9) خبرة الشات + مهمة اليوم + تحديث شريط الدليل الذكي الثابت أسفل الروم
    await give_chat_xp(message, member)
    try:
        F.mark_quest_done(message.guild.id, member.id, 1)
        if isinstance(message.channel, discord.TextChannel):
            F.schedule_sticky_refresh(message.channel)
    except Exception:
        pass


@bot.event
async def on_member_join(member: discord.Member):
    # لو الداخل بوت: ياخد رتبة البوتات تلقائيًا ونتخطى فحص الريد والترحيب العادي
    if member.bot:
        bots_r = get_role(member.guild, C.BOTS_ROLE)
        if bots_r and bots_r not in member.roles:
            try:
                await member.add_roles(bots_r, reason="رتبة البوتات التلقائية عند الدخول")
            except Exception:
                pass
        return
    # صد موجات الدخول + حسابات الطوارئ — لو اتحظر نكملش عليه
    if await handle_join_raid(member):
        return
    # تحديث بيانات الدعوات داخليًا فقط؛ لا نكشف هوية الداعي أو أرقامه في سجل الدخول.
    await _track_invite(member)

    # سجل العودة والحسابات العريقة (ميزة #2)
    now_ts = time.time()
    hist = _db.execute(
        "SELECT join_count, last_left_at FROM member_history WHERE guild_id=? AND user_id=?",
        (member.guild.id, member.id)).fetchone()
    returning = bool(hist and (hist[0] >= 1 or hist[1] > 0))
    if hist:
        _db.execute(
            "UPDATE member_history SET join_count=join_count+1 WHERE guild_id=? AND user_id=?",
            (member.guild.id, member.id))
    else:
        _db.execute(
            "INSERT INTO member_history (guild_id, user_id, first_joined_at, join_count, last_left_at) "
            "VALUES (?,?,?,1,0)",
            (member.guild.id, member.id, now_ts))
    _db.commit()

    age_days = (discord.utils.utcnow() - member.created_at).days if member.created_at else 0
    veteran_badge = f"🏅 حساب عريق (منذ **{member.created_at.year}**)" if age_days >= 365 else ""

    # الترحيب — بطاقة سينمائية مخصّصة بصورة واسم العضو ولوجو CB الرسمي + ثيم رتبة الداعي
    ch = find_text_channel(member.guild, C.CH_WELCOME)
    if ch:
        if returning:
            w_title = "🔥 نورت بيتك من جديد | Welcome Back Brother"
            w_intro = f"أهلاً برجوعك يا {member.mention} — مكانك محفوظ دايمًا في **{C.SERVER_NAME}** 👑"
        else:
            w_title = "🎉 عضو جديد في البيت | New Brother Joined"
            w_intro = C.welcome_text(member.mention)

        # لا نعرض رابط الداعي أو رتبته أو أرقام دعواته في ترحيب عام؛ بياناته تبقى خاصة.
        extras_lines = [f"> {veteran_badge}"] if veteran_badge else []
        extras_block = ("\n" + "\n".join(extras_lines)) if extras_lines else ""

        embed_col = 0xFF8C2A
        e = C.bidi_fix_embed(discord.Embed(
            title=w_title,
            description=(f"{w_intro}{extras_block}\n"
                         "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
                         "📖 اقرأ القوانين وفعّل حسابك من الأزرار تحت عشان تنفتح لك كل الرومات 👋\n"
                         "-# Read the rules & verify via the buttons below to unlock the server."),
            color=embed_col, timestamp=discord.utils.utcnow()))
        e.set_footer(text=f"{C.SERVER_NAME} — البيت بيتك | Member #{member.guild.member_count or ''}")
        w_view = WelcomeGreetView(guild=member.guild, greet_count=0)
        try:
            wbuf = await make_welcome_card(
                member, inviter_name=None, returning=returning, theme="normal")
            if wbuf is not None:
                e.set_image(url="attachment://welcome_card.png")
                await ch.send(content=member.mention, embed=e,
                              file=discord.File(wbuf, "welcome_card.png"),
                              view=w_view,
                              allowed_mentions=discord.AllowedMentions(users=True))
            else:
                img = _attach_image(e, "welcome")
                if img:
                    await ch.send(content=member.mention, embed=e,
                                  file=discord.File(img, "welcome.gif"),
                                  view=w_view,
                                  allowed_mentions=discord.AllowedMentions(users=True))
                else:
                    await ch.send(content=member.mention, embed=e, view=w_view,
                                  allowed_mentions=discord.AllowedMentions(users=True))
        except Exception:
            pass
    # S1: تلميح Anti-Alt هادئ للإدارة فقط في سجل السيرفر (بدون طرد تلقائي ولا إزعاج للعضو)
    alt_flags = []
    if age_days < 7:
        alt_flags.append(f"حساب جديد جدًا (`{age_days}` يوم)")
    if member.avatar is None and age_days < 30:
        alt_flags.append("بدون صورة شخصية")
    alt_note = ("\n⚠️ **تلميح مراقبة (Anti-Alt):** " + " • ".join(alt_flags)) if alt_flags else ""
    log_color = 0xF39C12 if alt_flags else 0x2ECC71
    await _send_server_log(member.guild, "📥 دخول عضو | Join",
                           f"{member.mention} ({member.name})"
                           + (" 🔄 **(عائد)**" if returning else "")
                           + f"\nالعمر: {C.discord_ts(member.created_at, 'D')} "
                           f"({C.discord_ts(member.created_at, 'R')}){alt_note}",
                           log_color)
    push_presence_alert(
        "join",
        f"🎉 نورتنا يا {member.display_name[:20]} • الأعضاء: {member.guild.member_count or ''}",
        ttl_seconds=600,
    )


@bot.event
async def on_member_remove(member: discord.Member):
    if not member.bot:
        now = time.time()
        try:
            _db.execute(
                "INSERT INTO member_history (guild_id, user_id, first_joined_at, join_count, last_left_at) "
                "VALUES (?,?,?,1,?) ON CONFLICT(guild_id, user_id) DO UPDATE SET last_left_at=excluded.last_left_at",
                (member.guild.id, member.id,
                 member.joined_at.timestamp() if member.joined_at else now, now))
            # تحديث إحصائيات الدعوات الحقيقية وبطاقة الداعي عند مغادرة مدعو
            im_row = _db.execute(
                "SELECT inviter_id, is_left, is_fake FROM invite_members WHERE guild_id=? AND member_id=?",
                (member.guild.id, member.id)).fetchone()
            if im_row and not im_row[1]:
                inv_uid, _, was_fake = im_row
                _db.execute(
                    "UPDATE invite_members SET is_left=1 WHERE guild_id=? AND member_id=?",
                    (member.guild.id, member.id))
                if not was_fake:
                    _db.execute(
                        "UPDATE personal_invites SET left_joins=left_joins+1, "
                        "real_joins=MAX(real_joins-1, 0), updated_at=? WHERE guild_id=? AND user_id=?",
                        (now, member.guild.id, inv_uid))
                else:
                    _db.execute(
                        "UPDATE personal_invites SET left_joins=left_joins+1, updated_at=? "
                        "WHERE guild_id=? AND user_id=?",
                        (now, member.guild.id, inv_uid))
                _db.commit()
            else:
                _db.commit()
        except Exception:
            pass
    await _send_server_log(member.guild, "📤 خروج عضو | Leave",
                           f"{member.mention} ساب السيرفر | left\n"
                           "🚪 الباب مفتوح لو رجعت — نورتنا أول ما ترجع.",
                           0x95A5A6)
    # الروومات الذكية: لو صاحب روم ساب السيرفر — تحديث + فتح باب الاستلام
    try:
        await smart_owner_left_guild(member)
    except Exception:
        pass
    # روومات الألعاب الذكية: نقل الملكية التلقائي لو المالك ساب السيرفر
    try:
        await game_owner_left_guild(member)
    except Exception:
        pass

_last_presence_announce = {}  # (gid, uid) -> ts — منع التكرار


@bot.event
async def on_presence_update(before: discord.Member, after: discord.Member):
    """كشف فوري للحسابات المرتبطة؛ يرسل كل منصة إلى قناة الصانع/المنصة الخاصة بها."""
    if after.bot or after.guild is None:
        return
    try:
        await game_presence_track(before, after)
    except Exception as ex:
        print(f"[game-room-presence] {ex}")
    activity = next((item for item in after.activities
                     if item.type == discord.ActivityType.streaming), None)
    if activity is None:
        return
    url = str(getattr(activity, "url", None) or "").strip()
    platform = None
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        host = ""
    for candidate, domains in _LIVE_URL_DOMAINS.items():
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            platform = candidate
            break
    if platform is None or not _is_registered_streamer(after.guild.id, after.id):
        return
    channel_id = _streamer_channel_id(after.guild.id, after.id, platform, "live")
    if channel_id is None:
        return
    state_live, _state_auto, _until, _last_video = _streamer_platform_state(
        after.guild.id, after.id, platform,
    )
    if state_live:
        return
    key = (after.guild.id, after.id, platform)
    last = _last_presence_announce.get(key, 0)
    if time.time() - last < 300 or key in _STREAM_PLATFORM_IN_FLIGHT:
        return
    _last_presence_announce[key] = time.time()
    _STREAM_PLATFORM_IN_FLIGHT.add(key)
    try:
        probe = {
            "live": True,
            "title": (activity.name or "بث مباشر")[:200],
            "url": _safe_live_url(platform, url),
        }
        ok = await _post_live(
            after.guild, after.id,
            _db.execute(
                "SELECT followers_role_id FROM streamers WHERE guild_id=? AND user_id=?",
                (after.guild.id, after.id),
            ).fetchone()[0],
            platform, probe,
        )
        if ok:
            now = time.time()
            _db.execute(
                "INSERT INTO streamer_platform_state "
                "(guild_id,user_id,platform,is_live,auto_live,live_until) VALUES(?,?,?,1,1,?) "
                "ON CONFLICT(guild_id,user_id,platform) DO UPDATE SET "
                "is_live=1,auto_live=1,live_until=excluded.live_until",
                (after.guild.id, after.id, platform, now + 12 * 3600),
            )
            _refresh_streamer_live_summary(after.guild.id, after.id)
            _db.commit()
    finally:
        _STREAM_PLATFORM_IN_FLIGHT.discard(key)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    author = getattr(after, "author", None) or getattr(before, "author", None)
    if author is None or author.bot or after.guild is None \
            or before.content == after.content:
        return
    if after.channel.name == C.CH_TRAP:
        return
    # سد ثغرة تجاوز الفلاتر بالتعديل: فحص @everyone/@here والشتائم والروابط والمنشن الفيضاني والفلاتر اللطيفة
    member = author if isinstance(author, discord.Member) else after.guild.get_member(author.id)
    if member is not None:
        if await handle_everyone_here_guard(after, member):
            return
        if await handle_profanity(after, member):
            return
        if await handle_links(after, member):
            return
        if staff_level(member) < 3 and not _is_exempt(after.guild, member):
            raw_m = len(re.findall(r"<@[!&]?\d+>", after.content or ""))
            tot_m = max(len(after.mentions) + len(after.role_mentions), raw_m)
            if tot_m >= C.SPAM_MENTION_COUNT:
                try:
                    await after.delete()
                except Exception:
                    pass
                return
        if await handle_gentle_filters(after):
            return
    await _send_server_log(
        after.guild, "✏️ تعديل رسالة | Edit",
        f"**{author}** في {after.channel.mention}\n"
        f"**قديم:** `{before.content[:200]}`\n**جديد:** `{after.content[:200]}`",
        0xE67E22)


@bot.event
async def on_message_delete(message: discord.Message):
    author = getattr(message, "author", None)
    if author is None or author.bot or message.guild is None:
        return
    if message.channel.name == C.CH_TRAP:
        return  # مسح المصيدة متوقع — مش بيتسجل
    att = f"\n📎 {message.attachments[0].filename}" if message.attachments else ""
    await _send_server_log(
        message.guild, "🗑️ حذف رسالة | Delete",
        f"**{author}** في {message.channel.mention}\n"
        f"`{(message.content or '<بدون نص>')[:200]}`{att}", 0xE74C3C)


@bot.event
async def on_audit_log_entry_create(entry: discord.AuditLogEntry):
    """طبقة Anti-Nuke الخمسة."""
    await handle_audit_entry(entry)


@bot.event
async def on_voice_state_update(member: discord.Member, before,
                                 after: discord.VoiceState):
    # إنشاء الفويس المؤقت السريع (ادخل الروم → اتولد لك فويس)
    if after.channel and before.channel != after.channel:
        if after.channel.name == C.CH_TEMP_VOICE:
            await handle_temp_voice_join(member, after.channel)
        elif after.channel.name == C.CH_GAME_JOIN:
            await handle_game_join_voice(member, after.channel)
    # مزامنة قفل شات الفويس المؤقت عند دخول/خروج أعضاء (لو مقفولة أو ممتلئة العدد)
    if before.channel != after.channel:
        for _tvc in (before.channel, after.channel):
            if isinstance(_tvc, discord.VoiceChannel):
                try:
                    await _tv_sync_overwrites(_tvc, reason="temp voice member join/leave sync")
                except Exception:
                    pass
    # روومات الألعاب الذكية عند الطلب (نقل ملكية تلقائي + عدّاد 60ث للحذف + تحديث LFG)
    try:
        await game_voice_track(member, before, after)
    except Exception as ex:
        print(f"[game-room] {ex}")
    # الروومات الذكية: كارت حي + ذروة + إشعار استلام + حذف تلقائي عند الفراغ
    try:
        await smart_voice_track(member, before, after)
    except Exception as ex:
        print(f"[smart-room] {ex}")
    # نقاط الفويس بتتحسب في المهمة الدورية (voice_xp_task)


@bot.event
async def on_command_error(ctx, error):
    """تجاهل CommandNotFound الصامت حتى لا يمتلئ السجل بأخطاء رسائل تبدأ بـ !."""
    if isinstance(error, commands.CommandNotFound):
        return
    print(f"[prefix-cmd-error] {error}")


@bot.event
async def on_app_command_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.CheckFailure):
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ صلاحيتك مش كفاية للأمر ده.", ephemeral=True)
        except Exception:
            pass
        return
    print(f"[cmd-error] {error}")
    try:
        msg = "❌ حصل خطأ غير متوقع — جرّب تاني."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception:
        pass


# ══════════════════════ قفل البوت على السيرفر الرسمي + الإشعارات الذكية على اليمين ══════════════════════
_PRESENCE_ALERTS: dict[str, tuple[str, float, discord.Status]] = {}  # kind -> (text, expires_at, status)
_PRESENCE_TICK = 0


def push_presence_alert(kind: str, text: str, ttl_seconds: int = 7200,
                        status: discord.Status = discord.Status.online):
    """يسجّل إشعارًا حيًا فوريًا يظهر تحت اسم البوت في القائمة الجانبية (يمين ديسكورد)."""
    clean = (text or "").strip()[:110]
    if not clean:
        return
    _PRESENCE_ALERTS[kind] = (clean, time.time() + max(60, int(ttl_seconds)), status)
    try:
        loop = asyncio.get_running_loop()
        if bot.is_ready():
            loop.create_task(_apply_smart_presence(prefer_kind=kind))
    except Exception:
        pass


async def _apply_smart_presence(prefer_kind: str | None = None):
    """يحدّث حالة البوت على اليمين بشكل Pro ديناميكي (بثوث / عروض / إعلانات / إحصائيات حية)."""
    global _PRESENCE_TICK
    if not bot.is_ready():
        return
    now = time.time()
    # حذف الإشعارات المنتهية
    for k in [k for k, (_, exp, _) in list(_PRESENCE_ALERTS.items()) if now >= exp]:
        _PRESENCE_ALERTS.pop(k, None)

    guild = next((g for g in bot.guilds if g.id in C.ALLOWED_GUILD_IDS), None) or (bot.guilds[0] if bot.guilds else None)
    members_cnt = (guild.member_count or len(guild.members)) if guild else 0
    voice_cnt = sum(
        sum(1 for m in vc.members if not m.bot)
        for vc in (guild.voice_channels if guild else [])
    )

    # لو في إشعار عاجل وصل للتو (بث مباشر / إعلان جديد / عرض متجر جديد) نعرضه فورًا
    if prefer_kind and prefer_kind in _PRESENCE_ALERTS:
        txt, _, st = _PRESENCE_ALERTS[prefer_kind]
        try:
            await bot.change_presence(status=st, activity=discord.CustomActivity(name=txt))
        except Exception:
            try:
                await bot.change_presence(status=st, activity=discord.Activity(type=discord.ActivityType.watching, name=txt))
            except Exception:
                pass
        return

    # بناء قائمة الإشعارات الدورية الحية (أولوية للإشعارات النشطة ثم الإحصائيات الحية)
    slides: list[tuple[str, discord.Status]] = []
    for k in ("live", "announce", "shop", "mvp", "join"):
        if k in _PRESENCE_ALERTS:
            txt, _, st = _PRESENCE_ALERTS[k]
            slides.append((txt, st))

    slides.extend([
        (f"🔥 {C.SERVER_NAME} • {members_cnt} عضو | /help", discord.Status.online),
        (f"🎙️ في الفويس الآن: {voice_cnt} • /gameroom", discord.Status.online),
        ("🏆 لوحة الشرف • /leaderboard | /profile", discord.Status.online),
        ("🎁 مكافأتك ومهامك اليومية • /daily", discord.Status.online),
        ("🛡️ محمي بـ Auto-Shield 24/7 • CB Pro", discord.Status.online),
    ])

    txt, st = slides[_PRESENCE_TICK % len(slides)]
    _PRESENCE_TICK += 1
    try:
        await bot.change_presence(status=st, activity=discord.CustomActivity(name=txt))
    except Exception:
        try:
            await bot.change_presence(status=st, activity=discord.Activity(type=discord.ActivityType.watching, name=txt))
        except Exception:
            pass


@tasks.loop(seconds=75)
async def presence_rotator_task():
    try:
        await _apply_smart_presence()
    except Exception:
        pass


@presence_rotator_task.before_loop
async def _before_presence():
    await bot.wait_until_ready()


async def _enforce_guild_lock(guild: discord.Guild) -> bool:
    """يقفل البوت على السيرفرات المصرّح بها فقط — يغادر أي سيرفر دخيل فورًا ويُبلغ المالك في الخاص."""
    if not C.STRICT_GUILD_LOCK or guild.id in C.ALLOWED_GUILD_IDS:
        return True
    print(f"🚨 [Guild-Lock] محاولة إضافة البوت لسيرفر غير مصرّح به: {guild.name} ({guild.id}) — مغادرة فورية!", flush=True)
    for oid in C.OWNER_IDS:
        try:
            owner_u = bot.get_user(oid) or await bot.fetch_user(oid)
            e = discord.Embed(
                title="🔒 تنبيه أمان: محاولة إضافة البوت لسيرفر غريب",
                description=(
                    f"تمت إضافة البوت إلى سيرفر غير مصرّح به وتمت **مغادرته تلقائيًا في الحال**:\n"
                    f"> 🏠 السيرفر: **{guild.name}** (`{guild.id}`)\n"
                    f"> 👥 الأعضاء: `{guild.member_count or '?'}` • المالك: `{guild.owner_id}`\n"
                    "-# 🔒 البوت مقفول على سيرفرك الرسمي فقط (`STRICT_GUILD_LOCK`)."
                ),
                color=0xE74C3C, timestamp=discord.utils.utcnow())
            await owner_u.send(embed=e)
        except Exception:
            pass
    try:
        await guild.leave()
    except Exception:
        pass
    return False


@bot.event
async def on_guild_join(guild: discord.Guild):
    allowed = await _enforce_guild_lock(guild)
    if not allowed:
        return


@bot.event
async def on_ready():
    ver = (_read_saved_sha() or "")[:7]
    ver_tag = f" — إصدار: {ver}" if ver else ""
    print(f"✅ البوت شغال باسم {bot.user} — سيرفرات: {len(bot.guilds)}{ver_tag}")
    n_tables = len(list(_db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")))
    print(f"🗄️ قاعدة البيانات: {C.DB_FILE} (WAL) — جداول: {n_tables}")
    print(f"🕒 التوقيت: {C.TIMEZONE} (توقيت مصر — مع توقيت ديسكورد الديناميكي لكل عضو)")
    print(f"🔒 قفل السيرفر: {'مفعّل ✅ (' + ', '.join(str(x) for x in sorted(C.ALLOWED_GUILD_IDS)) + ')' if C.STRICT_GUILD_LOCK else 'مفتوح'}")
    print("🛡️ Auto-Shield: مصيدة + فلتر شتائم متدرج + سبام + طوارئ + دخول + روابط + Anti-Nuke")
    print("🛒 المتجر: حماية مزدوجة (لفل 5+ وتذكرة صفقة)")
    print("🎁 أنظمة: الروومات الذكية + فويس مؤقت + تتبع دعوات + "
          "أوائل الشهر + إشعارات حالة Pro + مراقبة الألعاب المجانية", flush=True)
    if not _LEGACY_PLAINTEXT_BACKUP_ENABLED:
        print("⚠️ النسخ الاحتياطي القديم غير المشفّر معطّل؛ يلزم نسخ مشفّر متحقق منه خارج البوت.", flush=True)
    if _AUTO_UPDATER_ENABLED and C.AUTO_UPDATE_TOKEN and C.AUTO_UPDATE_REPO:
        print(f"🔄 Auto-Updater: مفعّل على {C.AUTO_UPDATE_REPO} ({C.AUTO_UPDATE_BRANCH}) "
              f"— يفحص كل {C.AUTO_UPDATE_INTERVAL} ثانية", flush=True)
    for g in list(bot.guilds):
        if not await _enforce_guild_lock(g):
            continue
        adopted_staff_roles = _bootstrap_trusted_staff_roles(g)
        if adopted_staff_roles:
            log.info("تم اعتماد %s من رتب الإدارة المطابقة لمعرّفاتها في السيرفر %s",
                     adopted_staff_roles, g.id)
        if g.id not in _STAFF_AUTH_RECONCILED:
            auth_errors = await _reconcile_untrusted_staff_access(g)
            for error in auth_errors:
                log.warning("[Staff Auth Migration] guild %s: %s", g.id, error)
            if not auth_errors:
                _STAFF_AUTH_RECONCILED.add(g.id)
        await _refresh_invites(g)
        # إصلاح: قايمة الستريمرز في لوحة الرتب بترجع فاضية بعد restart — بنحدثها هنا
        await refresh_streamer_select(g)
        # الروومات الذكية + روومات الألعاب: تنظيف اليتيمة مرة واحدة عند الإقلاع (ليس عند كل reconnect)
        if g.id not in _BOOT_RECONCILED:
            _BOOT_RECONCILED.add(g.id)
            # لو البوت شغّال عالميًا (بدون GUILD_ID): نحذف أي أوامر guild قديمة مكررة في السيرفر
            if not C.GUILD_ID and bot.application_id:
                try:
                    await bot.http.bulk_upsert_guild_commands(bot.application_id, g.id, [])
                except Exception:
                    pass
            await smart_reconcile(g)
            await game_rooms_reconcile(g)
            try:
                panel_stats, panel_errors = await run_panels_diff_update(g, only_tracked=True)
                log.info("[Startup panel sync] guild %s: changed=%s unchanged=%s skipped_untracked=%s",
                         g.id, panel_stats.get("changed", 0), panel_stats.get("unchanged", 0),
                         panel_stats.get("untracked_skipped", 0))
                for error in panel_errors:
                    log.warning("[Startup panel sync] guild %s: %s", g.id, error)
            except Exception as ex:
                log.warning("[Startup panel sync] guild %s failed safely: %s", g.id, ex)
            try:
                _sticky_changed, _sticky_unchanged, sticky_errors = await F.refresh_sticky_guides_diff(g)
                for error in sticky_errors:
                    log.warning("[Startup sticky sync] guild %s: %s", g.id, error)
            except Exception as ex:
                log.warning("[Startup sticky sync] guild %s failed safely: %s", g.id, ex)
    await _apply_smart_presence()
    await asyncio.to_thread(update_recovery.mark_ready, update_recovery._BASE_DIR)
    await _notify_updater_rollback()


def _get_xp_sync(guild_id: int, user_id: int) -> int:
    row = _db.execute("SELECT xp FROM xp WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchone()
    return int(row[0]) if row else 0


# تسجيل أوامر وميزات features.py على نفس شجرة الأوامر وقاعدة البيانات
F.register_features(bot, _db, {
    "db_add_xp": db_add_xp,
    "award_xp_async": award_xp_async,
    "level_of": level_of,
    "grant_level_roles": grant_level_roles,
    "get_xp": _get_xp_sync,
    "staff_level": staff_level,
    "find_text_channel": find_text_channel,
    "SuggestionView": SuggestionView,
    "create_game_room": create_game_room,
    "send_rank_help": send_rank_help_ephemeral,
    "send_quick_level": send_quick_level_ephemeral,
    "format_outgoing_view": _format_outgoing_view,
    "panel_component_signature": _panel_component_signature,
})


def start_bot():
    if not C.TOKEN:
        print("⚠️ حط التوكن في متغير البيئة DISCORD_TOKEN أو BOT_TOKEN (أو ملف .env)", flush=True)
        print("   discord.com/developers/applications → Bot → Reset Token", flush=True)
        return
    bot.run(C.TOKEN)
    if _RESTART_AFTER_CLOSE:
        print("🔄 إعادة تشغيل العملية بالنسخة الجديدة الآن...", flush=True)
        os.execv(sys.executable, [sys.executable] + sys.argv)


if __name__ == "__main__":
    start_bot()
